"""Shared measurement service — used by the API handlers AND the auto loop.

Two halves, both shared so an on-demand endpoint and a background sweep can
never drift apart:

* **Reconcile** — ``POST /api/runs/{id}/reconcile`` and the auto-reconcile
  sweep. Resolves the integration credential, pulls observed alerts, matches
  them to seeded results, sets ``observed_at`` (and therefore MTTD).
* **Score / verify** — turns those observations into a run-level
  ``Run.tc_verdict``. This is the half that was authored and then never
  invoked: ``verifier.verify_run`` had no production caller, so ``tc_verdict``
  was only ever written by tests while ``/api/uctc`` and the POV report both
  read the column. See :func:`score_run_for_run` for the tiering.

Functions return structured results and raise plain exceptions (the API layer
maps them to HTTP; the loop logs and moves on).
"""
from __future__ import annotations

import asyncio
import functools
import logging
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from connectors import ConnectorConfig, get_connector, reconcile
from connectors.attribution import (
    AMBIGUOUS_RUNS,
    LATER_RUN_STARTED,
    RUN_NOT_BEGUN,
    STORED_KEY,
    TIED_TO_ANOTHER_RUN,
    Attribution,
    HostRun,
)
from connectors.base import HttpFetcher, ObservedAlert, coerce_utc
from connectors.case_ledger import (
    CaseShapeError,
    MEDIUM_PLUS,
    bridge_diagnosis,
    build_case_ledger,
    cases_from_reply,
    ledger_alert,
    LEDGER_READ_ERRORS,
    ledger_from_dict,
)
from connectors.keyed_lock import keyed_lock
from connectors.matcher import (
    DEFAULT_WINDOW_SECONDS,
    _correlation_keys,
    _short_host,
    scope_to_host,
)
from connectors.verify_window import PUSH_WINDOW_REASON
from connectors.measures import (
    CORRELATION,
    build_measurement,
    denominator_exclusion,
    empty_exclusions,
    kpi_family,
)
from engine.outcome import (
    AGGREGATE_SIGNAL_TYPES,
    EVIDENCE_INCOMPLETE,
    EXCLUDED_FROM_DENOMINATOR,
    INPUTS_NOT_SENT,
    OUTCOME_DETECTED,
    OUTCOME_MISSED,
    OUTCOME_NOT_EXECUTED,
    OUTCOME_PENDING,
    OUTCOME_PREVENTED,
    SOAK_REASONS,
    PASS_WITHHELD_UNSCOPED,
    STEP_TIMED_OUT,
    PreventVerdict,
    evaluate_prevent,
    resolve_module_mode,
    sent_nothing,
    silent_detect_verdict,
    is_hit,
    soak_pending_reason,
)
from events import event_bus
from connectors.xsiam import IssueReadError
from integrations.xsiam.codes import LOCAL_REFUSAL_REMEDIATION, remediation_for
from integrations.xsiam.ledger import tenant_ledger_key
from integrations.xsiam.tenant_url import normalize_tenant_base_url
from integrations.xsiam.loader import XSIAM_KIND as XSIAM_TENANT_KIND
from models import Agent, Observation, Result, Run, Scenario, StepOutcome
from security.credentials import CredentialStore

logger = logging.getLogger("cortexsim.connectors.service")


def _row_module_mode(run: Any, result: Any) -> Optional[str]:
    """The Action Mode one prevent row is graded against (review F1)."""
    return resolve_module_mode(
        agent_profile_mode=run.agent_profile_mode,
        module_modes=getattr(run, "module_modes", None),
        prevention_module=getattr(result, "prevention_module", None))


class ReconcileError(Exception):
    """Raised when a reconcile cannot proceed (unknown connector / no
    integration / pull failure). Carries a machine ``code`` for the API."""

    def __init__(self, code: str, message: str, *, detail: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail


def window_by_type() -> dict[str, int]:
    """Per-``Result.signal_type`` match windows, passed to every ``reconcile``.

    Analytics/ABIOC detectors fire on a timescale the default window does not
    cover (activation and test periods per the *Cortex XDR Analytics Alert
    Reference Guide*); every other type uses the caller's ``window_seconds``.
    """
    w = int(settings.CORTEXSIM_RECONCILE_WINDOW_ANALYTICS)
    return {"Analytics": w, "ABIOC": w}


@dataclass
class ReconcileOutcome:
    summary: dict[str, Any]
    newly_matched: int


# ── which credential kind may serve which connector ─────────────────────────
#
# ONE definition, consumed by GET /api/connectors, POST /runs/{id}/reconcile,
# POST /api/connectors/xsiam/preflight and the auto-reconcile sweep. They forked
# once: the listing reported the `xsiam` connector configured on an
# `xsiam_tenant` row while the other three filtered on kind == "xsiam" alone, so
# the tenant a DC had just been told was configured answered NO_INTEGRATION a
# click later and the sweep was a silent no-op every cycle.
#
# The table is ONE-WAY by construction. Reading alerts is the baseline every
# XSIAM credential carries (`_project` in api/connectors.py), so the Tier-2
# tenant credential may serve alert read-back. Nothing maps the other way:
# configuring reconcile must not silently authorise XQL, which spends a metered
# resource the customer's own analysts share.
_EQUIVALENT_CREDENTIAL_KINDS: dict[str, tuple[str, ...]] = {
    "xsiam": (XSIAM_TENANT_KIND,),
}


def credential_kinds_for(connector_kind: str) -> tuple[str, ...]:
    """Every credential kind that may serve ``connector_kind``, dedicated kind first."""
    return (connector_kind, *_EQUIVALENT_CREDENTIAL_KINDS.get(connector_kind, ()))


async def resolve_connector_integrations(store: CredentialStore, connector_kind: str) -> list:
    """Credential rows that may serve ``connector_kind``: the dedicated kind's rows
    first, then each equivalent kind's, each group in the store's name order."""
    rows: list = []
    for kind in credential_kinds_for(connector_kind):
        rows.extend(await store.list_integrations(kind=kind))
    return rows


def pick_integration(rows: list, integration_name: Optional[str]):
    """The row to use: the named one, else the first. A name that matches nothing
    RAISES rather than falling back — a reconcile asked for tenant A that quietly
    read tenant B would credit the wrong tenant's alerts to this run."""
    if integration_name is None:
        return rows[0]
    for row in rows:
        if row.name == integration_name:
            return row
    raise ReconcileError(
        "INTEGRATION_NOT_FOUND",
        f"no integration named '{integration_name}' may serve this connector",
        detail={"available": [r.name for r in rows]})


async def _resolve_connector(
    db: AsyncSession, connector_kind: str, integration_name: Optional[str],
    fetcher: Optional[HttpFetcher],
) -> tuple[Any, ConnectorConfig, CredentialStore, Any]:
    """Connector + decrypted credential config for ``connector_kind``.

    The one place a credentialed read is set up, shared by :func:`reconcile_run`
    and :func:`refresh_case_ledger` so neither can resolve a different tenant.
    """
    conn = get_connector(connector_kind, fetcher=fetcher)
    if conn is None:
        raise ReconcileError("CONNECTOR_NOT_FOUND",
                             f"unknown connector '{connector_kind}'")

    store = CredentialStore(db)
    integrations = await resolve_connector_integrations(store, connector_kind)
    if not integrations:
        kinds = " or ".join(f"'{k}'" for k in credential_kinds_for(connector_kind))
        raise ReconcileError("NO_INTEGRATION",
                             f"configure an integration of kind {kinds} first")
    integ = pick_integration(integrations, integration_name)
    try:
        secret = await store.get_integration_secret(integ.name)
        # The decrypt stamped `last_accessed_at`, which opened a write
        # transaction, and every caller reads the tenant next. Commit it here:
        # SQLite allows one writer, and a transaction left open across a tenant
        # read locks every other writer out until the tenant answers (#326).
        await db.commit()
    except Exception as e:  # noqa: BLE001
        raise ReconcileError("CREDENTIAL_ERROR", str(e))

    cfg = ConnectorConfig(integration_name=integ.name, config=integ.config or {}, secret=secret)
    return conn, cfg, store, integ


# ── the tenant reads run off the event loop (#359) ───────────────────────────
#
# A connector's reads are synchronous, so each runs in a worker thread
# (``asyncio.to_thread(conn.pull..., ...)``): called directly they stop every
# other request, the beacon's polls included, until the tenant answers. The cost
# is that a run can change while a read is out. Two rules follow: one tenant
# review of a run at a time, and rows are re-read before they are judged.


def _one_review_per_run(fn):
    """Serialise ``fn(db, run, ...)`` per run. A second review (an operator's
    beside the auto sweep's) waits, then starts from what the first stored: it
    would otherwise credit the same rows twice, and the later case ledger would
    replace the earlier one unread."""
    @functools.wraps(fn)
    async def wrapped(db: AsyncSession, run: Run, *args: Any, **kwargs: Any) -> Any:
        async with keyed_lock("tenant-review", run.run_id):
            await _reload_run(db, run, "case_ledger")
            return await fn(db, run, *args, **kwargs)
    return wrapped


async def _reload_run(db: AsyncSession, run: Run, *also: str) -> None:
    """Re-read what another request can change on ``run`` while a review waits.
    Not ``output`` (up to 32 MiB, not used here), and not ``case_ledger`` unless
    named: only a review writes it, and a rebuilt one is set on ``run`` before
    it is stored."""
    await db.refresh(run, ["status", "delivered_at", "completed_at", *also])


async def _reload_rows(db: AsyncSession, run: Run, results: list[Result]) -> None:
    """Re-read ``run`` and ``results`` in place after a tenant read: while it was
    out the beacon may have reported a step that never ran, or an operator may
    have aborted the run or validated a row."""
    await _reload_run(db, run)
    await db.execute(select(Result).where(Result.id.in_([r.id for r in results]))
                     .execution_options(populate_existing=True))


@_one_review_per_run
async def reconcile_run(
    db: AsyncSession,
    run: Run,
    results: list[Result],
    *,
    connector_kind: str,
    integration_name: Optional[str] = None,
    window_seconds: int = 3600,
    fetcher: Optional[HttpFetcher] = None,
    host: Optional[str] = None,
) -> ReconcileOutcome:
    """Resolve the integration credential, pull observations for the run's
    window, scope them to the run's target host, correlate to ``results``,
    persist matches, emit SSE.

    ``host`` overrides the scope host (``host_source: "operator"`` in the
    summary — the API's ``?host=``); when omitted or blank it is resolved from
    ``Run.target`` → ``Agent.hostname``. A run with no resolvable host is
    reconciled UNSCOPED and the summary says so — on a shared tenant that means
    an alert from any endpoint could have been credited.

    Raises :class:`ReconcileError` (never HTTP) on any failure.
    """
    host = (host or "").strip() or None
    conn, cfg, store, integ = await _resolve_connector(
        db, connector_kind, integration_name, fetcher)

    await _reload_rows(db, run, results)
    candidates, never_delivered = reconcile_candidates(
        run, results, reported_steps=await reported_step_ids(db, run.run_id))
    if never_delivered and not candidates:
        # Nothing on this run can be credited, so spending a metered tenant
        # query on it would only buy the chance to credit the wrong alert.
        # ``queries_issued: 0`` because no tenant page was read: every
        # reconcile summary carries the ledger count (the MCP reconcile tool
        # requires the key and reads its absence as an unknown shape).
        summary = efficacy_summary(results, 0, f"{connector_kind}:{integ.name}")
        summary.update({"pulled": 0, "queries_issued": 0,
                        "never_delivered": True, "verdicts": [],
                        "warnings": [NEVER_DELIVERED_WARNING],
                        "warning": NEVER_DELIVERED_WARNING})
        return ReconcileOutcome(summary=summary, newly_matched=0)

    exec_times = [r.executed_at for r in candidates if r.executed_at]
    since = (min(exec_times) if exec_times
             else (run.started_at or datetime.utcnow() - timedelta(hours=1)))
    until = datetime.utcnow() + timedelta(minutes=5)

    pull = await asyncio.to_thread(conn.pull, cfg, since=since, until=until)
    if not pull.ok:
        # `pull.error` is persisted to IntegrationCredential.last_verified_error,
        # which GET /api/credentials/integrations returns. The connector already
        # keeps the tenant's response BODY out of that string (log only); this is
        # the second half of that boundary.
        local = bool((pull.detail or {}).get("refused_locally"))
        if not local:  # our own budget refusing says nothing about the credential
            await store.mark_integration_verified(integ.name, ok=False, error=pull.error)
            await db.commit()
        detail = dict(pull.detail or {})
        detail["code"] = pull.code
        detail["remediation"] = (LOCAL_REFUSAL_REMEDIATION if local
                                 else remediation_for(pull.code))
        raise ReconcileError("CONNECTOR_PULL_FAILED", pull.error or "pull failed",
                             detail=detail)

    await store.mark_integration_verified(integ.name, ok=True, error=None)
    # Committed now, not with the verdicts: the incident and case reads below
    # are tenant calls too, and this stamp would hold the write lock across
    # them (#326). The pull did succeed, whatever scoring does next.
    await db.commit()
    await _reload_rows(db, run, results)
    candidates, never_delivered = reconcile_candidates(
        run, results, reported_steps=await reported_step_ids(db, run.run_id))

    scope_host = host if host is not None else await resolve_run_host(db, run)
    eligible, host_scope = scope_to_host(pull.observations, scope_host)
    window_ends = await match_window_ends(db, run.run_id, results,
                                          window_seconds=window_seconds)
    # #347: the pull is the HOST's alerts, and a row's window reaches into the
    # runs that followed this one there. Place the run among them first; a
    # credit an earlier version took from another run is withdrawn here, so
    # its row is matched again below against this run's own alerts.
    attribution = await run_attribution(
        db, run, candidates, host=host_scope["host"],
        window_seconds=window_seconds, window_ends=window_ends)
    withdrawn = await withdraw_foreign_credits(db, run, candidates, attribution)
    if withdrawn:
        # A withdrawal is a write, and the incident and case reads below are
        # tenant calls: committed here so it does not hold SQLite's one write
        # lock across them (#326). The rows are still judged again in this
        # pass. If this reconcile fails after this point the withdrawal stays,
        # with its note on the row, and the next review judges the row.
        await db.commit()
    refused: list[dict[str, Any]] = []
    verdicts = reconcile(candidates, eligible, window_seconds=window_seconds,
                         window_seconds_by_type=window_by_type(),
                         window_end_by_result=window_ends,
                         attribution=attribution, refused=refused,
                         already_credited=await credited_alert_ids(db, run.run_id))

    # ── what the scorer cannot know on its own: the pull context ──────────
    truncation = (pull.detail or {}).get("truncation")
    by_ext = {a.external_id: a for a in eligible if a.external_id}
    matched_ext = [v.alert_external_id for v in verdicts if v.matched and v.alert_external_id]
    ctx: dict[str, Any] = {
        "basis": "reconcile",
        "unscoped": host_scope["host"] is None,
        # No host to scope against at all (push runs, a vanished agent row,
        # no `host` override): a detect match is UNSCOPED_MATCH, not detected.
        "host_unresolved": host_scope["host"] is None,
        "truncated": bool(truncation),
        "dropped": pull.dropped,
        "alert_incidents": {e: getattr(by_ext.get(e), "incident_id", None) for e in matched_ext},
    }
    scenario = (await db.execute(
        select(Scenario).where(Scenario.scenario_id == run.scenario_id))).scalar_one_or_none()
    family = kpi_family(getattr(scenario, "primary_kpi", None),
                        getattr(scenario, "threshold", None))
    incidents_queries = 0
    if (family == CORRELATION and host_scope["host"] is not None
            and not any(ctx["alert_incidents"].values())
            and hasattr(conn, "pull_incidents")):
        # The tenant put no incident id on the alerts: one more read, the
        # incident list for the same window, scoped to the run's host. Only
        # for correlation-shaped scenarios — accuracy never needs it.
        ipull = await asyncio.to_thread(conn.pull_incidents, cfg, since=since, until=until)
        incidents_queries = _pages_issued(ipull.detail)
        if ipull.ok:
            want = host_scope["host"]
            ctx["incidents"] = [i for i in ipull.incidents
                                if any(h.lower() == want for h in i.hosts)]
            ctx["incidents_truncated"] = bool((ipull.detail or {}).get("truncated"))
        else:
            ctx["incidents_error"] = {"code": ipull.code, "error": ipull.error,
                                      "remediation": _remediation_for_pull(ipull)}

    # The case ledger is built BEFORE scoring so ctx["merge_class"] is there for
    # the one guard that reads it; it is disposition CONTEXT and writes nothing
    # onto a Result. EVERY reconcile rebuilds it, a zero-match one included,
    # from the stored ledger's alerts plus this reconcile's matches: a late
    # match is the case the ledger exists for (spec §4.2), and it is only a
    # split if the earlier alerts are still in the population.
    case_queries = 0
    ledger: Optional[dict] = None
    population, fresh = ledger_population(run.case_ledger, by_ext, matched_ext,
                                          integration=cfg.integration_name,
                                          source=connector_kind,
                                          tenant=case_ledger_tenant(cfg))
    if withdrawn:
        # An alert whose credit was just withdrawn is another run's: its case
        # says nothing about how THIS run's alerts were grouped.
        gone = {w["alert_external_id"] for w in withdrawn}
        population = [a for a in population if a.external_id not in gone]
        fresh = [a for a in fresh if a.external_id not in gone]
    if population and hasattr(conn, "pull_cases"):
        ledger, case_queries = await build_and_store_case_ledger(
            db, run, conn=conn, cfg=cfg, alerts=population, bridge_alerts=fresh,
            basis="alert_incident_ids", keep_stored_on_read_failure=True)
        if ledger.get("stored_ledger_kept"):
            # A failed read never withholds: the stored claim is not re-proven.
            ctx["merge_class"] = "PENDING"
        else:
            ctx["merge_class"] = ledger["merge_class"]
            # What the ledger classified: the withhold applies only when it
            # covers every cased alert the KPI counts (measures.ledger_covers).
            ctx["case_ledger_alerts"] = {a["external_id"]: a["case_id"]
                                         for a in ledger["alerts"] if a.get("case_id")}

    await _reload_rows(db, run, results)  # the incident and case reads were out since
    # A row credited meanwhile (/observations, or an operator's validate) keeps
    # that credit: the matches above were made on rows that were unobserved, as
    # every later review skips an observed one. A cross-label match also yields
    # when its alert was credited meanwhile, the matcher's ``already_credited``.
    observed = {r.id for r in results if r.observed}
    credited = await credited_alert_ids(db, run.run_id)
    verdicts = [v for v in verdicts if v.result_id not in observed
                and not (v.matched_via and v.alert_external_id in credited)]
    kept = {v.alert_external_id for v in verdicts if v.matched}
    ctx["alert_incidents"] = {e: i for e, i in ctx["alert_incidents"].items() if e in kept}
    summary, newly = await apply_verdicts(db, run.run_id, results, verdicts,
                                          source=f"{connector_kind}:{integ.name}",
                                          pull_context=ctx, observations=eligible,
                                          window_seconds=window_seconds,
                                          attribution=attribution, refused=refused,
                                          withdrawn=withdrawn)
    summary["pulled"] = len(pull.observations)
    # Ledger units: every tenant page read is one query; the incidents read
    # counts its own pages when it was attempted (ok or not).
    summary["queries_issued"] = _pages_issued(pull.detail) + incidents_queries + case_queries
    if ledger is not None:
        summary["case_ledger"] = {"merge_class": ctx["merge_class"], "code": ledger["code"]}
        if ledger.get("stored_ledger_kept"):
            summary["case_ledger"]["stored_ledger_kept"] = True
    summary["host_scope"] = host_scope
    summary["host_source"] = host_source(host, host_scope)
    if "incidents" in ctx:
        summary["incidents_considered"] = len(ctx["incidents"])
    if "incidents_error" in ctx:
        summary["incidents_error"] = ctx["incidents_error"]
    summary["verdicts"] = [v.to_dict() for v in verdicts if v.matched]

    warnings: list[str] = attribution_warnings(summary)
    if never_delivered:
        # A composed run whose beacon task was never collected: only its
        # in-process (EAL) steps were candidates.
        summary["never_delivered"] = True
        warnings.append(NEVER_DELIVERED_WARNING)
    if host_scope["host"] is None:
        warnings.append(
            "unscoped: this run has no resolvable target host, so an alert from "
            "ANY endpoint in the tenant could match. A matched detect expectation "
            "is therefore recorded pending (UNSCOPED_MATCH) with no MTTD, not "
            "detected; reconcile again with ?host=<the endpoint it ran on> to "
            "credit it.")
    if truncation:
        summary["truncated"] = True
        summary["truncation"] = truncation
        warnings.append(
            f"the tenant holds {truncation.get('total_count')} alerts in this window "
            f"and {truncation.get('returned')} were fetched ({truncation.get('pages')} "
            f"page(s), cap {truncation.get('max_pages')}) — coverage below is a floor, "
            f"not a measurement.")
    if pull.dropped:
        # Never absorbed into the coverage number: these alerts existed in the
        # tenant and CortexSim could not date them, so they are NOT evidence
        # that a detection failed to fire.
        summary["dropped_unparseable_timestamps"] = pull.dropped
        warnings.append(
            f"{pull.dropped} of {pull.dropped + len(pull.observations)} alerts had "
            f"an unreadable timestamp and were not counted — coverage below is a "
            f"floor, not a measurement.")
    if warnings:
        summary["warnings"] = warnings
        summary["warning"] = " ".join(warnings)
    return ReconcileOutcome(summary=summary, newly_matched=newly)


#: ``Result.outcome_reason`` for a ``detect`` expectation that matched an alert
#: during an UNSCOPED reconcile (no resolvable host — push runs). The alert
#: could have been raised by any endpoint in the tenant, so the row stays
#: ``pending`` and gets no ``observed_at`` (no MTTD) — DOCS-03, option (c).
UNSCOPED_MATCH = "UNSCOPED_MATCH"

NEVER_DELIVERED_WARNING = (
    "never delivered: this pull run's task was never collected by a beacon, so "
    "nothing ran on the target. Its rows are not reconcile candidates and no "
    "alert was credited to them — an alert in this window came from something "
    "else on the host."
)


#: Text only a beacon puts into ``Run.output``: its per-step frame
#: (``=== STEP n/N · <step-id> · ...``, posted on ``/output``; the same shape
#: ``api.runs._STEP_HEADER_RE`` reads, unchanged since v1.0.0) and the summary
#: line ``/complete`` appends. SimCore's own markers (``--- RUN ABORTED BY
#: OPERATOR ---``, ``RUN FAILED ON RESTART``, the ``!! PLATFORM VARIANT``
#: launch notes) match neither.
_BEACON_TRACE_RE = re.compile(r"=== STEP \d+/\d+ · |^--- COMPLETION SUMMARY ---",
                              re.MULTILINE)
#: The same per-step frame, capturing its step id.
_STEP_FRAME_RE = re.compile(r"=== STEP \d+/\d+ · ([^\s·]+) · ")


async def reported_step_ids(db: AsyncSession, run_id: str) -> set[str]:
    """Steps the host gave an account of having reached: a ``StepOutcome`` row
    (written by the step's ``/output`` or the ``/complete`` steps[]) other than
    ``not_run``. What :func:`reconcile_candidates` needs for an aborted run."""
    rows = (await db.execute(
        select(StepOutcome.step_id, StepOutcome.termination)
        .where(StepOutcome.run_id == run_id))).all()
    return {sid for sid, term in rows if term != "not_run"}


def beacon_reported(run: Any) -> bool:
    """Does the run's own output show that a beacon executed it?

    True when ``Run.output`` holds a beacon step frame or a ``/complete``
    summary line. Both arrive only on the run's agent callbacks, which a
    beacon makes only after collecting the task.
    """
    output = getattr(run, "output", None)
    return bool(output) and _BEACON_TRACE_RE.search(output) is not None


def reconcile_candidates(run: Any, results: list, *,
                         reported_steps: Any = ()) -> tuple[list, bool]:
    """``(candidates, never_delivered)`` — the rows an alert may be credited to.

    A pull run whose task no beacon ever collected (``delivered_at`` NULL) did
    not execute on the target, so none of its beacon-step rows is evidence of
    anything (OPS-01). Its terminating path SHOULD already have stamped them
    ``not_executed``; this is the defence in depth for any path that did not,
    and for a run that is simply still queued.

    A composed run's EAL steps executed inside SimCore at launch, so their rows
    stay candidates. Push runs and delivered pull runs are unaffected.

    A pull run that reads ``complete`` is a candidate even with ``delivered_at``
    NULL: ``complete`` is written only by a beacon's ``/complete``, the
    classified beacon-lost path or an in-process dispatch — each proof that it
    executed — so such a row predates the ``delivered_at`` migration. Excluding
    it would make every historical run unreconcilable for no honesty gain.

    So is one whose own record carries a beacon's trace
    (:func:`beacon_reported`), whatever its status (RG-RUNS-05). ``delivered_at``
    first shipped in v1.1.0 and is added by ALTER TABLE on boot, so an in-place
    upgrade leaves every older run with it NULL; one that executed and ended
    ``failed`` or ``aborted`` was told "nothing ran on the target", which is
    false. Status alone cannot decide that — a legacy ``failed`` row may as
    well be a pre-delivery orphan — but a step frame or a completion summary in
    the run's output can only have been posted by a beacon that had the task.

    An ``aborted`` pull run that WAS delivered is narrowed to the steps the host
    reported (RG-RUNS-01, residual): ``reported_steps`` (the caller's
    :func:`reported_step_ids`), a step frame in the run's own output, or an
    in-process step. The abort wins the race with the beacon by design, so
    which steps ran is the host's to say, on its late ``/complete`` steps[]. A
    beacon that died after the abort, or predates steps[], never says it, and
    an alert on that host was credited, with an MTTD, to a step that never ran.
    Its other rows are not candidates: never credited, and the silent-row
    judgement leaves them ``pending`` (no host record), never ``missed``. The
    default ``()`` errs that way too: a caller that passes nothing credits only
    what the output itself shows ran.
    """
    from engine.orchestrator import in_process_steps  # noqa: PLC0415

    mode, status = getattr(run, "mode", None), getattr(run, "status", None)
    delivered = getattr(run, "delivered_at", None) is not None or beacon_reported(run)
    if mode == "pull" and status == "aborted" and delivered:
        ran = (set(reported_steps or ())
               | set(_STEP_FRAME_RE.findall(getattr(run, "output", None) or ""))
               | set(in_process_steps(run)))
        return [r for r in results if r.step_id in ran], False
    if mode != "pull" or delivered or status == "complete":
        return list(results), False

    ran_here = in_process_steps(run)
    return [r for r in results if r.step_id in ran_here], True


def host_source(override: Optional[str], host_scope: dict[str, Any]) -> Optional[str]:
    """Who named the host a reconcile was scoped to.

    ``"operator"`` — the DC passed it (``?host=`` / the ``/observations`` body);
    ``"run_target"`` — resolved from the run's launch agent; ``None`` — nothing
    did, and the reconcile was unscoped. Reported beside ``host_scope`` so an
    operator-asserted scope is never read as one SimCore resolved itself.
    """
    if host_scope.get("host") is None:
        return None
    return "operator" if override else "run_target"


def case_ledger_tenant(cfg: ConnectorConfig) -> Optional[str]:
    """The tenant a case ledger was read from: the per-tenant XQL ledger's key
    (``tenant_ledger_key``) of the connector's normalised base URL, or None when
    the integration's URL is unusable (the read itself then fails on config).
    Case ids are tenant-local, so this is what a refresh and a pair compare."""
    conf = cfg.config or {}
    raw = conf.get("base_url") or conf.get("fqdn") or conf.get("tenant_url")
    if not raw:
        return None
    try:
        return tenant_ledger_key(normalize_tenant_base_url(str(raw)))
    except Exception:  # noqa: BLE001 - XsiamConfigError and friends: no key, never a guess
        return None


def ledger_population(
    stored: Optional[dict], by_ext: dict[str, ObservedAlert], matched_ext: list[str], *,
    integration: str, source: str, tenant: Optional[str] = None,
) -> tuple[list[ObservedAlert], list[ObservedAlert]]:
    """The alerts a reconcile builds the case ledger from: ``(population, fresh)``.

    ``population`` is the stored ledger's alerts followed by this reconcile's
    newly matched ones (de-duplicated by external id, stored order first). Each
    is taken from this pull (``by_ext``) when the pull returned it, so a case id
    the tenant stamped since the last reconcile is seen; otherwise it is rebuilt
    from the stored entry. ``fresh`` is the subset taken from this pull: only
    those carry a host, so only they can answer the bridge's mixed-key question.

    The stored alerts are carried only when they came from this tenant: case
    ids are tenant-local. A ledger that records its ``tenant`` must match
    ``tenant``; a legacy one that does not must have been read through the same
    integration (or record none). A stored ledger that cannot be read back is
    not carried; the rebuilt ledger replaces it, and the read error is logged.
    """
    picked: dict[str, ObservedAlert] = {}
    fresh: dict[str, ObservedAlert] = {}
    same_tenant = isinstance(stored, dict) and (
        stored.get("tenant") == tenant if stored.get("tenant")
        else stored.get("integration") in (None, integration))
    if same_tenant:
        try:
            entries = [(str(e["external_id"]), e) for e in stored["alerts"]]
            for eid, e in entries:
                if eid in by_ext:
                    picked[eid] = fresh[eid] = by_ext[eid]
                    continue
                picked[eid] = ObservedAlert(
                    source=source, observed_at=datetime.fromisoformat(e["observed_at"]),
                    external_id=eid, severity=e["severity"], incident_id=e["case_id"])
        except (*LEDGER_READ_ERRORS, ValueError) as e:
            logger.warning("stored case ledger of run not carried (unreadable): %s", e)
            picked, fresh = {}, {}
    for eid in matched_ext:
        if eid in by_ext and eid not in picked:
            picked[eid] = fresh[eid] = by_ext[eid]
    return list(picked.values()), list(fresh.values())


async def build_and_store_case_ledger(
    db: AsyncSession, run: Run, *, conn: Any, cfg: ConnectorConfig,
    alerts: list[ObservedAlert], basis: str, now: Optional[datetime] = None,
    commit: bool = False, bridge_alerts: Optional[list[ObservedAlert]] = None,
    keep_stored_on_read_failure: bool = False,
) -> tuple[dict, int]:
    """Build the run's case ledger for ``alerts`` and set it on ``run.case_ledger``.

    Returns ``(ledger, queries)``. ``queries`` counts the pages of every tenant
    read ATTEMPTED, success or failure: the by-id case read, the issue-status
    read and, on a mixed-key native split, the one endpoint read of the bridge
    diagnosis (:func:`_add_bridge`, which only reads ``bridge_alerts``, default
    ``alerts``).

    * No alert carries a case id: no tenant read at all. The ledger is built
      from the alerts alone (``NO_CASE_YET`` for Medium+ alerts) with
      ``issue_read = {"ok": None}``, and a later reconcile rebuilds it once the
      tenant has grouped them. A refresh cannot: it re-reads cases only.
    * Otherwise the cases are read by id, then the issue statuses.

    Never raises on a tenant failure (``asyncio.CancelledError`` and other
    ``BaseException`` still propagate). Degradation:

    * case read fails, or any unexpected exception from a read or from
      building (logged with traceback) -> ``code="CASE_READ_FAILED"``,
      ``merge_class="PENDING"``. With ``keep_stored_on_read_failure`` and a
      stored ledger on the run, the stored ledger is NOT replaced: the returned
      ledger carries ``stored_ledger_kept: True`` and is not stored, so a
      transient failure cannot erase a good ledger;
    * unrecognised case/issue shape (:class:`CaseShapeError`), including a
      reply row for a case id that was not requested
      -> ``code="CASE_STATUS_UNRECOGNIZED"``, ``PENDING``, stored (the old
      merge claim can no longer be trusted);
    * issue read fails (the cases were read fine) -> the merge claim stands and
      ``code`` stays ``CASE_LEDGER_OK``, but every issue reads ``unread`` (never
      ``open``) and ``ledger["issue_read"] = {"ok": False, "code": <tenant
      code>, "pages": n}``. ``issue_read`` is ``{"ok": True, "pages": n}`` on
      success and ``{"ok": None}`` when the issue read was skipped.

    The issue read is skipped once the case read has failed: the tenant is
    already failing, and issue context cannot repair a PENDING merge.

    Transaction: by default this does NOT commit. On the reconcile path the
    ledger rides ``apply_verdicts``'s commit, so it persists atomically with the
    verdicts (a scoring failure rolls both back). A standalone caller passes
    ``commit=True`` or commits itself.
    """
    read_at = now or datetime.now(timezone.utc)
    queries = 0
    bare = [ledger_alert(a, None) for a in alerts]
    skipped: dict[str, Any] = {"ok": None}

    def degraded(code: str, reason: str, issue_read: dict) -> dict:
        ledger = build_case_ledger(bare, {}, basis=basis, read_at=read_at, code=code)
        ledger["merge_class"] = "PENDING"
        ledger["merge_reason"] = reason
        ledger["issue_read"] = issue_read
        return ledger

    # ``compute`` builds the ledger and nothing else. Storing and committing sit
    # AFTER it: a ``db.commit()`` inside the try was re-caught as an
    # "unexpected" ledger error and retried on a failed session. A DB error now
    # reaches the caller untouched.
    async def compute() -> dict:
        nonlocal queries
        try:
            case_ids = sorted({str(a.incident_id) for a in alerts
                               if a.incident_id not in (None, "")})
            if not case_ids:
                ledger = build_case_ledger(bare, {}, basis=basis, read_at=read_at)
                ledger["issue_read"] = skipped
                return ledger
            cpull = await asyncio.to_thread(conn.pull_cases, cfg, case_ids)
            queries += _pages_issued(cpull.detail)
            if not cpull.ok:
                ledger = degraded("CASE_READ_FAILED",
                                  f"the case read failed ({cpull.code}); no merge claim is made",
                                  skipped)
                ledger["case_read"] = {"code": cpull.code,
                                       "remediation": _remediation_for_pull(cpull)}
                return ledger
            try:
                cases = cases_from_reply(cpull.incidents, case_ids)
            except CaseShapeError as e:
                return degraded("CASE_STATUS_UNRECOGNIZED", str(e), skipped)

            status_map: dict = {}
            issue_ids = sorted({a.external_id for a in alerts if a.external_id})
            try:
                smap = await asyncio.to_thread(conn.pull_issue_status, cfg, issue_ids)
                queries += int(smap.pages)  # before the copy: a dict() copy drops .pages
                status_map = dict(smap)
                issue_read: dict[str, Any] = {"ok": True, "pages": int(smap.pages)}
            except IssueReadError as e:
                pages = _pages_issued(e.detail)
                queries += pages
                issue_read = {"ok": False, "code": e.code, "pages": pages,
                              "remediation": (LOCAL_REFUSAL_REMEDIATION
                                              if e.detail.get("refused_locally")
                                              else remediation_for(e.code))}
            try:
                ledger = build_case_ledger(
                    [ledger_alert(a, status_map.get(str(a.external_id))) for a in alerts],
                    cases, basis=basis, read_at=read_at)
            except CaseShapeError as e:
                return degraded("CASE_STATUS_UNRECOGNIZED", str(e), issue_read)
            ledger["issue_read"] = issue_read
            return ledger
        except Exception as e:  # noqa: BLE001 - context-only data must never fail reconcile
            logger.warning("case ledger degraded on unexpected %s", type(e).__name__, exc_info=True)
            ledger = degraded("CASE_READ_FAILED",
                              f"the case ledger could not be built ({type(e).__name__}); "
                              "no merge claim is made", skipped)
            return ledger

    ledger = await compute()
    # Case ids are tenant-local: record WHICH integration read them, and the
    # tenant it pointed at, so a refresh asks the same tenant (a second tenant
    # can return another case under the id) and a pair is not merged across two.
    ledger["integration"] = cfg.integration_name
    ledger["tenant"] = case_ledger_tenant(cfg)
    if (keep_stored_on_read_failure and ledger["code"] == "CASE_READ_FAILED"
            and isinstance(run.case_ledger, dict)):
        ledger["stored_ledger_kept"] = True
        return ledger, queries
    queries += await _add_bridge(db, run, ledger,
                                 alerts if bridge_alerts is None else bridge_alerts,
                                 conn=conn, cfg=cfg)
    run.case_ledger = ledger
    if commit:
        await db.commit()
    return ledger, queries


async def _add_bridge(db: AsyncSession, run: Run, ledger: dict,
                      alerts: list[ObservedAlert], *, conn: Any, cfg: ConnectorConfig) -> int:
    """Diagnose the IP-to-host bridge on a native split; returns queries spent.

    Only when ``merge_class`` is ``SPLIT_NATIVE`` and the Medium+ alerts mix an
    IP-only alert (``host is None``, e.g. NGFW) with a host-keyed one. Context
    only: sets ``ledger["bridge"]`` and appends its code to ``merge_reason``;
    never touches ``merge_class``, ``code`` or any verdict. A failed or
    unrecognised endpoint read is ``BRIDGE_UNREAD`` and never raises (the one
    request it makes is counted either way).

    Not run by :func:`refresh_case_ledger`: the stored ledger keeps no per-alert
    host, so a refresh cannot re-evaluate the mixed-key condition; it carries
    the stored diagnosis forward instead.
    """
    if ledger.get("merge_class") != "SPLIT_NATIVE" or not hasattr(conn, "pull_endpoint_ips"):
        return 0
    mp = [a for a in alerts if (a.severity or "").lower() in MEDIUM_PLUS]
    if not (any(a.host is None for a in mp) and any(a.host is not None for a in mp)):
        return 0
    host = await resolve_run_host(db, run)
    agent = None
    if getattr(run, "target", None):
        agent = (await db.execute(
            select(Agent).where(Agent.agent_id == run.target))).scalar_one_or_none()
    agent_ip = getattr(agent, "last_ip", None)
    ips = None
    spent = 0
    if host and agent_ip:
        spent = 1
        try:
            ips = await asyncio.to_thread(conn.pull_endpoint_ips, cfg, host)
        except Exception as e:  # noqa: BLE001 - context-only data must never fail reconcile
            logger.warning("bridge endpoint read failed: %s", type(e).__name__, exc_info=True)
    diag = bridge_diagnosis(host=host, agent_ip=agent_ip, endpoint_ips=ips)
    diag["read_at"] = ledger["read_at"]   # when this was computed; a refresh may carry it
    ledger["bridge"] = diag
    ledger["merge_reason"] = f"{ledger['merge_reason']}; ip-to-host bridge: {diag['code']}"
    return spent


def _remediation_for_pull(pull: Any) -> Optional[str]:
    """The remediation for a failed pull; a local refusal never blames the tenant."""
    if (pull.detail or {}).get("refused_locally"):
        return LOCAL_REFUSAL_REMEDIATION
    return remediation_for(pull.code)


def _pages_issued(detail: Optional[dict[str, Any]]) -> int:
    """Ledger units a harvest spent: ``pages`` on success, the ``page`` a failed read died on."""
    d = detail or {}
    # ``is not None``, not ``or``: a reported 0 is a real count, not a missing one.
    for key in ("pages", "page"):
        if d.get(key) is not None:
            return int(d[key])
    return 1


CASE_LEDGER_CONNECTOR = "xsiam"


@_one_review_per_run
async def refresh_case_ledger(
    db: AsyncSession, run: Run, *, fetcher: Optional[HttpFetcher] = None,
    force: bool = False, min_interval_minutes: Optional[int] = None,
) -> dict:
    """Re-read the cases named in ``run.case_ledger`` and rebuild it.

    Disposition drifts after a run (Auto Triage seals cases after a window that
    is the shipped default and tenant-configurable), so the stored ledger goes
    stale. This re-reads CASES only: the stored alerts are
    kept, and each alert's stored ``issue_closed_by`` is carried forward
    unchanged (``issue_override``), never recomputed from the restored alerts,
    which carry no issue status and would all read ``unread``. ``merge_class``
    and per-case disposition are recomputed from the fresh cases.

    Read-only toward Cortex. Raises :class:`ReconcileError`:

    * ``NO_CASE_LEDGER`` - nothing to refresh (409 at the API);
    * ``CASE_LEDGER_UNREADABLE`` - the stored ledger is corrupt;
    * ``CASE_LEDGER_TENANT_MISMATCH`` - the ledger records a ``tenant`` and the
      integration it names now points at another one (no read; stored kept). A
      legacy ledger without ``tenant`` is refreshed as before and gains one;
    * ``CONNECTOR_PULL_FAILED`` - the case read failed. The stored ledger is
      KEPT: a transient failure must not overwrite a good ledger with PENDING.
      ``detail["queries_issued"]`` carries the pages spent (the sweep counts
      them, and ``detail["status"] == 429`` trips its quota breaker).

    An unrecognised case shape does not raise to the caller: the stored ledger
    is replaced by a degraded one (``CASE_STATUS_UNRECOGNIZED``, ``PENDING``),
    because the old merge claim can no longer be trusted.

    Not refreshed, with no tenant read (``refreshed: false`` and a
    ``reason_code``; ``reason_code`` is None on a refresh that read):

    * ``CASE_LEDGER_NAMES_NO_CASE`` - the ledger names no case (``NO_CASE_YET``
      and the like); only the next reconcile can advance it;
    * ``CASE_LEDGER_READ_RECENTLY`` - the ledger was read less than
      ``min_interval_minutes`` ago (default
      ``CORTEXSIM_CASE_LEDGER_MIN_INTERVAL_MINUTES``), unless ``force``. The
      reply carries ``retry_after_seconds``. An unreadable ``read_at`` is stale.

    Transaction: this function commits (outside any ``try`` that could swallow
    it); a commit failure rolls back and propagates, and the commit is never
    retried on a failed session.
    """
    stored = run.case_ledger
    if not stored:
        raise ReconcileError("NO_CASE_LEDGER",
                             f"run '{run.run_id}' has no case ledger to refresh")
    try:
        alerts, old_cases = ledger_from_dict(stored)
        carried = {a["external_id"]: a["issue_closed_by"] for a in stored["alerts"]}
        basis = stored["basis"]
    except LEDGER_READ_ERRORS as e:
        raise ReconcileError("CASE_LEDGER_UNREADABLE", f"stored case ledger is unreadable: {e}")

    def not_refreshed(reason_code: str, reason: str, **extra: Any) -> dict:
        return {"run_id": run.run_id, "refreshed": False, "queries_issued": 0,
                "merge_class": stored.get("merge_class"), "code": stored.get("code"),
                "read_at": stored.get("read_at"), "ledger": stored,
                "reason_code": reason_code, "reason": reason, **extra}

    case_ids = sorted({a.case_id for a in alerts if a.case_id} | set(old_cases))
    if not case_ids:
        return not_refreshed(
            "CASE_LEDGER_NAMES_NO_CASE",
            "the ledger names no case to re-read; the next reconcile rebuilds it once "
            "the tenant has grouped the alerts into a case")

    if not force:
        mins = (settings.CORTEXSIM_CASE_LEDGER_MIN_INTERVAL_MINUTES
                if min_interval_minutes is None else min_interval_minutes)
        last = _read_at_of(stored)
        age = datetime.utcnow() - last if last is not None else None
        if age is not None and age < timedelta(minutes=mins):
            return not_refreshed(
                "CASE_LEDGER_READ_RECENTLY",
                f"the ledger was read at {stored.get('read_at')} UTC, inside the {mins}-minute "
                "minimum interval (CORTEXSIM_CASE_LEDGER_MIN_INTERVAL_MINUTES); "
                "pass force=true to read now",
                retry_after_seconds=math.ceil((timedelta(minutes=mins) - age).total_seconds()))

    recorded = stored.get("integration")
    if not recorded:
        # Legacy ledger: the tenant was not recorded. Only unambiguous when
        # exactly one integration may serve the connector.
        rows = await resolve_connector_integrations(CredentialStore(db), CASE_LEDGER_CONNECTOR)
        if len(rows) > 1:
            raise ReconcileError(
                "CASE_LEDGER_TENANT_UNKNOWN",
                "this ledger does not record which integration read it and more than one "
                "could have; case ids are tenant-local, so it is not refreshed",
                detail={"available": [r.name for r in rows]})
    # A recorded name that no longer exists raises INTEGRATION_NOT_FOUND (stored ledger kept).
    conn, cfg, _store, integ = await _resolve_connector(
        db, CASE_LEDGER_CONNECTOR, recorded, fetcher)
    now_tenant = case_ledger_tenant(cfg)
    if stored.get("tenant") and stored["tenant"] != now_tenant:
        raise ReconcileError(
            "CASE_LEDGER_TENANT_MISMATCH",
            f"this ledger was read from tenant '{stored['tenant']}' but integration "
            f"'{integ.name}' now points at '{now_tenant}'; case ids are tenant-local, "
            "so it is not refreshed",
            detail={"recorded": stored["tenant"], "integration": integ.name,
                    "integration_tenant": now_tenant})
    cpull = await asyncio.to_thread(conn.pull_cases, cfg, case_ids)
    pages = _pages_issued(cpull.detail)
    if not cpull.ok:
        detail = dict(cpull.detail or {})
        detail.update({"code": cpull.code, "remediation": _remediation_for_pull(cpull),
                       "queries_issued": pages})
        raise ReconcileError("CONNECTOR_PULL_FAILED", cpull.error or "case read failed",
                             detail=detail)

    read_at = datetime.now(timezone.utc)
    try:
        cases = cases_from_reply(cpull.incidents, case_ids)
        ledger = build_case_ledger(alerts, cases, basis=basis, read_at=read_at,
                                   issue_override=carried)
    except CaseShapeError as e:
        ledger = build_case_ledger(alerts, {}, basis=basis, read_at=read_at,
                                   code="CASE_STATUS_UNRECOGNIZED", issue_override=carried)
        ledger["merge_class"] = "PENDING"
        ledger["merge_reason"] = str(e)
    ledger["issue_read"] = stored.get("issue_read", {"ok": None})
    ledger["integration"] = integ.name
    ledger["tenant"] = now_tenant
    if stored.get("bridge") and ledger["merge_class"] == "SPLIT_NATIVE":
        # Carried, not re-read: the stored ledger keeps no per-alert host, so the
        # mixed-key condition cannot be re-evaluated here (see _add_bridge).
        # Marked ``carried`` with its ORIGINAL ``read_at``: a snapshot, not a fresh read.
        ledger["bridge"] = {**stored["bridge"], "carried": True}
        ledger["merge_reason"] += f"; ip-to-host bridge: {stored['bridge'].get('code')}"

    run.case_ledger = ledger
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return {"run_id": run.run_id, "refreshed": True, "queries_issued": pages,
            "merge_class": ledger["merge_class"], "code": ledger["code"],
            "read_at": ledger["read_at"], "ledger": ledger, "reason_code": None,
            "previous_merge_class": stored.get("merge_class")}


def _ledger_terminal(ledger: dict) -> bool:
    """Nothing a re-read could change: every case sealed (resolved and not
    ``auto_resolved``), the merge settled (not ``PENDING``) and every case an
    alert names present in the ledger. An ``auto_resolved`` case can still
    reopen, a ``PENDING`` merge may resolve, and a missing case may be
    returned next time, so none of those is terminal. Any shape this cannot
    read is not terminal either (the refresh then reports it)."""
    cases = ledger.get("cases")
    alerts = ledger.get("alerts")
    if not isinstance(cases, list) or not cases or not isinstance(alerts, list):
        return False
    if ledger.get("merge_class") == "PENDING":
        return False
    if not all(isinstance(c, dict) and c.get("sealed") is True for c in cases):
        return False
    have = {c.get("case_id") for c in cases}
    return all(isinstance(a, dict) and (not a.get("case_id") or a["case_id"] in have)
               for a in alerts)


def _ledger_names_no_case(ledger: dict) -> bool:
    """The ledger names no case at all: ``cases`` is an empty list and no alert
    carries a ``case_id`` -- the test :func:`refresh_case_ledger` applies before
    answering ``CASE_LEDGER_NAMES_NO_CASE`` with no read. Only a readable shape
    qualifies; anything else stays eligible so the refresh reports it."""
    cases = ledger.get("cases")
    alerts = ledger.get("alerts")
    if not isinstance(alerts, list) or not isinstance(cases, list) or cases:
        return False
    return all(isinstance(a, dict) and not a.get("case_id") for a in alerts)


def _read_at_of(ledger: dict) -> Optional[datetime]:
    try:
        return coerce_utc(ledger.get("read_at"))
    except Exception:  # noqa: BLE001 - unreadable read_at: treat as stale
        return None


def _read_age_ok(ledger: dict, now: datetime, min_interval: timedelta) -> bool:
    read_at = _read_at_of(ledger)
    return read_at is None or now - read_at >= min_interval


async def refresh_case_ledgers_once(
    db: AsyncSession, *, window_hours: int, max_runs: int,
    min_interval_minutes: Optional[int] = None,
    fetcher: Optional[HttpFetcher] = None,
) -> dict[str, int]:
    """One bounded sweep over stored case ledgers (opt-in: called only from
    ``auto_reconcile_loop``, i.e. only with ``CORTEXSIM_AUTO_RECONCILE`` on).

    Candidates are runs with a stored ``case_ledger`` whose ``Run.started_at``
    (the run's own timestamp, naive UTC) is within ``window_hours``. A run is
    skipped (no tenant call) when its ledger's ``read_at`` is younger than
    ``min_interval_minutes``, when every case in it is sealed (terminal), or
    when it names no case at all (``NO_CASE_YET`` and the like): the refresh
    would answer ``CASE_LEDGER_NAMES_NO_CASE`` without a read, so its
    ``read_at`` never advances and it would sort first on every sweep, taking
    a slot from a ledger that can be read; only a reconcile advances it. A
    malformed ledger stays eligible so the refresh reports it. Eligible runs are ordered least-recently-read first, so a window larger than
    ``max_runs`` rotates instead of starving older runs. At most ``max_runs``
    are attempted per sweep; every tenant page is counted in ``queries_issued``;
    a quota error (HTTP 429) stops the whole sweep, and so does a refusal by
    CortexSim's own request budget, reported apart. Returns
    ``{"refreshed", "skipped", "queries_issued", "quota_tripped", "refused_locally"}``.
    """
    if min_interval_minutes is None:
        min_interval_minutes = settings.CORTEXSIM_CASE_LEDGER_MIN_INTERVAL_MINUTES
    min_interval = timedelta(minutes=min_interval_minutes)
    cutoff = datetime.utcnow() - timedelta(hours=window_hours)
    now = datetime.utcnow()  # coerce_utc yields naive UTC
    rows = (await db.execute(select(Run.run_id, Run.case_ledger).where(Run.started_at >= cutoff)
                             )).all()
    # Plain-data snapshot: a rollback in one refresh expires every ORM instance
    # in this session, so the loop must not touch instances loaded before it.
    eligible = []
    for run_id, ledger in rows:
        if not ledger or not isinstance(ledger, dict):
            continue
        if (_ledger_terminal(ledger) or _ledger_names_no_case(ledger)
                or not _read_age_ok(ledger, now, min_interval)):
            continue
        eligible.append((_read_at_of(ledger) or datetime.min,
                         run_id))
    eligible.sort()
    refreshed = skipped = queries = 0
    tripped = False
    refused_locally = False
    for _read_at, run_id in eligible[:max_runs]:
        try:
            run = (await db.execute(select(Run).where(Run.run_id == run_id))).scalar_one()
            out = await refresh_case_ledger(db, run, fetcher=fetcher,
                                            min_interval_minutes=min_interval_minutes)
        except ReconcileError as e:
            skipped += 1
            detail = e.detail if isinstance(e.detail, dict) else {}
            queries += int(detail.get("queries_issued") or 0)
            if _is_quota_error(e):
                if detail.get("refused_locally"):
                    refused_locally = True
                    logger.warning("case-ledger refresh: CortexSim's own request budget "
                                   "refused the read (%s) - sweep stopped", e.code)
                else:
                    tripped = True
                    logger.warning("case-ledger refresh: tenant reported quota exhaustion "
                                   "(%s) - sweep circuit-broken", e.code)
                break
            logger.debug("case-ledger refresh skip run=%s: %s", run_id, e.code)
            continue
        except Exception:  # noqa: BLE001 - e.g. a failed commit; the session was rolled back
            skipped += 1
            logger.warning("case-ledger refresh failed run=%s", run_id, exc_info=True)
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
            continue
        queries += int(out["queries_issued"])
        if out["refreshed"]:
            refreshed += 1
        else:
            skipped += 1
    return {"refreshed": refreshed, "skipped": skipped, "queries_issued": queries,
            "quota_tripped": int(tripped),
            "refused_locally": int(refused_locally)}


async def resolve_run_host(db: AsyncSession, run: Run) -> Optional[str]:
    """The hostname the run executed on, or None when it cannot be known.

    ``Run.target`` is the launch agent id; the beacon registered its hostname.
    Push-mode runs and runs whose agent row is gone resolve None, which the
    caller reports as *unscoped* rather than silently matching tenant-wide.
    """
    target = getattr(run, "target", None)
    if not target:
        return None
    agent = (await db.execute(
        select(Agent).where(Agent.agent_id == target))).scalar_one_or_none()
    if agent is None or not agent.hostname:
        return None
    return agent.hostname


def _reported_at_map(host_rows: list) -> dict[str, Any]:
    """When each step's host record says it had finished: ``/output`` arrival,
    else the ``/complete`` record."""
    return {so.step_id: so.started_at or so.recorded_at for so in host_rows}


def result_window_end(result: Any, *, window_seconds: int,
                      by_type: dict[str, int],
                      reported_at: Optional[dict[str, Any]]) -> Optional[datetime]:
    """THE window end for one Result -- the one value both the matcher's upper
    bound and the silent-row judgement use (round 4 C-1 rule 3, round 5 C-1R).

    ``max(executed_at, the step's host record) + window``. The lower bound and
    the MTTD start stay ``executed_at``. None when the row has no executed_at.
    """
    executed_at = getattr(result, "executed_at", None)
    if executed_at is None:
        return None
    start = executed_at
    reported = (reported_at or {}).get(getattr(result, "step_id", None))
    if reported is not None and reported > start:
        start = reported
    window = by_type.get(getattr(result, "signal_type", None), window_seconds)
    return start + timedelta(seconds=window)


async def match_window_ends(db: AsyncSession, run_id: str, results: list, *,
                            window_seconds: int) -> dict[Any, datetime]:
    """``{result_id: window_end}`` for the matcher, from the run's host records."""
    host_rows = (await db.execute(
        select(StepOutcome).where(StepOutcome.run_id == run_id))).scalars().all()
    reported = _reported_at_map(host_rows)
    by_type = window_by_type()
    out: dict[Any, datetime] = {}
    for r in results:
        end = result_window_end(r, window_seconds=window_seconds, by_type=by_type,
                                reported_at=reported)
        if end is not None and getattr(r, "id", None) is not None:
            out[r.id] = end
    return out


# ---------------------------------------------------------------------------
# Which run an alert belongs to (#347)
# ---------------------------------------------------------------------------

#: How a row's note names the alert that credited it across the BIOC /
#: Analytics BIOC label (``MatchVerdict.matched_via``, #346). The report and
#: the console read the note.
_CREDITED_BY = {"abioc": "an Analytics BIOC", "bioc": "a BIOC"}

#: The columns of another run's rows the attribution rule reads. Plain column
#: rows, never ``Result`` entities: a partly loaded entity would sit in the
#: session's identity map and be handed to the next ``select(Result)``.
_SIBLING_ROW_COLUMNS = (
    Result.id, Result.run_id, Result.step_id, Result.signal_type,
    Result.expected_detection, Result.detection_id, Result.detection_name,
    Result.mitre_technique, Result.executed_at,
)
_SIBLING_CHUNK = 500


async def run_attribution(
    db: AsyncSession, run: Run, candidates: list, *, host: Optional[str],
    window_seconds: int, window_ends: dict[Any, datetime],
) -> Optional[Attribution]:
    """The run's place among the runs near it, for the one-run rule.

    None when the run has no host to place it on: an unscoped reconcile
    credits no ``detect`` row at all (``UNSCOPED_MATCH``).

    ``host`` is the scope host of this reconcile (resolved, or the operator's
    ``?host=``). The other runs are every pull run a beacon collected whose
    time overlaps this run's match windows, each with its rows: on this host
    they decide whose alert a later one is; on another host they contend only
    for an alert that names no host. A run took its host over at its launch
    (``started_at``), or at ``delivered_at`` when it was queued behind a run
    still executing there (``Attribution.held_from``).
    """
    short = _short_host(host)
    if not short:
        return None
    by_type = window_by_type()
    widest = timedelta(seconds=max([window_seconds, *by_type.values()]))
    starts = [r.executed_at for r in candidates if r.executed_at]
    first = min(starts) if starts else (run.started_at or datetime.utcnow())
    last = max(window_ends.values()) if window_ends else first + widest

    host_of = {agent_id: _short_host(name) for agent_id, name in (await db.execute(
        select(Agent.agent_id, Agent.hostname))).all() if name}
    others: dict[str, HostRun] = {}
    for rid, scenario_id, target, status, started_at, delivered_at, completed_at in (
            await db.execute(
                select(Run.run_id, Run.scenario_id, Run.target, Run.status,
                       Run.started_at, Run.delivered_at, Run.completed_at)
                .where(Run.run_id != run.run_id, Run.mode == "pull",
                       Run.started_at <= last,
                       func.coalesce(Run.completed_at, Run.started_at) >= first - widest)
            )).all():
        if delivered_at is None and status != "complete":
            continue  # no beacon collected it: it ran nothing and raised nothing
        others[rid] = HostRun(run_id=rid, began_at=delivered_at or started_at,
                              ended_at=completed_at, launched_at=started_at,
                              host=host_of.get(target), scenario_id=scenario_id, rows=[])
    ids = list(others)
    for i in range(0, len(ids), _SIBLING_CHUNK):
        for row in (await db.execute(select(*_SIBLING_ROW_COLUMNS).where(
                Result.run_id.in_(ids[i:i + _SIBLING_CHUNK])))).all():
            others[row.run_id].rows.append(row)

    own = HostRun(run_id=run.run_id,
                  began_at=run.delivered_at or run.started_at or first,
                  ended_at=run.completed_at, launched_at=run.started_at,
                  host=short, scenario_id=run.scenario_id,
                  rows=candidates, row_ends=window_ends)
    return Attribution(own, list(others.values()), window_seconds=window_seconds,
                       window_seconds_by_type=by_type)


def _alert_from_observation(obs: Observation) -> Optional[ObservedAlert]:
    """The alert a stored ``Observation`` recorded, rebuilt for a re-review.

    From the untouched record it kept (the connector's own normaliser, else the
    manual-import reader); from its columns when the record no longer reads.
    The time is always the stored one: that is the instant that was credited.
    """
    if obs.observed_at is None:
        return None
    alert: Optional[ObservedAlert] = None
    raw = obs.raw if isinstance(obs.raw, dict) else None
    if raw:
        kind = (obs.source or "").split(":", 1)[0]
        normalize = getattr(get_connector(kind), "_normalize_alert", None)
        try:
            alert = (normalize(raw) if normalize is not None
                     else ObservedAlert.from_dict(raw, default_source=kind or "manual"))
        except Exception:  # noqa: BLE001 - an old record must not fail a reconcile
            alert = None
    if alert is None:
        alert = ObservedAlert(source=obs.source, observed_at=obs.observed_at,
                              external_id=obs.external_id, name=obs.name,
                              alert_source=obs.alert_source)
    alert.observed_at = obs.observed_at
    return alert


def _refusal_text(attribution: Attribution, reason: Optional[str],
                  run_id: Optional[str]) -> str:
    """One clause saying why this run may not take an alert."""
    other = attribution.describe(run_id)
    if reason == LATER_RUN_STARTED:
        return f"it fired after run {other} had started on this host"
    if reason == RUN_NOT_BEGUN:
        return f"it fired before this run began on the host, while run {other} was running"
    if reason == TIED_TO_ANOTHER_RUN:
        return f"it carries the rule name or id of run {other}"
    if reason == AMBIGUOUS_RUNS:
        return "it matches more than one run and nothing ties it to one"
    return "it could not be attributed to this run"


async def withdraw_foreign_credits(
    db: AsyncSession, run: Run, results: list, attribution: Optional[Attribution],
) -> list[dict[str, Any]]:
    """Take back a stored credit the one-run rule refuses (#347). Not committed.

    A row is re-reviewed only when an alert on record credited it: an
    ``Observation`` whose time IS the row's ``observed_at`` (the mark
    ``api.results._engine_evidence`` reads). An operator's attestation has
    none and is never touched. The alert is rebuilt from the stored record and
    put to the same rule a fresh match is; a stored credit whose keys no
    longer recompute is judged by the clock alone.

    A refused credit is withdrawn in the open: the row goes back to
    unobserved and unjudged (so this same reconcile can credit it from the
    run's own alert, or judge it silent), its note says which alert and why,
    the ``Observation`` stays on the run with no row, and the caller reports
    the list. Nothing is rewritten until a reconcile of the run is asked for.
    """
    if attribution is None:
        return []
    by_result: dict[int, list[Observation]] = {}
    for obs in (await db.execute(
            select(Observation).where(Observation.run_id == run.run_id,
                                      Observation.result_id.is_not(None))
            .order_by(Observation.id))).scalars().all():
        by_result.setdefault(obs.result_id, []).append(obs)

    withdrawn: list[dict[str, Any]] = []
    for r in results:
        if not r.observed or r.observed_at is None:
            continue
        obs = next((o for o in by_result.get(r.id, ())
                    if o.observed_at == r.observed_at), None)
        if obs is None:
            continue
        alert = _alert_from_observation(obs)
        if alert is None:
            continue
        keys = _correlation_keys(r, alert) or [STORED_KEY]
        decision = attribution.decide(alert, keys)
        if decision.allowed:
            continue
        why = _refusal_text(attribution, decision.reason, decision.run_id)
        label = obs.external_id or obs.name or "n/a"
        note = (f"credit withdrawn on re-review: alert {label} at "
                f"{obs.observed_at.isoformat(timespec='seconds')} UTC is not this run's ({why})")
        withdrawn.append({
            "result_id": r.id, "step_id": r.step_id,
            "alert_external_id": obs.external_id, "alert_name": obs.name,
            "observed_at": obs.observed_at.isoformat(),
            "mttd_seconds": r.mttd_seconds, "reason": decision.reason,
            "run_id": decision.run_id,
        })
        r.observed = False
        r.observed_at = None
        r.alert_action = None
        r.alert_outcome = None
        r.outcome = None
        r.outcome_reason = None
        if r.expected_outcome == "prevent" and r.kpi_verdict in ("pass", "fail"):
            # The verdict was read off the other run's alert.
            r.kpi_verdict = "pending"
        if note not in (r.notes or ""):
            r.notes = ((r.notes + " | ") if r.notes else "") + note
        obs.result_id = None
    return withdrawn


async def credited_alert_ids(db: AsyncSession, run_id: str) -> set[str]:
    """The external ids of the alerts on record against a row of this run.

    What the matcher must not use for a second BIOC / Analytics BIOC
    cross-label credit (``reconcile(already_credited=...)``): its own
    consumption lasts one pass, and the next reconcile would otherwise hand
    the same alert to the next unobserved row.
    """
    return {ext for ext in (await db.execute(
        select(Observation.external_id).where(
            Observation.run_id == run_id, Observation.result_id.is_not(None),
            Observation.external_id.is_not(None)))).scalars().all()}


def step_at(when: datetime, reported: list[tuple[datetime, str]]) -> Optional[str]:
    """The step that was running at ``when``, from the host's step records.

    ``reported`` is ``(time the step reported, step id)`` in time order; a
    step reports when it ends (``StepOutcome.started_at``). The step running
    at ``when`` is therefore the first to report at or after it; an alert
    later than every record follows the last step. None with no record.
    """
    for at, step_id in reported:
        if at >= when:
            return step_id
    return reported[-1][1] if reported else None


def _additional_entries(attribution: Attribution, alerts: list, host_rows: list,
                        results: list) -> list[dict[str, Any]]:
    """The run's alerts that match no expected row, as stored and served."""
    reported = sorted(
        ((so.started_at or so.recorded_at, so.step_id) for so in host_rows
         if so.termination != "not_run" and (so.started_at or so.recorded_at) is not None),
        key=lambda pair: pair[0])
    names = {r.step_id: r.step_name for r in results if r.step_id}
    out = []
    for alert in attribution.additional(alerts):
        step_id = step_at(alert.observed_at, reported)
        out.append({
            "alert_external_id": alert.external_id, "alert_name": alert.name,
            "alert_source": getattr(alert, "alert_source", None),
            "techniques": list(alert.techniques or ()),
            "severity": alert.severity,
            "action": getattr(alert, "action_pretty", None) or getattr(alert, "action", None),
            "alert_outcome": getattr(alert, "outcome", None),
            "observed_at": alert.observed_at.isoformat(),
            "step_id": step_id, "step_name": names.get(step_id),
        })
    return out


def _refused_alerts(refused: Optional[list[dict[str, Any]]],
                    attribution: Attribution) -> list[dict[str, Any]]:
    """The matcher's refusals, one entry per alert (it refuses per row)."""
    by_alert: dict[Any, dict[str, Any]] = {}
    for item in refused or ():
        alert = item["alert"]
        key = alert.external_id or (alert.observed_at, alert.name)
        entry = by_alert.get(key)
        if entry is None:
            other = attribution.known(item.get("run_id"))
            entry = by_alert[key] = {
                "alert_external_id": alert.external_id, "alert_name": alert.name,
                "alert_source": getattr(alert, "alert_source", None),
                "observed_at": alert.observed_at.isoformat(),
                "matched_on": list(item.get("matched_on") or ()),
                "reason": item.get("reason"), "run_id": item.get("run_id"),
                "scenario_id": other.scenario_id if other is not None else None,
                "runs": list(item.get("runs") or ()), "result_ids": [],
            }
        if item["result_id"] not in entry["result_ids"]:
            entry["result_ids"].append(item["result_id"])
    return list(by_alert.values())


def _alert_entry_key(entry: dict[str, Any]) -> Any:
    return entry.get("alert_external_id") or (entry.get("observed_at"), entry.get("alert_name"))


def _record_attribution(
    run: Run, attribution: Attribution, alerts: list, *, source: str,
    refused: Optional[list[dict[str, Any]]], withdrawn: Optional[list[dict[str, Any]]],
    host_rows: list, results: list, credited: set,
) -> dict[str, Any]:
    """Store what this review found on ``run.alert_attribution``; return the
    keys the reconcile summary gains. Not committed (it rides the caller's).

    ``additional`` is the run's alerts that match no expected row (#346);
    ``unattributed`` the ones that match this run and another with nothing to
    single one out (#347). An entry stored by an earlier review is kept when
    its alert was not in this pull (the tenant ages alerts out; a manual batch
    is a sample) and replaced by this review's answer when it was. A stored
    alert that has since credited a row (``credited``: the external ids on
    record against a row) is dropped: it is a detection now.
    """
    not_credited = _refused_alerts(refused, attribution)
    unattributed = [e for e in not_credited if e["reason"] == AMBIGUOUS_RUNS]
    seen = {a.external_id or (a.observed_at.isoformat(), a.name)
            for a in alerts if a.observed_at is not None}
    stored = run.alert_attribution if isinstance(run.alert_attribution, dict) else {}

    def kept(name: str) -> list[dict[str, Any]]:
        return [e for e in stored.get(name) or ()
                if isinstance(e, dict) and _alert_entry_key(e) not in seen
                and e.get("alert_external_id") not in credited]

    additional = sorted(
        kept("additional") + _additional_entries(attribution, alerts, host_rows, results),
        key=lambda e: e.get("observed_at") or "")
    run.alert_attribution = {
        **stored,
        "reviewed_at": datetime.utcnow().isoformat(),
        "source": source,
        "host": attribution.run.host,
        "additional": additional,
        "unattributed": kept("unattributed") + unattributed,
    }
    out: dict[str, Any] = {"additional_detections": additional}
    if not_credited:
        out["not_credited"] = not_credited
    if unattributed:
        out["unattributed"] = len(unattributed)
    if withdrawn:
        out["withdrawn_credits"] = list(withdrawn)
    return out


def attribution_warnings(summary: dict[str, Any]) -> list[str]:
    """The warnings a reconcile summary owes for what attribution did."""
    warnings: list[str] = []
    withdrawn = summary.get("withdrawn_credits") or []
    if withdrawn:
        warnings.append(
            f"{len(withdrawn)} stored credit(s) were withdrawn: the alert that credited "
            f"them belongs to another run on this host (withdrawn_credits lists them).")
    if summary.get("unattributed"):
        warnings.append(
            f"{summary['unattributed']} alert(s) match this run and another, with nothing "
            f"to tie them to one, and were credited to neither (not_credited lists them).")
    return warnings


async def apply_verdicts(
    db: AsyncSession, run_id: str, results: list[Result], verdicts: list, source: str,
    *, pull_context: Optional[dict[str, Any]] = None,
    observations: Optional[list] = None,
    window_seconds: int = DEFAULT_WINDOW_SECONDS,
    attribution: Optional[Attribution] = None,
    refused: Optional[list[dict[str, Any]]] = None,
    withdrawn: Optional[list[dict[str, Any]]] = None,
) -> tuple[dict[str, Any], int]:
    """Persist matched verdicts (observed/observed_at), emit SSE, summarise.

    ``pull_context`` is what the reconcile path knows and the scorer cannot
    (host scope, truncation, the matched alerts' incident ids); it is what
    turns matched/seeded into a Detection-Accuracy measurement and incident
    membership into a correlation rate. Omitted by the completion-time score,
    where nothing has been measured yet.

    ``observations`` is the alert list the verdicts were matched against; the
    matched alert's untouched record is persisted as an ``Observation`` row.
    ``window_seconds`` is the match window for every type ``window_by_type``
    does not override; it decides when a silent row's window has closed.

    Outcomes: a ``prevent`` expectation is judged by
    :func:`engine.outcome.evaluate_prevent` (two witnesses: the alert and the
    host); a ``detect`` expectation that matched is ``detected``. A row the host
    already marked ``not_reached`` / ``not_executed`` is never re-judged here.

    ``attribution`` is the one-run rule the verdicts were matched under
    (:func:`run_attribution`); with it, the alerts the matcher ``refused`` and
    the stored credits :func:`withdraw_foreign_credits` took back
    (``withdrawn``) are recorded on ``Run.alert_attribution`` and reported in
    the summary (``not_credited``, ``unattributed``, ``withdrawn_credits``),
    with the run's alerts that match no expected row (``additional_detections``,
    #346): listed on the run, credited to nothing, outside Detection Accuracy.

    Returns ``(summary, newly_matched)``.
    """
    by_id = {r.id: r for r in results}
    # Loaded BEFORE the loop: the run's profile mode and block-mode status are
    # inputs to every prevent verdict.
    run = (await db.execute(select(Run).where(Run.run_id == run_id))).scalar_one_or_none()
    host_rows = (await db.execute(
        select(StepOutcome).where(StepOutcome.run_id == run_id))).scalars().all()
    terminations = {so.step_id: so.termination for so in host_rows}
    # #323: the exit status the host recorded beside each termination. An
    # `exited` step with a non-zero status FAILED on the host, so its silence
    # is not a miss (engine.outcome.silent_detect_verdict).
    exit_codes = {so.step_id: so.exit_code for so in host_rows}
    # When each step's host record says it had finished (``/output`` arrival,
    # else the ``/complete`` record): the silent-row window starts there.
    reported_at = _reported_at_map(host_rows)
    alerts = list(observations or [])
    by_ext = {a.external_id: a for a in alerts if getattr(a, "external_id", None)}
    unscoped = bool(pull_context and pull_context.get("unscoped"))
    host_unresolved = bool(pull_context and pull_context.get("host_unresolved"))
    seen_obs = await _existing_observation_keys(db, run_id)

    matched = 0
    unscoped_matches = 0
    applied: list[tuple[Any, Result]] = []
    for v in verdicts:
        if not v.matched:
            continue
        result = by_id.get(v.result_id)
        if result is None:
            continue
        # The alert is evidence either way, so it is recorded once per
        # (result, alert) — a re-evaluation must not duplicate it.
        alert = _matched_alert(v, alerts, by_ext)
        key = _observation_key(result.id, v.alert_external_id, v.observed_at, v.alert_name)
        if key not in seen_obs:
            seen_obs.add(key)
            db.add(Observation(
                run_id=run_id, result_id=result.id, source=source,
                external_id=v.alert_external_id, observed_at=v.observed_at,
                name=v.alert_name, alert_source=v.alert_source,
                action=getattr(alert, "action", None),
                action_pretty=getattr(alert, "action_pretty", None),
                alert_outcome=v.alert_outcome,
                raw=getattr(alert, "raw", None),
            ))
        if result.outcome in EXCLUDED_FROM_DENOMINATOR:
            # The host says this step never ran: an alert inside its window came
            # from something else. Never observed, never MTTD, never re-judged.
            continue
        if host_unresolved and result.expected_outcome != "prevent":
            if result.observed or result.outcome in (OUTCOME_DETECTED, OUTCOME_PREVENTED):
                # RG-RUNS-02: the row is ALREADY credited — by an earlier
                # host-scoped match or an operator attestation. An alert that
                # cannot be attributed to a host is not evidence against that
                # credit. Rewriting the outcome here left `observed`,
                # `observed_at` and the MTTD on a row that read pending: 0 %
                # coverage beside an average MTTD. The alert stays on record
                # (the Observation above); the row is not touched.
                continue
            # DOCS-03 (option c): with no host to scope against, the alert
            # could be ANY endpoint's. A detect expectation is not met by it:
            # the row stays pending, unobserved, with no observed_at and so no
            # MTTD. The alert is on record (the Observation above) and named
            # in the notes; a host-scoped reconcile can still credit it.
            # (Prevent rows keep their own two-witness rule:
            # PASS_WITHHELD_UNSCOPED.)
            result.outcome = OUTCOME_PENDING
            result.outcome_reason = UNSCOPED_MATCH
            note = (f"unscoped candidate via {source} — not credited: no target host "
                    f"to scope against (alert={v.alert_external_id or v.alert_name or 'n/a'}, "
                    f"matched on {', '.join(v.matched_on)})")
            if note not in (result.notes or ""):
                result.notes = ((result.notes + " | ") if result.notes else "") + note
            unscoped_matches += 1
            continue
        result.observed = True
        result.observed_at = v.observed_at
        via = _CREDITED_BY.get(getattr(v, "matched_via", None))
        note = (f"auto-validated via {source} "
                f"(matched on {', '.join(v.matched_on)}; "
                + (f"credited by {via}; " if via else "")
                + f"alert={v.alert_external_id or v.alert_name or 'n/a'})")
        result.notes = ((result.notes + " | ") if result.notes else "") + note
        result.alert_action = v.alert_action
        result.alert_outcome = v.alert_outcome
        if result.expected_outcome == "prevent":
            if run is not None:  # no run row ⇒ no profile mode ⇒ leave unjudged
                pv = evaluate_prevent(
                    agent_profile_mode=run.agent_profile_mode,
                    alert_outcome=v.alert_outcome,
                    termination=terminations.get(result.step_id),
                    window_closed=False,
                    block_mode_status=run.block_mode_status,
                    module_mode=_row_module_mode(run, result),
                    exit_code=exit_codes.get(result.step_id))
                if pv.outcome == OUTCOME_PREVENTED and unscoped:
                    # Any endpoint's alert could have been credited.
                    pv = PreventVerdict(OUTCOME_PENDING, "pending", PASS_WITHHELD_UNSCOPED)
                _write_prevent(result, pv)
        else:
            # Whatever the alert's own action: a `detect` expectation is met,
            # and any earlier soak reason is stale.
            result.outcome = OUTCOME_DETECTED
            result.outcome_reason = None
        matched += 1
        applied.append((v, result))

    if run is not None:
        await _judge_silent_results(db, run, results, terminations,
                                    window_seconds=window_seconds,
                                    evidence_complete=_evidence_complete(pull_context),
                                    reported_at=reported_at, exit_codes=exit_codes)

    attributed: dict[str, Any] = {}
    if run is not None and attribution is not None:
        attributed = _record_attribution(
            run, attribution, alerts, source=source, refused=refused, withdrawn=withdrawn,
            host_rows=host_rows, results=results,
            credited={key[2] for key in seen_obs if key[0] is not None and key[1] == "ext"})

    await db.commit()

    for v, result in applied:
        try:
            await event_bus.publish(run_id, {
                "type": "result.observed", "run_id": run_id,
                "data": {"result_id": result.id, "observed": True, "plane": result.plane,
                         "mttd_seconds": result.mttd_seconds, "source": source,
                         "matched_on": v.matched_on,
                         "matched_via": getattr(v, "matched_via", None)},
            })
        except Exception:  # pragma: no cover - defensive
            logger.exception("event_bus publish failed result_id=%d", result.id)

    # THE primary scoring hook. This is where observed_at — and therefore
    # mttd_seconds, the only KPI the engine measures natively — becomes real,
    # and it is the single funnel for all three ingest paths (manual
    # /observations, credential-backed /reconcile, and the auto sweep). One
    # hook here scores every one of them, with no new scheduling and no
    # outbound call: Tier 1 reads only rows CortexSim already owns.
    summary = efficacy_summary(results, matched, source)
    summary.update(attributed)
    if unscoped_matches:
        summary["unscoped_matches"] = unscoped_matches
    if run is not None:
        summary["tc_verdict"] = await score_run_safely(
            db, run, source=f"reconcile:{source}", results=results,
            pull_context=pull_context)
        detail = run.tc_verdict_detail if isinstance(run.tc_verdict_detail, dict) else {}
        if detail.get("measurement"):
            summary["measurement"] = detail["measurement"]
    return summary, matched


def _observation_key(result_id: Any, external_id: Optional[str], observed_at: Any,
                     name: Optional[str]) -> tuple:
    if external_id is not None:
        return (result_id, "ext", external_id)
    return (result_id, "at", observed_at, name)


async def _existing_observation_keys(db: AsyncSession, run_id: str) -> set:
    rows = (await db.execute(
        select(Observation).where(Observation.run_id == run_id))).scalars().all()
    return {_observation_key(o.result_id, o.external_id, o.observed_at, o.name) for o in rows}


def _evidence_complete(pull_context: Optional[dict[str, Any]]) -> bool:
    """Is silence in this pull evidence of absence?

    Only a credential-backed pull that was host-scoped, not truncated and
    dropped nothing. A manual import is the alerts a DC chose to submit, so
    silence there says nothing about the rows they did not submit for.
    """
    if not pull_context or pull_context.get("basis") == "manual":
        return False
    return not (pull_context.get("unscoped") or pull_context.get("truncated")
                or pull_context.get("dropped"))


def _matched_alert(v: Any, alerts: list, by_ext: dict[str, Any]) -> Any:
    """The alert a verdict matched, from the list it was matched against."""
    if v.alert_external_id and v.alert_external_id in by_ext:
        return by_ext[v.alert_external_id]
    for a in alerts:
        if a.observed_at == v.observed_at and a.name == v.alert_name:
            return a
    return None


def _write_prevent(result: Any, pv: Any) -> None:
    """Write a prevent verdict. ``kpi_verdict`` is never erased by a None.

    A ``fail`` is sticky unless it came from Tier 1's own silent-row path
    (current outcome ``missed``): two real witnesses arriving later are strictly
    better evidence than silence. Any other fail (DETECTED_NOT_PREVENTED, a
    Tier-2 fail) stays.
    """
    replaceable = result.kpi_verdict != "fail" or result.outcome == OUTCOME_MISSED
    result.outcome = pv.outcome
    result.outcome_reason = pv.reason
    if pv.kpi_verdict is not None and replaceable:
        result.kpi_verdict = pv.kpi_verdict


async def _judge_silent_results(
    db: AsyncSession, run: Run, results: list[Result], terminations: dict[str, Any],
    *, window_seconds: int, evidence_complete: bool,
    reported_at: Optional[dict[str, Any]] = None,
    exit_codes: Optional[dict[str, Optional[int]]] = None,
) -> None:
    """Judge every still-unobserved Result.

    * Analytics/ABIOC with a soak reason (activation period, or the dedup
      window of a paired second run) → ``pending`` with that reason, from the
      first sweep and whatever the window — it leaves the denominator at once.
    * Otherwise only once the window has closed (``result_window_end``: the
      later of ``executed_at`` and the step's host record, plus the window): a
      ``prevent`` row goes through ``evaluate_prevent`` with no alert; a
      ``detect`` row is ``missed`` only with a host record of ``exited`` /
      ``timeout`` / ``signaled`` / ``anchor_terminated`` (no record or
      ``beacon_lost`` -> ``pending`` / ``HOST_EVIDENCE_ABSENT``, ``aborted`` ->
      ``pending`` / ``RUN_ABORTED``). An affirmative ``missed`` stands only on
      complete evidence — else ``pending`` / ``EVIDENCE_INCOMPLETE``.
    * #323: an ``exited`` step whose ``exit_codes`` entry is non-zero failed on
      the host: its silent ``detect`` rows (and ``prevent`` rows scored as a
      detect) are ``not_executed`` / ``STEP_FAILED`` (``TOOL_ABSENT`` for exit
      127), never ``missed``, with the exit status in the row's notes. A
      ``timeout`` step reads ``not_executed`` / ``STEP_TIMED_OUT`` the same way.
    * #378: a silent Correlation row that would read ``missed`` reads
      ``not_executed`` / ``INPUTS_NOT_SENT`` when every row it joins sent
      nothing (:func:`_inputs_sent_nothing`).

    Rows already ``not_reached`` / ``not_executed`` are never touched, nor is
    any row already judged beyond ``pending``.
    """
    now = datetime.utcnow()  # naive UTC, exactly as executed_at is stored
    by_type = window_by_type()
    first_run_seen: Optional[set] = None
    order: Optional[dict[str, int]] = None
    for r in results:
        if r.observed or r.executed_at is None:
            continue
        if r.outcome not in (None, OUTCOME_PENDING):
            continue
        if r.outcome_reason == UNSCOPED_MATCH:
            # An alert DID match; it just could not be attributed to this
            # run's host. That is better evidence than silence, and a later
            # empty or soak pass must not overwrite it with "no host record".
            continue
        if r.signal_type in by_type:
            if first_run_seen is None:
                first_run_seen = await _first_run_observed_keys(db, run)
            reason = soak_pending_reason(
                signal_type=r.signal_type, soakless_attested=run.soakless_attested,
                first_run_observed=bool(_result_keys(r) & first_run_seen))
            if reason is not None:
                r.outcome = OUTCOME_PENDING
                r.outcome_reason = reason
                continue
            if r.outcome_reason in SOAK_REASONS:
                # The soak no longer applies (e.g. soakless since attested).
                r.outcome = None
                r.outcome_reason = None
        # Round 4 C-1 rule 3 / round 5: the window closes ``window`` after the
        # step REPORTED (its host record), not after the launch the row was
        # seeded with -- the same end the matcher accepts alerts until. The
        # seeded ``executed_at`` stays the lower bound and the MTTD start.
        end = result_window_end(r, window_seconds=window_seconds, by_type=by_type,
                                reported_at=reported_at)
        if now < end:
            continue
        exit_code = (exit_codes or {}).get(r.step_id)
        if r.expected_outcome == "prevent":
            pv = evaluate_prevent(
                agent_profile_mode=run.agent_profile_mode, alert_outcome=None,
                termination=terminations.get(r.step_id), window_closed=True,
                block_mode_status=run.block_mode_status,
                module_mode=_row_module_mode(run, r), exit_code=exit_code)
            if pv.outcome == OUTCOME_MISSED and not evidence_complete:
                # Only a would-be fail softens to pending; a report-mode None
                # stays None (and so is not written).
                pv = PreventVerdict(
                    OUTCOME_PENDING,
                    "pending" if pv.kpi_verdict == "fail" else pv.kpi_verdict,
                    EVIDENCE_INCOMPLETE)
            _write_prevent(r, pv)
            if pv.outcome == OUTCOME_NOT_EXECUTED:
                _note_not_executed(r, pv.reason, exit_code)
        else:
            # A `detect` expectation: silent after its window closed is a miss
            # -- WRITTEN, so no surface infers it from `observed=False` (R4/R7)
            # -- but only when the host says the step ran (round 4 C-1), and
            # only on complete evidence; otherwise the same softening as the
            # prevent branch. kpi_verdict is
            # the Tier-2 verifier's and is not touched. A later matched alert
            # replaces `missed` with `detected` (apply_verdicts).
            # Round 4 C-1: a miss needs the host's word that the step ran --
            # an in-flight, queued, aborted or push run has no record.
            judged = silent_detect_verdict(terminations.get(r.step_id), window_closed=True,
                                           exit_code=exit_code)
            if judged is None:
                continue
            outcome, reason = judged
            if outcome == OUTCOME_MISSED and r.signal_type in AGGREGATE_SIGNAL_TYPES:
                if order is None:
                    order = await _step_order(db, run, results)
                if _inputs_sent_nothing(r, results, order, terminations, exit_codes or {}):
                    outcome, reason = OUTCOME_NOT_EXECUTED, INPUTS_NOT_SENT
            if outcome == OUTCOME_MISSED and not evidence_complete:
                outcome, reason = OUTCOME_PENDING, EVIDENCE_INCOMPLETE
            r.outcome = outcome
            r.outcome_reason = reason
            if outcome == OUTCOME_NOT_EXECUTED:
                _note_not_executed(r, reason, exit_code)


async def _step_order(db: AsyncSession, run: Run, results: list[Result]) -> dict[str, int]:
    """Each step's position in the run: the launched scenario's step order,
    then any step it does not list, in the order its rows were seeded."""
    scenario = (await db.execute(
        select(Scenario).where(Scenario.scenario_id == run.scenario_id))).scalar_one_or_none()
    ids = [s.get("id") for s in (getattr(scenario, "steps", None) or []) if isinstance(s, dict)]
    ids += [r.step_id for r in sorted(results, key=lambda x: x.id or 0)]
    order: dict[str, int] = {}
    for step_id in ids:
        order.setdefault(step_id, len(order))
    return order


def _inputs_sent_nothing(r: Any, results: list, order: dict[str, int],
                         terminations: dict[str, Any],
                         exit_codes: dict[str, Optional[int]]) -> bool:
    """True when every row a Correlation row ``r`` joins sent nothing (#378).

    The corpus does not say which detections a correlation fuses: the card's
    rule logic is prose, and ``causality.parent_step`` is a process or entity
    edge that leaves out some inputs. So the inputs are every non-Correlation
    row on an earlier step of the run, and on ``r``'s own step. Each is judged
    by :func:`engine.outcome.sent_nothing`; a row an alert matched without a
    host to scope it (``UNSCOPED_MATCH``) is not silent. No input row: False.
    """
    mine = order[r.step_id]
    inputs = [x for x in results if x.signal_type not in AGGREGATE_SIGNAL_TYPES
              and order.get(x.step_id, mine + 1) <= mine]
    return bool(inputs) and all(
        x.outcome_reason != UNSCOPED_MATCH and sent_nothing(
            x.outcome, x.observed, terminations.get(x.step_id), exit_codes.get(x.step_id))
        for x in inputs)


#: The words a silent row's notes carry for each ``not_executed`` reason the
#: silent-row judgement writes. A failed step's carries its exit status.
_NOT_EXECUTED_NOTES = {
    STEP_TIMED_OUT: "the step timed out on the host, so a miss can't be claimed",
    INPUTS_NOT_SENT: "the steps it joins sent nothing, so a miss can't be claimed",
}


def _note_not_executed(r: Any, reason: Optional[str], exit_code: Optional[int]) -> None:
    """Say in words why a silent row is not a miss (#323, #378).

    The row's reason is a code (``STEP_FAILED`` / ``TOOL_ABSENT`` /
    ``STEP_TIMED_OUT`` / ``INPUTS_NOT_SENT``); the note carries it, and a
    failed step's exit status, into the report and the console.
    """
    note = _NOT_EXECUTED_NOTES.get(reason) or (
        f"the step failed on the host (exit {exit_code}), so a miss can't be claimed")
    if note not in (r.notes or ""):
        r.notes = ((r.notes + " | ") if r.notes else "") + note


def _result_keys(r: Any) -> set:
    """Both spellings of a Result's identity within its step (None skipped)."""
    return {(r.step_id, k) for k in (r.detection_id, r.expected_detection) if k is not None}


async def _first_run_observed_keys(db: AsyncSession, run: Run) -> set:
    """Union of ``(step_id, detection_id)`` and ``(step_id, expected_detection)``
    over the Results the paired first run observed."""
    if not run.paired_with_run_id:
        return set()
    rows = (await db.execute(select(Result).where(
        Result.run_id == run.paired_with_run_id, Result.observed.is_(True)))).scalars().all()
    keys: set = set()
    for r in rows:
        keys |= _result_keys(r)
    return keys


def efficacy_summary(results: list[Result], newly_matched: int, source: str) -> dict[str, Any]:
    """Coverage over the rows that could have produced evidence.

    Rows ``not_reached`` / ``not_executed`` and soak-pending Analytics rows
    leave numerator and denominator; ``excluded`` counts them by reason.
    """
    total = len(results)
    excluded = empty_exclusions()
    counted = []
    for r in results:
        why = denominator_exclusion(r)
        if why is None:
            counted.append(r)
        else:
            excluded[why] += 1
    denom = len(counted)
    observed = sum(1 for r in counted if is_hit(r.outcome, r.observed))
    mttds = [r.mttd_seconds for r in counted if r.mttd_seconds is not None]
    return {
        "source": source,
        "total_expected": total,
        "denominator": denom,
        "excluded": excluded,
        "observed": observed,
        "newly_matched": newly_matched,
        "coverage_pct": round(observed / denom * 100, 1) if denom else 0.0,
        "mttd": {
            "count": len(mttds),
            "avg_seconds": round(sum(mttds) / len(mttds), 1) if mttds else None,
            "min_seconds": round(min(mttds), 1) if mttds else None,
            "max_seconds": round(max(mttds), 1) if mttds else None,
        },
    }


# ---------------------------------------------------------------------------
# Tier 1 — offline scoring (zero outbound calls)
# ---------------------------------------------------------------------------
#
# Deliberately NOT flag-gated. It issues no HTTP, touches no tenant, and reads
# only Run / Scenario / Result rows CortexSim already owns — gating it would
# gate honesty, not risk. Only 13 scenarios in the corpus carry any
# `verification_xql`; for every other scenario Tier 2 can never contribute
# anything and THIS is the whole measurement, so making them depend on an
# outbound code path would be an engineering mistake.


# Verdicts that are final. Once a run reaches one of these the sweep leaves it
# alone; only an explicit ``?force=true`` re-verifies.
_TERMINAL_VERDICTS = frozenset({"pass", "fail", "not_applicable"})


async def _publish_verdict(run_id: str, verdict: Optional[str], detail: dict[str, Any],
                           source: str) -> None:
    """Emit a ``run.verdict`` frame. Never lets a bus error reach the caller —
    a publish failure must not undo the scoring that triggered it."""
    try:
        await event_bus.publish(run_id, {
            "type": "run.verdict", "run_id": run_id,
            "data": {"tc_verdict": verdict, "detail": detail.get("detail"),
                     "primary": detail.get("primary"), "source": source},
        })
    except Exception:  # pragma: no cover - defensive
        logger.exception("event_bus publish failed run_id=%s (run.verdict)", run_id)


async def score_run_for_run(
    db: AsyncSession, run: Run, *, source: str,
    results: Optional[list[Result]] = None,
    extra_detail: Optional[dict[str, Any]] = None,
    commit: bool = True,
    pull_context: Optional[dict[str, Any]] = None,
) -> Any:
    """Score one run against its scenario's threshold and persist the verdict.

    Pure-local: no credential, no network. Returns the :class:`verifier.RunScore`.

    A run whose Scenario row is gone (a stale run_id, a DB reset, a test
    fixture) scores against no threshold rather than exploding — the caller of
    this is a mutation path that must never fail because scoring failed.
    """
    from engine import verifier  # noqa: PLC0415

    if results is None:
        results = list((await db.execute(
            select(Result).where(Result.run_id == run.run_id)
        )).scalars().all())

    scenario = (await db.execute(
        select(Scenario).where(Scenario.scenario_id == run.scenario_id)
    )).scalar_one_or_none()

    # A step the host says never ran cannot contribute a detection time.
    mttds = [r.mttd_seconds for r in results
             if r.mttd_seconds is not None and r.outcome not in EXCLUDED_FROM_DENOMINATOR]
    # Sprint 2: the two non-MTTD values the loop can derive. None when the
    # scenario's KPI is MTTD-shaped, when nothing was pulled (completion-time
    # score), or when the honesty guard withholds it — all of which score
    # exactly as before.
    measured_value, measurement = build_measurement(
        getattr(scenario, "primary_kpi", None), getattr(scenario, "threshold", None),
        results, pull_context)
    prior = (run.tc_verdict_detail.get("measurement")
             if isinstance(run.tc_verdict_detail, dict) else None)
    if pull_context is None and isinstance(prior, dict) and prior.get("scored") is not None:
        # A re-score with no new evidence (a Tier-2 verify pass, a completion
        # callback that arrived late) keeps the last measured value: it must
        # not flip a measured `pass` back to `pending` because THIS caller
        # happened not to be the one holding the pull.
        measured_value = prior["scored"]
        measurement = prior
    score = verifier.score_run(
        results,
        threshold=getattr(scenario, "threshold", None),
        primary_kpi=getattr(scenario, "primary_kpi", None),
        mttd_seconds=(sum(mttds) / len(mttds)) if mttds else None,
        measured_value=measured_value,
        tc_scoreable=verifier.tc_scoreable_for(getattr(scenario, "tc_ref", None)),
    )

    detail = score.to_dict()
    detail["source"] = source
    if measurement:
        detail["measurement"] = measurement
    elif isinstance(prior, dict):
        # A re-score must not erase the last real measurement record either.
        detail["measurement"] = prior
    detail["scored_at"] = datetime.utcnow().isoformat()
    # Carry the verification bookkeeping across a re-score. Tier 1 runs far
    # more often than Tier 2 (every reconcile, every completion) and rebuilds
    # `tc_verdict_detail` wholesale; dropping the block here would reset
    # `attempts` to 0 on each reconcile and let a run evade the sweep's
    # attempt cap forever.
    carried = _bookkeeping(run)
    if carried:
        detail["verification"] = carried
    # Same reason as `verification`: Tier 1 rebuilds tc_verdict_detail wholesale
    # and runs far more often, so dropping the reconcile block here would reset
    # `attempts` to 0 on every completion and let a run evade the sweep's cap
    # forever — and would erase `stopped_reason`, which is the whole point of
    # making a capped-out run visible instead of silent.
    carried_reconcile = _reconcile_bookkeeping(run)
    if carried_reconcile:
        detail["reconciliation"] = carried_reconcile
    if extra_detail:
        detail.update(extra_detail)

    run.tc_verdict = score.verdict
    run.tc_verdict_detail = detail
    if commit:
        await db.commit()

    await _publish_verdict(run.run_id, score.verdict, detail, source)
    logger.info("run=%s scored verdict=%s source=%s (%s)",
                run.run_id, score.verdict, source, score.detail)
    return score


async def score_run_safely(
    db: AsyncSession, run: Run, *, source: str,
    results: Optional[list[Result]] = None,
    pull_context: Optional[dict[str, Any]] = None,
) -> Optional[str]:
    """:func:`score_run_for_run` that can never break its caller.

    Used from ``/complete`` and from :func:`apply_verdicts` — both mutation
    paths whose real work is already committed by the time scoring runs. A
    scoring bug must degrade to "no verdict", never to a failed run or a 500
    on an agent callback.
    """
    try:
        score = await score_run_for_run(db, run, source=source, results=results,
                                        pull_context=pull_context)
        return score.verdict
    except Exception:  # noqa: BLE001 — scoring is advisory to its caller
        logger.exception("tc_verdict scoring failed run_id=%s source=%s",
                         getattr(run, "run_id", "?"), source)
        try:
            await db.rollback()
        except Exception:  # pragma: no cover - defensive
            logger.exception("rollback after failed scoring also failed")
        return None


# ---------------------------------------------------------------------------
# Tier 2 — verification against a tenant (outbound XQL, opt-in)
# ---------------------------------------------------------------------------
#
# Only 35 seeded results across 13 scenarios carry a ``verification_xql``, and
# each one costs a start_xql_query + up to 20 polls. That is a different animal
# from a reconcile (one POST per run) against a metered resource the customer's
# own analysts share, so it gets its own flag, its own credential kind and its
# own budget. Note the credential kinds are NOT interchangeable: reconcile
# resolves kind ``xsiam`` ({fqdn, api_key_id}); verification needs kind
# ``xsiam_tenant`` ({base_url, region, api_key_id}). An operator who configured
# reconcile has not thereby authorised XQL.


class VerifyError(Exception):
    """Raised when a verification cannot proceed. Carries a machine ``code``
    the API layer maps to a status."""

    def __init__(self, code: str, message: str, *, detail: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail


class _BudgetExhausted(RuntimeError):
    """Internal: the per-sweep query budget is spent. Raised INTO
    ``verifier.verify_results``, which catches any runner exception and marks
    that one result ``pending`` — never ``fail``. So a spent budget degrades
    honestly instead of manufacturing false red."""


@dataclass
class VerifyOutcome:
    run_id: str
    tc_verdict: Optional[str]
    detail: dict[str, Any] = field(default_factory=dict)
    tenant: Optional[str] = None
    queries_issued: int = 0
    reverified: bool = True
    reason: Optional[str] = None
    #: What the DC should DO about ``reason``. A code with no remediation sends
    #: them to guess; the audit's F-09 was exactly that failure.
    remediation: Optional[str] = None
    #: Set when the reason is a deliberate pause (backoff), so a caller can say
    #: "try again in N seconds" instead of implying the run is finished.
    retry_after_seconds: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "tc_verdict": self.tc_verdict,
            "detail": self.detail,
            "tenant": self.tenant,
            "queries_issued": self.queries_issued,
            "reverified": self.reverified,
            "reason": self.reason,
            "remediation": self.remediation,
            "retry_after_seconds": self.retry_after_seconds,
        }


@dataclass
class TenantRunner:
    """Resolution of "can we query the tenant, and if not, WHY not?".

    ``reason`` used to be a single string, ``"no_tenant_integration"``, for all
    four outcomes below. Three of them are lies: the tenant IS registered, and
    telling a DC to configure a tenant they already configured sends them to fix
    the wrong thing. The verdict (``pending``) was always right; the explanation
    was not.
    """

    runner: Optional[Any] = None
    tenant: Optional[str] = None
    reason: Optional[str] = None
    remediation: Optional[str] = None
    #: The tenant client, so a caller can build a per-run runner (own window).
    client: Optional[Any] = None

    @property
    def ok(self) -> bool:
        return self.runner is not None

    def __iter__(self):
        """Unpack as ``(runner, tenant)``.

        This function is a monkeypatch seam several test modules already use,
        and its historical return type was a 2-tuple. Staying unpackable means
        adding the diagnosis does not break a caller that only wanted the pair.
        """
        yield self.runner
        yield self.tenant


def _as_tenant_runner(value: Any) -> TenantRunner:
    """Accept a :class:`TenantRunner` or the legacy ``(runner, tenant)`` tuple.

    A stubbed ``resolve_tenant_runner`` (tests, and any caller written against
    the old signature) returns the tuple; normalising here means the reason /
    remediation fields degrade to None rather than raising AttributeError.
    """
    if isinstance(value, TenantRunner):
        return value
    runner, tenant = value
    return TenantRunner(runner=runner, tenant=tenant,
                        reason=None if runner is not None else "no_tenant_integration",
                        remediation=(None if runner is not None
                                     else TENANT_REMEDIATION["no_tenant_integration"]))


#: reason -> what the DC should actually do. Deliberately the same shape as
#: ``engine.assertions.REMEDIATION`` rather than a second vocabulary.
TENANT_REMEDIATION: dict[str, str] = {
    "no_tenant_integration": (
        "No Cortex tenant is registered. Add one under Settings → Tenants "
        "(kind 'xsiam_tenant'). Until then every verification resolves `pending`."
    ),
    "tenant_config_invalid": (
        "The registered tenant's config is invalid — base_url must be "
        "https://api-<sub>.(xdr|xsiam).<region>.paloaltonetworks.com and "
        "api_key_id must be set. Re-register the tenant."
    ),
    "credential_undecryptable": (
        "The stored API key cannot be decrypted: CORTEXSIM_SECRET was rotated or "
        "the ciphertext is corrupt. Re-enter the tenant API key."
    ),
    "tenant_client_unavailable": (
        "The tenant is registered but a client could not be built for it. See "
        "the SimCore log for the underlying error."
    ),
    "xql_not_authorised": (
        "This tenant is registered for alert read-back only. XQL verification is "
        "a separate, explicit authorisation because it spends the customer's "
        "query quota — add 'xql' to the tenant's capabilities to enable it."
    ),
}


async def resolve_tenant_runner(
    db: AsyncSession, *, integration: Optional[str] = None,
    timeframe_seconds: int = 3600,
) -> TenantRunner:
    """Build an XQL row-count runner from a registered tenant credential.

    It issues each query verbatim. It is not read-only by construction: what
    keeps it from writing is the one guard inside
    ``XsiamClient.start_xql_query``, which refuses a ``target`` stage with
    ``XQL_WRITE_STAGE_REFUSED`` on every path (SEC-05; wording corrected for
    SEC-18).

    Never raises for a missing/unusable tenant — the caller resolves ``pending``
    and "no tenant wired" is an honest verdict, not a server error. Only an
    explicitly *named* integration that does not exist raises, because that is
    an operator typo rather than a state of the world.
    """
    from engine.verifier import xsiam_query_runner  # noqa: PLC0415
    from integrations.xsiam.exceptions import XsiamConfigError  # noqa: PLC0415
    from integrations.xsiam.guards import xql_capability_granted  # noqa: PLC0415
    from integrations.xsiam.loader import XSIAM_KIND, load_xsiam_client  # noqa: PLC0415
    from security.crypto import CryptoError  # noqa: PLC0415

    store = CredentialStore(db)
    integrations = await store.list_integrations(kind=XSIAM_KIND)
    if not integrations:
        return TenantRunner(reason="no_tenant_integration",
                            remediation=TENANT_REMEDIATION["no_tenant_integration"])
    integ = (next((i for i in integrations if i.name == integration), None)
             if integration else integrations[0])
    if integ is None:
        raise VerifyError("INTEGRATION_NOT_FOUND",
                          f"no {XSIAM_KIND} integration named '{integration}'")

    # Capabilities gate. Registering a tenant grants alert read-back; XQL is a
    # SEPARATE authorisation because it spends a metered resource the customer's
    # own analysts share. An absent list means the legacy default — read only —
    # so migrating an existing record can never silently grant XQL.
    if not xql_capability_granted(integ.config or {}):
        return TenantRunner(tenant=integ.name, reason="xql_not_authorised",
                            remediation=TENANT_REMEDIATION["xql_not_authorised"])

    def _fail(reason: str, detail: str) -> TenantRunner:
        logger.warning("tenant '%s' unusable for XQL (%s): %s", integ.name, reason, detail)
        return TenantRunner(tenant=integ.name, reason=reason,
                            remediation=TENANT_REMEDIATION[reason])

    try:
        client = await load_xsiam_client(db, integ.name)
    except XsiamConfigError as exc:
        return _fail("tenant_config_invalid", str(exc))
    except CryptoError as exc:
        return _fail("credential_undecryptable", str(exc))
    except Exception as exc:  # noqa: BLE001 — resolves to pending, not a 500
        return _fail("tenant_client_unavailable", str(exc))
    return TenantRunner(
        runner=xsiam_query_runner(client, {"relativeTime": timeframe_seconds * 1000}),
        tenant=integ.name,
        client=client,
    )


async def _run_window(db: AsyncSession, run: Run, *, now: datetime) -> dict[str, int]:
    """The absolute window for ``run``: its span plus its scenario's correlation
    window (``CORTEXSIM_AUTO_VERIFY_TIMEFRAME_SECONDS`` when unset or missing),
    opened earlier by the most back-dated eal record body its steps declare."""
    from connectors.verify_window import back_dating_seconds, run_timeframe  # noqa: PLC0415

    scenario = (await db.execute(
        select(Scenario).where(Scenario.scenario_id == run.scenario_id)
    )).scalar_one_or_none()
    window = getattr(scenario, "correlation_window_seconds", None)
    if window is None:
        window = settings.CORTEXSIM_AUTO_VERIFY_TIMEFRAME_SECONDS
    return run_timeframe(run.started_at, run.completed_at, int(window), now=now,
                         lead_extra_seconds=back_dating_seconds(
                             getattr(scenario, "steps", None)))


def _new_budget(max_queries: int) -> dict[str, Any]:
    # `tripped`: the tenant reported its quota. `refused_locally`: CortexSim's own
    # request budget / breaker / daily ceiling refused; the tenant said nothing.
    # `refusal`: what to tell the DC about that refusal (remediation, retry).
    return {"remaining": max(0, int(max_queries)), "issued": 0, "tripped": False,
            "refused_locally": False, "refusal": None}


def _budgeted(runner: Any, budget: dict[str, Any]) -> Any:
    """Wrap a query runner in a hard query cap + a quota circuit breaker.

    Two budgets, deliberately: the per-sweep ``budget`` dict caps ONE invocation,
    and :data:`integrations.xsiam.ledger.ledger` is the process-wide rolling-day
    ceiling that survives across calls. The per-sweep cap alone was not enough —
    ``POST /verify`` built a fresh one on every request, so it capped nothing.

    The cap lives here rather than inside ``verifier.verify_results`` so the
    verifier stays a pure function of (results, runner) — and so a tripped
    breaker stops further HTTP for the WHOLE sweep, not just the current run.

    Every raise out of this wrapper is caught by ``verify_results`` and recorded
    as ``pending``. A budget CortexSim spent is not evidence about the customer.
    """
    from integrations.xsiam.exceptions import XsiamQuotaError  # noqa: PLC0415
    from integrations.xsiam.ledger import (  # noqa: PLC0415
        DailyBudgetExhausted, QuotaBreakerOpen,
    )

    async def _run(query: str) -> int:
        if budget["tripped"] or budget["refused_locally"] or budget["remaining"] <= 0:
            raise _BudgetExhausted("verification query budget exhausted")
        budget["remaining"] -= 1
        budget["issued"] += 1
        try:
            return await runner(query)
        except (XsiamQuotaError, QuotaBreakerOpen, DailyBudgetExhausted) as exc:
            # The customer's analysts share this quota. Stop issuing queries for
            # the rest of THIS sweep. The cross-cycle half — the per-tenant
            # ledger and its breaker — is charged inside the runner itself
            # (`verifier._tenant_budget`) so that assertion runs, which build a
            # runner directly and never reach this wrapper, are bounded too.
            if not (isinstance(exc, (QuotaBreakerOpen, DailyBudgetExhausted))
                    or getattr(exc, "local", False)):
                budget["tripped"] = True
                raise
            # Our own budget refused: stop the sweep, but record no tenant quota
            # event that never happened. The verdict stays pending.
            budget["refused_locally"] = True
            budget["refusal"] = _local_refusal_note(exc)
            if not getattr(exc, "query_started", None):
                # Refused before the start left: no query was issued. (A refused
                # results poll keeps its count: the start reached the tenant.)
                budget["remaining"] += 1
                budget["issued"] -= 1
            raise

    return _run


def _local_refusal_note(exc: BaseException) -> dict[str, Any]:
    """What a caller tells the DC about a local refusal: remediation + retry."""
    from integrations.xsiam.codes import (  # noqa: PLC0415
        LOCAL_DAILY_BUDGET_REMEDIATION, LOCAL_POLL_REFUSAL_REMEDIATION,
        LOCAL_REFUSAL_REMEDIATION,
    )
    from integrations.xsiam.ledger import DailyBudgetExhausted  # noqa: PLC0415

    if isinstance(exc, DailyBudgetExhausted):
        # A rolling day names no single interval: no retry_after_seconds.
        return {"remediation": LOCAL_DAILY_BUDGET_REMEDIATION, "retry_after_seconds": None}
    retry = getattr(exc, "retry_after_seconds", None)
    return {
        "remediation": (LOCAL_POLL_REFUSAL_REMEDIATION
                        if getattr(exc, "query_started", None)
                        else LOCAL_REFUSAL_REMEDIATION),
        "retry_after_seconds": max(1, int(retry)) if retry is not None else None,
    }


def _bookkeeping(run: Run) -> dict[str, Any]:
    """Read this run's verification bookkeeping out of ``tc_verdict_detail``.

    It lives in the JSON blob rather than in dedicated ``runs`` columns because
    adding columns is a migration this change does not own. The consequence is
    that attempt-cap and backoff are Python-side filters over a SQL-filtered
    candidate set (``tc_verdict`` NULL-or-pending), not a single SQL predicate.
    """
    detail = run.tc_verdict_detail
    book = detail.get("verification") if isinstance(detail, dict) else None
    return dict(book) if isinstance(book, dict) else {}


# Only a run that has stopped executing is worth spending tenant quota on.
#   complete / failed — execution finished; whatever telemetry exists, exists.
#   staged           — push-mode terminal. The DC ran the bundle offline, so
#                      querying the tenant is the ONLY way to learn the outcome.
# pending / running are deliberately excluded: the steps are still emitting, so
# an empty answer means "too early", not "the detection failed" — and recording
# that as a verdict is the false red this whole harness is careful to avoid.
# aborted is excluded because the operator killed the run on purpose.
_VERIFIABLE_STATUSES = frozenset({"complete", "failed", "staged"})


def _verify_eligible(run: Run, *, max_attempts: int, backoff_seconds: int,
                     now: datetime, ignore_terminal: bool = False) -> Optional[str]:
    """``None`` when the run should be verified, else why it was skipped.

    ``ignore_terminal`` is what ``?force=true`` buys: re-verifying a settled
    verdict. It deliberately does NOT skip the attempt cap or the backoff below
    — those protect the customer's query quota, not CortexSim's idempotence, and
    an operator holding down a button is exactly the case they exist for.
    """
    if run.status not in _VERIFIABLE_STATUSES:
        return "run_not_finished"
    if run.tc_verdict in _TERMINAL_VERDICTS and not ignore_terminal:
        return "terminal_verdict"
    book = _bookkeeping(run)
    attempts = int(book.get("attempts") or 0)
    if attempts >= max_attempts:
        # A detection that has not landed in the tenant after N sweeps is not
        # going to; re-querying forever is the defect this cap exists to stop.
        return "attempt_cap"
    last = book.get("last_attempt_at")
    if attempts and last:
        try:
            when = datetime.fromisoformat(last)
        except (TypeError, ValueError):
            return None
        delay = min(backoff_seconds * (2 ** (attempts - 1)), 4 * 3600)
        if now < when + timedelta(seconds=delay):
            return "backoff"
    return None


def _retry_after(run: Run, *, backoff_seconds: int,
                 now: Optional[datetime] = None) -> Optional[int]:
    """Seconds until this run's backoff expires, for a caller to report."""
    book = _bookkeeping(run)
    attempts = int(book.get("attempts") or 0)
    last = book.get("last_attempt_at")
    if not attempts or not last:
        return None
    try:
        when = datetime.fromisoformat(last)
    except (TypeError, ValueError):
        return None
    delay = min(backoff_seconds * (2 ** (attempts - 1)), 4 * 3600)
    remaining = (when + timedelta(seconds=delay)) - (now or datetime.utcnow())
    return max(0, int(remaining.total_seconds()))


async def verify_run_now(
    db: AsyncSession, run: Run, *,
    integration: Optional[str] = None,
    timeframe_seconds: Optional[int] = None,
    max_queries: Optional[int] = None,
    force: bool = False,
    runner: Optional[Any] = None,
    tenant: Optional[str] = None,
    budget: Optional[dict[str, Any]] = None,
    source: str = "verify",
    window: Optional[dict[str, int]] = None,
    window_reason: Optional[str] = None,
) -> VerifyOutcome:
    """Verify one run's ``verification_xql`` results, then score it.

    ``runner`` is injectable so tests never reach the network — the same
    pattern ``reconcile_run(fetcher=...)`` uses.

    Idempotent by default: a run already carrying a terminal verdict returns it
    with ``reverified=False`` and issues zero queries. Every path — no
    credential, no verifiable results, a spent budget — still falls through to
    Tier-1 scoring, so this never returns without a verdict and never returns
    ``pass`` on the strength of a query it did not run.
    """
    results = list((await db.execute(
        select(Result).where(Result.run_id == run.run_id)
    )).scalars().all())

    if run.tc_verdict in _TERMINAL_VERDICTS and not force:
        return VerifyOutcome(run.run_id, run.tc_verdict,
                             detail=run.tc_verdict_detail or {},
                             tenant=None, queries_issued=0, reverified=False,
                             reason="already_verified")

    verifiable = [r for r in results if getattr(r, "verification_xql", None)]
    if not verifiable:
        score = await score_run_for_run(db, run, source=source, results=results)
        return VerifyOutcome(run.run_id, score.verdict, detail=run.tc_verdict_detail or {},
                             reason="no_verification_xql")

    # Attempt cap + backoff on the MANUAL path too. `_verify_eligible` owns both
    # and was called only from the sweep, so `POST /verify` re-queried a stuck
    # run on every request with a brand-new budget and no delay — a retry storm
    # one shell loop away. `force=true` bypasses the TERMINAL check above (that
    # is its documented job); it does not buy an exemption from the cap, because
    # the cap protects the customer's quota, not CortexSim's idempotence.
    if budget is None:
        skip = _verify_eligible(
            run,
            max_attempts=settings.CORTEXSIM_AUTO_VERIFY_MAX_ATTEMPTS,
            backoff_seconds=settings.CORTEXSIM_AUTO_VERIFY_BACKOFF_SECONDS,
            now=datetime.utcnow(), ignore_terminal=force,
        )
        if skip in ("attempt_cap", "backoff"):
            # 200 with the verdict unchanged, never an error: the run is still
            # `pending` and still owed. Reporting a 429 here would read as a
            # failure of the run rather than a deliberate pause.
            return VerifyOutcome(
                run.run_id, run.tc_verdict, detail=run.tc_verdict_detail or {},
                queries_issued=0, reverified=False, reason=skip,
                retry_after_seconds=_retry_after(
                    run, backoff_seconds=settings.CORTEXSIM_AUTO_VERIFY_BACKOFF_SECONDS)
                if skip == "backoff" else None,
                remediation=(
                    "This run has been verified the maximum number of times without "
                    "the detection appearing in the tenant; it stays `pending`, not "
                    "`fail`. Check ingestion for the datasets its queries name."
                    if skip == "attempt_cap" else
                    "Verification backs off exponentially to protect the tenant's "
                    "query quota. The verdict is unchanged and still owed."
                ),
            )

    window_used: Optional[dict[str, int]] = window
    if runner is None:
        resolved = _as_tenant_runner(await resolve_tenant_runner(
            db, integration=integration,
            timeframe_seconds=timeframe_seconds or settings.CORTEXSIM_AUTO_VERIFY_TIMEFRAME_SECONDS,
        ))
        runner, tenant = resolved.runner, resolved.tenant
        if runner is not None and timeframe_seconds is None and resolved.client is not None:
            if run.mode == "push":
                # No execution time to anchor on: keep the relative lookback.
                window_reason = PUSH_WINDOW_REASON
            else:
                from engine.verifier import xsiam_query_runner  # noqa: PLC0415
                window = await _run_window(db, run, now=datetime.utcnow())
                runner = xsiam_query_runner(resolved.client, window)
                window_used = window
        if runner is None:
            # No usable credential -> pending, never pass. The seeded results
            # keep the `pending` kpi_verdict the orchestrator gave them,
            # score_run's precedence yields `pending`, and there is no path to
            # `pass` without a measurement. The REASON is now specific: a
            # rotated master key is not "no tenant configured".
            score = await score_run_for_run(db, run, source=source, results=results)
            return VerifyOutcome(run.run_id, score.verdict,
                                 detail=run.tc_verdict_detail or {},
                                 tenant=resolved.tenant, reason=resolved.reason,
                                 remediation=resolved.remediation)

    from engine import verifier  # noqa: PLC0415

    if budget is None:
        budget = _new_budget(
            max_queries if max_queries is not None
            else settings.CORTEXSIM_AUTO_VERIFY_MAX_QUERIES_PER_SWEEP)
    budget.setdefault("tenant", tenant)

    before = budget["issued"]
    counts = await verifier.verify_results(
        results, _budgeted(runner, budget),
        agent_profile_mode=getattr(run, "agent_profile_mode", None) or "unknown",
        module_modes=getattr(run, "module_modes", None))
    issued = budget["issued"] - before
    # An attempt is a verify in which the tenant was asked and nothing was
    # refused locally. A verify with ANY local refusal (before the start left,
    # or a started query whose results fetch was refused) is not an attempt,
    # even if other queries in it were answered: the attempt cap claims
    # "verified N times without the detection appearing", and a refused query
    # was never tested. A sweep stops at its first local refusal, so a budget
    # already refused before this verify left `issued` at 0 here anyway.
    answered = bool(issued) and not budget.get("refused_locally")

    book = _bookkeeping(run)
    book.update({
        "attempts": int(book.get("attempts") or 0) + (1 if answered else 0),
        "last_attempt_at": (datetime.utcnow().isoformat() if answered
                            else book.get("last_attempt_at")),
        "tenant": tenant,
        "queries_issued": issued,
        "counts": counts,
        "quota_tripped": bool(budget.get("tripped")),
        "refused_locally": bool(budget.get("refused_locally")),
    })
    if window_used is not None:
        book["window"] = window_used
        book.pop("window_reason", None)
    elif window_reason is not None:
        book["window"] = None
        book["window_reason"] = window_reason
    score = await score_run_for_run(db, run, source=source, results=results,
                                    extra_detail={"verification": book})
    refusal = (budget.get("refusal") or {}) if budget.get("refused_locally") else {}
    return VerifyOutcome(run.run_id, score.verdict, detail=run.tc_verdict_detail or {},
                         tenant=tenant, queries_issued=issued,
                         reason=("quota_exhausted" if budget.get("tripped")
                                 else "refused_locally" if budget.get("refused_locally")
                                 else None),
                         remediation=refusal.get("remediation"),
                         retry_after_seconds=refusal.get("retry_after_seconds"))


async def auto_verify_once(
    db: AsyncSession, *, lookback_seconds: int,
    max_attempts: Optional[int] = None,
    backoff_seconds: Optional[int] = None,
    max_queries: Optional[int] = None,
    timeframe_seconds: Optional[int] = None,
    runner: Optional[Any] = None,
    tenant: Optional[str] = None,
) -> dict[str, Any]:
    """One verify phase: re-query recent runs whose verdict is still open.

    Runs as a PHASE of the reconcile sweep rather than on its own timer, because
    the verdict it computes consumes MTTD and MTTD is produced by reconcile. A
    second independent timer would race and verify runs seconds before they got
    the number they are scored on.
    """
    max_attempts = (max_attempts if max_attempts is not None
                    else settings.CORTEXSIM_AUTO_VERIFY_MAX_ATTEMPTS)
    backoff_seconds = (backoff_seconds if backoff_seconds is not None
                       else settings.CORTEXSIM_AUTO_VERIFY_BACKOFF_SECONDS)
    max_queries = (max_queries if max_queries is not None
                   else settings.CORTEXSIM_AUTO_VERIFY_MAX_QUERIES_PER_SWEEP)
    override = timeframe_seconds is not None
    timeframe_seconds = (timeframe_seconds if timeframe_seconds is not None
                         else settings.CORTEXSIM_AUTO_VERIFY_TIMEFRAME_SECONDS)
    client: Optional[Any] = None

    stats: dict[str, Any] = {"runs_considered": 0, "runs_verified": 0,
                             "queries_issued": 0, "quota_tripped": False,
                             "tenant": tenant}
    if runner is None:
        try:
            resolved = _as_tenant_runner(
                await resolve_tenant_runner(db, timeframe_seconds=timeframe_seconds))
        except VerifyError as e:  # pragma: no cover — the sweep names no integration
            logger.debug("auto-verify skipped: %s", e.code)
            return stats
        runner, tenant = resolved.runner, resolved.tenant
        client = resolved.client if not override else None
        stats["tenant"] = tenant
        stats["reason"] = resolved.reason
    if runner is None:
        # "No tenant wired" stays at DEBUG — an operator who never configured one
        # should not get a log line a sweep. But a tenant that IS wired and
        # unusable (rotated master key, invalid config) is a real misconfiguration
        # the DC needs to see, and it used to be indistinguishable from silence.
        reason = stats.get("reason")
        if reason and reason != "no_tenant_integration":
            logger.warning("auto-verify cannot query the tenant (%s): %s",
                           reason, TENANT_REMEDIATION.get(reason, ""))
        else:
            logger.debug("auto-verify: no xsiam_tenant integration configured")
        return stats

    cutoff = datetime.utcnow() - timedelta(seconds=lookback_seconds)
    now = datetime.utcnow()
    candidates = list((await db.execute(
        select(Run).where(Run.started_at >= cutoff)
                   .where(Run.status.in_(_VERIFIABLE_STATUSES))
                   .where(or_(Run.tc_verdict.is_(None), Run.tc_verdict == "pending"))
    )).scalars().all())

    budget = _new_budget(max_queries)
    budget["tenant"] = tenant
    for run in candidates:
        if budget["tripped"] or budget["refused_locally"] or budget["remaining"] <= 0:
            break
        skip = _verify_eligible(run, max_attempts=max_attempts,
                                backoff_seconds=backoff_seconds, now=now)
        if skip:
            logger.debug("auto-verify skip run=%s: %s", run.run_id, skip)
            continue
        stats["runs_considered"] += 1
        attempts_before = int(_bookkeeping(run).get("attempts") or 0)
        try:
            run_runner, run_window, run_reason = runner, None, None
            if client is not None and run.mode == "push":
                run_reason = PUSH_WINDOW_REASON
            elif client is not None:
                from engine.verifier import xsiam_query_runner  # noqa: PLC0415
                run_window = await _run_window(db, run, now=now)
                run_runner = xsiam_query_runner(client, run_window)
            await verify_run_now(db, run, runner=run_runner, tenant=tenant,
                                 budget=budget, source="sweep",
                                 window=run_window, window_reason=run_reason)
        except Exception:  # noqa: BLE001 — one bad run must not kill the sweep
            logger.exception("auto-verify failed run=%s", run.run_id)
            continue
        if int(_bookkeeping(run).get("attempts") or 0) > attempts_before:
            # Counted only when the tenant answered: a locally refused query is
            # not a verification, whatever it cost.
            stats["runs_verified"] += 1

    stats["queries_issued"] = budget["issued"]
    stats["quota_tripped"] = bool(budget["tripped"])
    stats["refused_locally"] = bool(budget["refused_locally"])
    return stats


# ---------------------------------------------------------------------------
# Auto-reconcile sweep (opt-in background loop)
# ---------------------------------------------------------------------------

def _reconcile_bookkeeping(run: Run) -> dict[str, Any]:
    """This run's reconcile bookkeeping out of ``tc_verdict_detail``.

    Sibling of :func:`_bookkeeping` (which owns the ``verification`` block), in
    the same JSON blob and for the same reason: adding ``runs`` columns is a
    migration this change does not own.
    """
    detail = run.tc_verdict_detail
    book = detail.get("reconciliation") if isinstance(detail, dict) else None
    return dict(book) if isinstance(book, dict) else {}


def _reconcile_eligible(run: Run, *, max_attempts: int, backoff_seconds: int,
                        now: datetime) -> Optional[str]:
    """``None`` when the run should be reconciled, else why it was skipped."""
    book = _reconcile_bookkeeping(run)
    attempts = int(book.get("attempts") or 0)
    if attempts >= max_attempts:
        return "attempt_cap"
    last = book.get("last_attempt_at")
    if attempts and last:
        try:
            when = datetime.fromisoformat(last)
        except (TypeError, ValueError):
            return None
        delay = min(backoff_seconds * (2 ** (attempts - 1)), 4 * 3600)
        if now < when + timedelta(seconds=delay):
            return "backoff"
    return None


async def _record_reconcile_attempt(db: AsyncSession, run: Run, *, matched: int,
                                    pulled: int, stopped_reason: Optional[str] = None,
                                    increment: bool = True) -> None:
    """Persist one reconcile attempt into ``tc_verdict_detail["reconciliation"]``.

    A capped-out run MUST be visible. Silently stopping is how a DC watches
    coverage plateau at 40 %, concludes the customer's detections are weak, and
    never learns that CortexSim simply stopped asking. The verdict is untouched
    — polling stopping is not evidence, so it never downgrades to `fail`.
    """
    detail = dict(run.tc_verdict_detail) if isinstance(run.tc_verdict_detail, dict) else {}
    book = _reconcile_bookkeeping(run)
    if increment:
        book["attempts"] = int(book.get("attempts") or 0) + 1
        book["last_attempt_at"] = datetime.utcnow().isoformat()
    book["pulled"] = pulled
    book["matched"] = int(book.get("matched") or 0) + matched
    if stopped_reason:
        book["stopped_reason"] = stopped_reason
    else:
        book.pop("stopped_reason", None)
    detail["reconciliation"] = book
    run.tc_verdict_detail = detail
    await db.commit()


async def auto_reconcile_once(
    db: AsyncSession, *, lookback_seconds: int, window_seconds: int,
    fetcher: Optional[HttpFetcher] = None,
    max_attempts: Optional[int] = None,
    backoff_seconds: Optional[int] = None,
    max_pulls: Optional[int] = None,
) -> dict[str, Any]:
    """One sweep: for every configured connector kind, reconcile each recent run
    that still has unobserved detections. Returns counts for logging.

    A run is a candidate when it started within ``lookback_seconds`` and at
    least one of its results is still unobserved. Connectors with no integration
    are skipped silently.

    **Bounded.** This loop used to have no budget, no attempt cap, no backoff and
    no breaker: every unobserved run in a 24 h window was re-POSTed on every
    300 s sweep, forever. 100 runs in a POV day is ~28,800 alert queries against
    the customer's metered Public API, with the DC unaware. All four controls the
    verify sweep already had now apply here too — they had been built and then
    fitted only to the *cheaper* of the two loops.
    """
    from connectors.base import available_connectors  # noqa: PLC0415
    from integrations.xsiam import codes  # noqa: PLC0415

    from . import tuning  # noqa: PLC0415

    max_attempts = tuning.reconcile_max_attempts(max_attempts)
    backoff_seconds = tuning.reconcile_backoff_seconds(backoff_seconds)
    max_pulls = tuning.reconcile_max_pulls_per_sweep(max_pulls)

    store = CredentialStore(db)
    configured_kinds = {i.kind for i in await store.list_integrations()}
    active_kinds = [c["kind"] for c in available_connectors()
                    if configured_kinds.intersection(credential_kinds_for(c["kind"]))]
    if not active_kinds:
        # No reconcile connector does NOT imply no verification: the two use
        # different credential kinds, and a tenant wired only for XQL is a
        # legitimate configuration.
        return await _with_verify_phase(
            db, {"runs_considered": 0, "runs_reconciled": 0, "newly_matched": 0,
                 "kinds": [], "skipped": {}, "pulls_issued": 0},
            lookback_seconds=lookback_seconds)

    cutoff = datetime.utcnow() - timedelta(seconds=lookback_seconds)
    now = datetime.utcnow()
    runs = list((await db.execute(
        select(Run).where(Run.started_at >= cutoff)
    )).scalars().all())

    runs_considered = 0
    runs_reconciled = 0
    newly_total = 0
    pulls_issued = 0
    # Why a candidate produced nothing, counted by code. `auto_reconcile_once`
    # logged every skip at DEBUG, so a sweep that considered runs and matched
    # zero was indistinguishable from a sweep that did nothing at all — in
    # production that is a completely silent zero-coverage reconcile.
    skipped: dict[str, int] = {}
    breaker_tripped = False
    local_refused = False  # CortexSim's own request budget, not a tenant event

    def _note(code: str) -> None:
        skipped[code] = skipped.get(code, 0) + 1

    for run in runs:
        if pulls_issued >= max_pulls or breaker_tripped or local_refused:
            _note("sweep_budget_spent")
            continue
        results = list((await db.execute(
            select(Result).where(Result.run_id == run.run_id)
        )).scalars().all())
        if not any((not r.observed) and r.executed_at for r in results):
            continue
        candidates, never_delivered = reconcile_candidates(
            run, results, reported_steps=await reported_step_ids(db, run.run_id))
        if never_delivered and not any(
                (not r.observed) and r.executed_at for r in candidates):
            # Counted, not silent: a sweep that skips a queued or orphaned run
            # must say so rather than read as "nothing matched".
            _note("never_delivered")
            continue
        skip = _reconcile_eligible(run, max_attempts=max_attempts,
                                   backoff_seconds=backoff_seconds, now=now)
        if skip:
            _note(skip)
            if skip == "attempt_cap":
                # increment=False: recording WHY we stopped is not another
                # attempt. Written every sweep so the reason cannot be lost to a
                # later Tier-1 re-score.
                await _record_reconcile_attempt(
                    db, run, matched=0, pulled=0, increment=False,
                    stopped_reason=(
                        f"stopped polling after {max_attempts} attempts; no matching "
                        f"alert appeared in the tenant. The verdict stays `pending` — "
                        f"CortexSim stopped asking, the detection did not fail."),
                )
            continue
        runs_considered += 1
        matched_here = 0
        pulled_here = 0
        refused_here = False  # a pull for this run was refused by our own budget
        for kind in active_kinds:
            if pulls_issued >= max_pulls or breaker_tripped or local_refused:
                _note("sweep_budget_spent")
                break
            pulls_issued += 1
            try:
                outcome = await reconcile_run(
                    db, run, results, connector_kind=kind,
                    window_seconds=window_seconds, fetcher=fetcher,
                )
            except ReconcileError as e:
                _note(e.code)
                # A 429 is the customer's shared quota talking. Stop the whole
                # sweep rather than walking the remaining runs into the same wall.
                if _is_quota_error(e):
                    local = bool((e.detail or {}).get("refused_locally")) \
                        if isinstance(e.detail, dict) else False
                    if local:
                        local_refused = refused_here = True
                    else:
                        breaker_tripped = True
                    logger.warning(
                        "auto-reconcile: %s (%s) — sweep circuit-broken. %s",
                        "CortexSim's own request budget refused the pull"
                        if local else "tenant reported quota exhaustion", e.code,
                        LOCAL_REFUSAL_REMEDIATION if local
                        else codes.remediation_for(codes.XSIAM_QUOTA_ERROR))
                else:
                    logger.debug("auto-reconcile skip run=%s kind=%s: %s",
                                 run.run_id, kind, e.code)
                continue
            pulled_here += int(outcome.summary.get("pulled") or 0)
            if outcome.newly_matched:
                matched_here += outcome.newly_matched
        if matched_here:
            runs_reconciled += 1
            newly_total += matched_here
        # A pull CortexSim's own budget refused never asked the tenant, so it is
        # not an attempt: otherwise the cap would read "no matching alert
        # appeared in the tenant" about a tenant that was never queried.
        await _record_reconcile_attempt(db, run, matched=matched_here, pulled=pulled_here,
                                        increment=not refused_here)

    stats: dict[str, Any] = {
        "runs_considered": runs_considered,
        "runs_reconciled": runs_reconciled,
        "newly_matched": newly_total,
        "kinds": active_kinds,
        "skipped": skipped,
        "pulls_issued": pulls_issued,
        "quota_tripped": breaker_tripped,
        # CortexSim's own request budget stopped the sweep; the tenant said nothing.
        "refused_locally": local_refused,
    }
    if runs_considered and not newly_total:
        # A sweep that looked at runs and matched nothing is a SIGNAL, not a
        # no-op: either the detections are not firing or CortexSim is querying
        # the wrong window/tenant. Either way the DC should hear about it.
        logger.warning(
            "auto-reconcile considered %d run(s) and matched 0 detections "
            "(kinds=%s, skipped=%s). Check the tenant credential and that the "
            "run's datasets are ingested.",
            runs_considered, active_kinds, skipped or "{}")

    return await _with_verify_phase(db, stats, lookback_seconds=lookback_seconds)


def _is_quota_error(err: ReconcileError) -> bool:
    """True when a reconcile failure was the tenant's quota, not our config."""
    from integrations.xsiam import codes  # noqa: PLC0415

    detail = err.detail if isinstance(err.detail, dict) else {}
    return (detail.get("code") == codes.XSIAM_QUOTA_ERROR
            or detail.get("status") == 429)


async def _with_verify_phase(db: AsyncSession, stats: dict[str, Any], *,
                             lookback_seconds: int) -> dict[str, Any]:
    """Append the opt-in verify phase to a completed reconcile sweep.

    Strictly after the reconcile loop, so every run it scores already has
    whatever MTTD this sweep produced. Its own flag: reconcile and verify use
    different credential kinds and have wildly different query costs, so one
    opt-in must not silently enable the other. A verify failure never
    invalidates the reconcile results that preceded it.
    """
    if not settings.CORTEXSIM_AUTO_VERIFY:
        return stats
    try:
        stats["verify"] = await auto_verify_once(db, lookback_seconds=lookback_seconds)
    except Exception:  # pragma: no cover - defensive
        logger.exception("auto-verify phase failed — reconcile results stand")
    return stats


async def _refresh_ledgers_phase() -> None:
    """The case-ledger refresh sweep; a failure never stops the reconcile loop."""
    from database import AsyncSessionLocal  # noqa: PLC0415
    try:
        async with AsyncSessionLocal() as db:
            out = await refresh_case_ledgers_once(
                db, window_hours=settings.CORTEXSIM_CASE_LEDGER_WINDOW_HOURS,
                max_runs=settings.CORTEXSIM_CASE_LEDGER_MAX_RUNS_PER_SWEEP,
                min_interval_minutes=settings.CORTEXSIM_CASE_LEDGER_MIN_INTERVAL_MINUTES)
        if out["refreshed"] or out["skipped"]:
            logger.info("case-ledger refresh: %s", out)
    except Exception:  # pragma: no cover - defensive
        logger.exception("case-ledger refresh phase failed - continuing")


async def auto_reconcile_loop(interval_seconds: int, lookback_seconds: int,
                              window_seconds: int) -> None:
    """Run :func:`auto_reconcile_once` forever on a fixed cadence. Opt-in;
    started from the lifespan only when CORTEXSIM_AUTO_RECONCILE is set.
    Transient errors are logged and never kill the loop."""
    from database import AsyncSessionLocal  # noqa: PLC0415

    logger.info("auto-reconcile loop started interval=%ds lookback=%ds",
                interval_seconds, lookback_seconds)
    try:
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                async with AsyncSessionLocal() as db:
                    stats = await auto_reconcile_once(
                        db, lookback_seconds=lookback_seconds,
                        window_seconds=window_seconds)
                if stats["newly_matched"]:
                    logger.info("auto-reconcile: %d detection(s) validated across %d run(s) via %s",
                                stats["newly_matched"], stats["runs_reconciled"], stats["kinds"])
                if not (stats.get("quota_tripped") or stats.get("refused_locally")):
                    # Same flag (this loop only runs with it on), same breaker:
                    # a quota error in the reconcile sweep skips the refresh.
                    await _refresh_ledgers_phase()
            except Exception:  # pragma: no cover - defensive
                logger.exception("auto-reconcile sweep failed — continuing")
    except asyncio.CancelledError:  # pragma: no cover - shutdown path
        logger.info("auto-reconcile loop cancelled")
        raise
