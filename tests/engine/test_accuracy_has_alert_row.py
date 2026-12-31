"""A Detection Accuracy scenario expects at least one alert (#352).

Accuracy counts alert-backed rows. A scenario whose every row is an XQL query
has nothing to count, so its verdict could never leave ``pending``.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from connectors.measures import ACCURACY, is_verify_only, kpi_family
from tests.engine._corpus_scenarios import all_scenario_dicts


@pytest.fixture(autouse=True)
def _ttp_catalog(repo_root: Path):
    from engine.ttp_catalog import catalog  # noqa: PLC0415

    catalog.load(str(repo_root / "detection_scanner" / "ttps"))


def _rows(doc: dict) -> list[SimpleNamespace]:
    return [SimpleNamespace(signal_type=e["type"], ttp_ref=e.get("ttp_ref"),
                            detection_id=e.get("detection_id"), detection_kind=None)
            for step in doc["steps"] for e in step.get("expected_detections") or []]


def test_every_accuracy_scenario_has_an_alert_backed_row() -> None:
    scored = [d for d in all_scenario_dicts()
              if kpi_family(d.get("primary_kpi"), d.get("threshold")) == ACCURACY]
    assert len(scored) > 20, "too few accuracy scenarios; this check would pass on nothing"
    assert [d["scenario_id"] for d in scored if all(map(is_verify_only, _rows(d)))] == []
