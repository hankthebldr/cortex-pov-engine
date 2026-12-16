"""Tests for scripts/check_provenance.py — the intake license gate.

Contracts:
  1. The repo as committed passes.
  2. An unpinned upstream fails.
  3. A GPL upstream marked copyable fails.
  4. A new registry source without a license fails; a grandfathered one passes.
"""
from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check_provenance.py"


@pytest.fixture(scope="module")
def cp():
    spec = importlib.util.spec_from_file_location("check_provenance", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def inputs(cp):
    load = lambda p: json.loads(p.read_text(encoding="utf-8"))
    return load(cp.UPSTREAMS), load(cp.REGISTRY), load(cp.BASELINE)


def test_repo_passes(cp, inputs):
    assert cp.check(*inputs) == []


def test_unpinned_upstream_fails(cp, inputs):
    up, reg, base = copy.deepcopy(inputs)
    up["upstreams"][0]["ref"] = "main"
    assert any("40-character" in e for e in cp.check(up, reg, base))


def test_gpl_marked_copyable_fails(cp, inputs):
    up, reg, base = copy.deepcopy(inputs)
    u42 = next(u for u in up["upstreams"] if u["license"].startswith("GPL"))
    u42["pattern_only"] = False
    assert any("pattern_only" in e for e in cp.check(up, reg, base))


def test_new_source_needs_license(cp, inputs):
    up, reg, base = copy.deepcopy(inputs)
    reg["sources"].append({"id": "SRC-NEW-THING"})
    assert any("SRC-NEW-THING" in e for e in cp.check(up, reg, base))
    reg["sources"][-1]["license"] = "Apache-2.0"
    assert cp.check(up, reg, base) == []
