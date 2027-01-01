"""A slow tenant read does not hold the event loop (#359).

The connector's reads are synchronous. Called straight from ``reconcile_run``
they stopped SimCore's one event loop until the tenant answered (a cold tenant
has taken 13 s), and every other request waited with them: the console's, and
the beacon's ``/control`` and ``/tasks`` polls during a live pull run. #326 had
already released the database write lock across the same reads; the polls still
queued behind them.

Freeing the loop also lets other requests change the run while a read is out,
which could not happen before, so the last tests pin what a review does then.
"""
from __future__ import annotations

import ast
import asyncio
import threading
from datetime import datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from tests.connectors.test_no_write_lock_across_tenant_calls import file_db  # noqa: F401
from tests.connectors.test_reconcile_case_ledger import ACC, _alerts, _case, _tenant
from tests.connectors.test_reconcile_queries_issued import _alert, _reconcile, _setup
from tests.connectors.test_verification_service import _seed

#: How long the injected tenant waits for the poll before it gives up. Only a
#: blocked loop ever waits this long.
TENANT_PATIENCE = 3.0


class SlowTenant:
    """``inner``, but the first request whose URL holds ``slow`` answers only
    once :attr:`answer` is set."""

    def __init__(self, inner, slow: str) -> None:
        self.inner, self.slow = inner, slow
        self.reading, self.answer = threading.Event(), threading.Event()
        self.released = None

    def __call__(self, method, url, headers, body, timeout):
        if self.slow in url and self.released is None:
            self.reading.set()
            self.released = self.answer.wait(TENANT_PATIENCE)
        return self.inner(method, url, headers, body, timeout)


def _prepare(SessionLocal) -> None:
    _seed(SessionLocal, results=2, threshold=ACC, primary_kpi="Detection Accuracy")
    asyncio.run(_setup(SessionLocal, techniques=("T1003.001", "T1059")))


async def _while_reading(tenant: SlowTenant, review, during):
    """Start ``review``, run ``during`` while the tenant holds its read, then
    let the tenant answer. Returns ``(review result, during result)``."""
    task = asyncio.create_task(review)
    try:
        assert await asyncio.to_thread(tenant.reading.wait, 10), "the tenant was never read"
        got = await during()
    finally:
        tenant.answer.set()
    return await asyncio.wait_for(task, 20), got


def _control_poll(SessionLocal):
    from api.runs import router as runs_router
    from database import get_db
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(runs_router, prefix="/api")

    async def _get_db():
        async with SessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = _get_db

    async def poll():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://simcore") as beacon:
            return await beacon.get("/api/runs/run-1/control")

    return poll


@pytest.mark.parametrize("slow", ["alerts", "incidents", "issue/search"])
def test_a_control_poll_is_answered_while_a_review_waits_on_the_tenant(file_db, slow):  # noqa: F811
    _path, SessionLocal = file_db
    _prepare(SessionLocal)
    inner, calls = _tenant(_alerts(), [_case()])
    tenant = SlowTenant(inner, slow)

    (summary, _run), poll = asyncio.run(_while_reading(
        tenant, _reconcile(SessionLocal, tenant), _control_poll(SessionLocal)))

    assert tenant.released is True, "the poll was answered only after the tenant read gave up"
    assert poll.status_code == 200 and poll.json()["run_id"] == "run-1"
    assert calls == {"alerts": 1, "cases": 1, "issues": 1}
    assert summary["observed"] == 2


def test_a_control_poll_is_answered_while_a_case_ledger_refresh_reads(file_db):  # noqa: F811
    from connectors.service import refresh_case_ledger
    from models import Run

    _path, SessionLocal = file_db
    _prepare(SessionLocal)
    inner, _ = _tenant(_alerts(), [_case()])
    asyncio.run(_reconcile(SessionLocal, inner))
    tenant = SlowTenant(inner, "incidents")

    async def _refresh():
        async with SessionLocal() as db:
            run = (await db.execute(select(Run))).scalars().first()
            return await refresh_case_ledger(db, run, fetcher=tenant, force=True)

    out, poll = asyncio.run(_while_reading(tenant, _refresh(), _control_poll(SessionLocal)))

    assert tenant.released is True, "the poll was answered only after the tenant read gave up"
    assert poll.status_code == 200
    assert out["refreshed"] is True


def test_the_reconcile_preflight_probes_off_the_event_loop(file_db, monkeypatch):  # noqa: F811
    import connectors.base as base
    from api.connectors import preflight_connector
    from connectors.base import ConnectorError

    _path, SessionLocal = file_db
    _prepare(SessionLocal)
    probed_on: list = []

    def unreachable(*_a, **_kw):
        probed_on.append(threading.get_ident())
        raise ConnectorError("transport error reaching the tenant: no route")

    monkeypatch.setattr(base, "default_http_fetcher", unreachable)

    async def _go():
        async with SessionLocal() as db:
            report = await preflight_connector("xsiam", integration=None, datasets=None,
                                               response_layer=True, db=db)
        return threading.get_ident(), report

    loop_thread, report = asyncio.run(_go())

    assert report["overall"] == "blocked"
    assert probed_on and loop_thread not in probed_on


def test_no_connector_read_is_called_on_the_event_loop():
    """``conn.pull*(...)`` called directly in the service blocks the loop; the
    reads go through ``asyncio.to_thread(conn.pull*, ...)``. Reaches the
    endpoint read too, which only a native case split makes."""
    import connectors.service as service

    tree = ast.parse(Path(service.__file__).read_text(encoding="utf-8"))
    direct = [f"{n.func.attr}:{n.lineno}" for n in ast.walk(tree)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
              and isinstance(n.func.value, ast.Name) and n.func.value.id == "conn"
              and n.func.attr.startswith("pull")]
    assert direct == []


# ---------------------------------------------------------------------------
# What a review does when the run changes while it reads
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("slow", ["alerts", "incidents"])
def test_a_step_reported_not_run_during_the_read_is_not_credited(file_db, slow):  # noqa: F811
    """The beacon's ``/complete`` lands mid-read and says a step never ran. The
    rows the review loaded before the read still say pending; crediting from
    them would report a detection for a step that did not execute."""
    from models import Result

    _path, SessionLocal = file_db
    _prepare(SessionLocal)
    inner, _ = _tenant(_alerts(), [_case()])
    tenant = SlowTenant(inner, slow)

    async def _complete():
        async with SessionLocal() as db:
            row = (await db.execute(select(Result).order_by(Result.id))).scalars().first()
            row.outcome, row.outcome_reason = "not_executed", "TOOL_ABSENT"
            await db.commit()
            return row.id

    (summary, _run), row_id = asyncio.run(_while_reading(
        tenant, _reconcile(SessionLocal, tenant), _complete))

    async def _row():
        async with SessionLocal() as db:
            return await db.get(Result, row_id)

    row = asyncio.run(_row())
    assert (row.outcome, row.outcome_reason) == ("not_executed", "TOOL_ABSENT")
    assert not row.observed and row.observed_at is None
    assert summary["observed"] == 1


@pytest.mark.parametrize("slow", ["alerts", "incidents"])
def test_a_row_credited_by_hand_during_the_read_keeps_its_credit(file_db, slow):  # noqa: F811
    """``POST /observations`` does not wait for a review, so it can credit a row
    between the match and the write (the case read is out). The review must not
    replace that credit, its time or its MTTD with its own earlier match."""
    from api.connectors import ObservationsBody, ingest_observations
    from models import Observation, Result

    _path, SessionLocal = file_db
    _prepare(SessionLocal)
    inner, _ = _tenant(_alerts(), [_case()])
    tenant = SlowTenant(inner, slow)

    async def _rows():
        async with SessionLocal() as db:
            return (await db.execute(select(Result).order_by(Result.id))).scalars().all()

    async def _by_hand():
        pulled = _alert("by-hand", seconds=90)
        alert = {"id": "by-hand", "host": pulled["host_name"], "technique": "T1003.001",
                 "alert_source": pulled["source"], "time": pulled["detection_timestamp"]}
        async with SessionLocal() as db:
            await ingest_observations("run-1", ObservationsBody(observations=[alert]), db=db)
        return (await _rows())[0]

    (summary, _run), credited = asyncio.run(_while_reading(
        tenant, _reconcile(SessionLocal, tenant), _by_hand))

    async def _external_ids():
        async with SessionLocal() as db:
            return (await db.execute(select(Observation.external_id).where(
                Observation.result_id == credited.id))).scalars().all()

    row = asyncio.run(_rows())[0]
    assert credited.observed and credited.observed_at is not None
    assert (row.observed_at, row.mttd_seconds, row.notes) == (
        credited.observed_at, credited.mttd_seconds, credited.notes)
    assert asyncio.run(_external_ids()) == ["by-hand"]
    assert summary["observed"] == 2 and summary["newly_matched"] == 1


def test_two_reviews_of_one_run_do_not_credit_it_twice(file_db):  # noqa: F811
    """An operator's review and the auto sweep can now overlap. The second
    waits for the first and reads what it stored."""
    from models import Observation, Result

    _path, SessionLocal = file_db
    _prepare(SessionLocal)
    inner, _ = _tenant(_alerts(), [_case()])
    tenant = SlowTenant(inner, "alerts")

    async def _go():
        async def _second():
            task = asyncio.create_task(_reconcile(SessionLocal, inner))
            done, _pending = await asyncio.wait({task}, timeout=0.5)
            assert not done, "the second review did not wait for the first"
            return task

        first, second = await _while_reading(tenant, _reconcile(SessionLocal, tenant), _second)
        return first, await asyncio.wait_for(second, 20)

    (first, _), (second, _) = asyncio.run(_go())

    async def _stored():
        async with SessionLocal() as db:
            return ((await db.execute(select(Result))).scalars().all(),
                    (await db.execute(select(Observation))).scalars().all())

    rows, observations = asyncio.run(_stored())
    assert first["newly_matched"] == 2 and second["newly_matched"] == 0
    assert first["observed"] == second["observed"] == 2
    assert [(r.notes or "").count("auto-validated") for r in rows] == [1, 1]
    assert sorted(o.external_id for o in observations) == ["a", "b"]
    assert all(r.observed_at < datetime.utcnow() for r in rows)
