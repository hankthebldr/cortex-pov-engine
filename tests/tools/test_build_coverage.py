"""Tests for scripts/build_coverage.py — the research-intake coverage map.

Contracts:
  1. The counts match the corpus on disk: every YAML with a scenario_id and
     every TTP card is read, and nothing else is counted as one.
  2. A known scenario's technique lands under that technique with its id.
  3. Every entry says `evidence: authored` and the file says tenant_verified 0,
     so the map cannot be quoted as tenant proof.
  4. An unrecognised technique id raises instead of reading as empty.
  5. The build is deterministic (two builds are byte-identical).
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "build_coverage.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("build_coverage", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def bc():
    return _load_module()


@pytest.fixture(scope="module")
def data(bc):
    return bc.build()


def _disk_counts():
    scenarios = 0
    for p in (REPO_ROOT / "scenarios").rglob("*.yml"):
        if p.name.startswith("_"):
            continue
        doc = yaml.safe_load(p.read_text(encoding="utf-8"))
        if isinstance(doc, dict) and "scenario_id" in doc:
            scenarios += 1
    cards = len(list((REPO_ROOT / "detection_scanner" / "ttps").glob("*.json")))
    return scenarios, cards


def test_counts_match_corpus(data):
    scenarios, cards = _disk_counts()
    assert scenarios > 0 and cards > 0
    assert data["counts"]["scenarios"] == scenarios
    assert data["counts"]["cards"] == cards
    assert data["counts"]["techniques"] == len(data["techniques"])


def test_known_scenario_is_mapped(data):
    doc = yaml.safe_load(
        (REPO_ROOT / "scenarios" / "edr" / "edr-001-credential-dumping.yml").read_text()
    )
    tech = doc["mitre_technique"].upper()
    assert doc["scenario_id"] in data["techniques"][tech]["scenarios"]


def test_everything_is_marked_authored(data):
    assert data["evidence"] == "authored"
    assert data["tenant_verified"] == 0
    assert all(v["evidence"] == "authored" for v in data["techniques"].values())


def test_bad_technique_raises(bc):
    with pytest.raises(bc.CoverageError):
        bc._norm_technique("Credential Dumping", "fixture.yml")


def test_build_is_deterministic(bc):
    assert bc.render(bc.build()) == bc.render(bc.build())
