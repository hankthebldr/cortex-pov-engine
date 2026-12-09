# Research Intake Charter

**Owner:** Domain Consulting (Cortex) · **Programs:** One Cortex, RoB (rhythm of the business, a One Cortex component) · **Since:** 2026-12-09

## Why this exists

The POV engine is a detection engineering tool that creates the signals,
data and evidence a real attacker would, so that every Cortex product line
lights up with its own detection patterns, logs and causality graphs. It
exists to make technical validation simpler and faster for Palo Alto Networks
domain consultants, because customers often lack the environment, tools and
method to test their security stack themselves.

Outside research (open-source tools, public detection corpora, Unit 42 notes,
competitor content) is the cheapest way to keep that coverage current. The
failure this charter fixes is research that is read and never reaches the
engine. Every item that comes in gets one decision, one owner and one place
to look it up.

## Four lanes

| Lane | What comes in | Where it lands |
|---|---|---|
| Product | A capability a Cortex product ships that the engine can't yet light up | Scenario plus TTP card |
| Engine | A tool or technique that would make the engine itself better (generators, harnesses, test patterns) | Engine code, behind a PR |
| Detection | Techniques public corpora detect and the engine has no scenario or card for | `detection-queue.json`, then `scripts/research_intake.py` |
| Competitive | Scenarios that show where Cortex wins against a named competitor | **Held:** this repo is public. Where competitive scenarios live is an open decision. |

## Gates (pass or stop, before any scoring)

1. **License.** GPL, AGPL, LGPL, SSPL, Elastic License, DRL, or an unclear
   license: **pattern only**. We learn the technique and write our own
   scenario and XQL; we copy no rule, code or text. Pattern-only items can
   score no higher than **Borrow**.
2. **Abused tool.** A tool that exists to attack (a C2, a red-team chain such
   as ARTEX): **detect only**. We simulate the telemetry it leaves; we never
   ship or run it.
3. **Live malware or customer data.** **Archive.** Nothing from a live sample
   and no PANW customer name or deal data enters this repo or the vault.

## Five criteria, 0 to 5 each

| Criterion | 0 | 3 | 5 |
|---|---|---|---|
| Coverage gap | We already cover it with a scenario and a card | The family is covered, this technique isn't | Nothing in the engine touches this family |
| POV value | No consultant would show it | Useful in some PoVs | Asked for in most PoVs, or lights up a product line we can't show today |
| Feasibility | Needs infrastructure we don't have | Buildable with known gaps | Runs in the lab today |
| Effort | Weeks, several people | A few days | Under a day with `research_intake.py` |
| Durability | Gone in a month | Stable for a year | A technique attackers have used for years |

**Total out of 25:** 18 or more **Recreate** (build our own), 12 to 17
**Borrow** (pattern only, smaller build), under 12 **Archive** (note why, move
on). **Cap: 3 new issues a week** across all lanes, so the queue never outruns
the people working it.

## Definition of done

An intake item is done when its PR merges to `dev` with a scenario, a TTP
card, its XQL or BIOC pair, and the PR's Evidence section. **Authored is not
proven:** an item is `authored` until it has fired in a real tenant, and
`coverage.json` reports `tenant_verified: 0` until a tenant run says
otherwise. Nothing in this lane may be quoted to a customer as tenant proof.

## Where things live

| Thing | Where |
|---|---|
| Ledger (one row per item: lane, program, scores, decision, issue, PR) | The Cortex Intake Ledger sheet (private; issues carry a ledger ID, never the link) |
| Work items | GitHub issues from the **Research intake** form, labelled `research-intake` |
| What we cover | `coverage.json` on the `research-data` branch, built by `scripts/build_coverage.py` |
| What we're missing | `detection-queue.json` on the `research-data` branch, built by `scripts/detections_sync.py` |
| Which upstreams, at which commit, under which license | `docs/research/upstreams.json` (changes only by PR) |
| License gate | `scripts/check_provenance.py`, on every PR |
| Turning one item into files | `scripts/research_intake.py`; see `docs/reference/research-intake-process.md` |

The two generated files live on `research-data` and never on `dev` or `main`,
so a feed run can't block a sprint PR. The nightly sync fires once
`.github/workflows/research-data.yml` reaches `main`, because GitHub runs
scheduled workflows only from the default branch.

## Weekly rhythm

| Day | Job | Does |
|---|---|---|
| Mon | Weekly open-source scout | Finds new tools across all projects; adds intake candidates |
| Tue | Detection Feed | Reads `detection-queue.json`, proposes the top detection gaps |
| Thu | Cortex Intake | Scores new items from One Cortex and RoB, files up to 3 issues |
| Sat | Gap-filler (Mac) | Reads the vault's One Cortex and RoB folders for items the cloud jobs can't see |

Each job writes a row to the ledger's Runs tab, so a job that goes quiet is
visible within a week.
