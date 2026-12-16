"""Tests for scripts/detections_sync.py — the detection feed.

Contracts:
  1. Each parser maps a rule to its ATT&CK techniques (Sigma tags, Elastic
     threat blocks, Splunk mitre_attack_id at either level).
  2. A technique the engine covers with both a scenario and a card is not
     queued; one with neither is queued as gap "none"; one with only a
     scenario is queued as "no_card".
  3. No upstream rule body reaches the output: only titles and pinned links.
  4. A checkout that is not at the pinned commit is refused.
  5. A parser that reads zero rules fails loudly instead of emptying the queue.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "detections_sync.py"
SECRET_BODY = "UNIQUE_RULE_BODY_MARKER_7f3a"

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="needs git to build pinned fixture checkouts; the prod image has none, "
    "so CI enforces this in the host-run `python` job",
)


def _load_module():
    spec = importlib.util.spec_from_file_location("detections_sync", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def ds():
    return _load_module()


def _git_repo(path: Path, files: dict[str, str]) -> str:
    path.mkdir(parents=True)
    for rel, body in files.items():
        f = path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(body, encoding="utf-8")
    run = lambda *a: subprocess.run(["git", *a], cwd=path, check=True, capture_output=True, text=True)
    run("init", "-q")
    run("add", ".")
    run("-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qm", "fixture")
    return run("rev-parse", "HEAD").stdout.strip()


@pytest.fixture()
def world(tmp_path):
    work = tmp_path / "up"
    refs = {
        "sigma": _git_repo(work / "sigma", {"rules/a.yml": (
            "title: Sigma Proxy Exec\ntags:\n  - attack.execution\n  - attack.t1218.011\n"
            f"detection:\n  sel: {SECRET_BODY}\n")}),
        "elastic": _git_repo(work / "elastic", {"rules/b.toml": (
            '[rule]\nname = "Elastic Injection"\nquery = "' + SECRET_BODY + '"\n'
            '[[rule.threat]]\nframework = "MITRE ATT&CK"\n'
            '[[rule.threat.technique]]\nid = "T1055"\nname = "Process Injection"\n'
            '[[rule.threat.technique.subtechnique]]\nid = "T1055.012"\nname = "Hollowing"\n')}),
        "splunk": _git_repo(work / "splunk", {
            "detections/c.yml": f"name: Splunk Top Level\nmitre_attack_id:\n  - T1059.001\nsearch: {SECRET_BODY}\n",
            "detections/d.yml": f"name: Splunk Nested\ntags:\n  mitre_attack_id:\n    - T1003\nsearch: {SECRET_BODY}\n",
        }),
    }
    upstreams = {"upstreams": [
        {"id": "sigma", "repo": "x/sigma", "ref": refs["sigma"], "license": "LicenseRef-DRL-1.1",
         "pattern_only": True, "parser": "sigma", "paths": ["rules"]},
        {"id": "elastic", "repo": "x/elastic", "ref": refs["elastic"], "license": "Elastic-2.0",
         "pattern_only": True, "parser": "elastic", "paths": ["rules"]},
        {"id": "splunk", "repo": "x/splunk", "ref": refs["splunk"], "license": "Apache-2.0",
         "pattern_only": False, "parser": "splunk", "paths": ["detections"]},
    ]}
    coverage = {"techniques": {
        # scenario and card: fully covered, must not queue
        "T1059.001": {"parent": "T1059", "scenarios": ["SIM-A"], "cards": ["c1"]},
        # scenario only: queues as no_card
        "T1218.011": {"parent": "T1218", "scenarios": ["SIM-B"], "cards": []},
    }}
    return work, upstreams, coverage


def test_parsers_and_gap_types(ds, world):
    work, upstreams, coverage = world
    data = ds.build(upstreams, coverage, work, dt.date(2026, 12, 9))
    q = {r["technique"]: r for r in data["queue"]}
    assert "T1059.001" not in q
    assert q["T1218.011"]["gap"] == "no_card"
    assert q["T1055"]["gap"] == "none" and q["T1055.012"]["gap"] == "none"
    assert q["T1003"]["gap"] == "none"  # nested Splunk shape
    assert q["T1055"]["sources"]["elastic"]["pattern_only"] is True
    assert q["T1003"]["pattern_only"] is False


def test_no_rule_body_is_copied(ds, world):
    work, upstreams, coverage = world
    data = ds.build(upstreams, coverage, work, dt.date(2026, 12, 9))
    blob = json.dumps(data)
    assert SECRET_BODY not in blob
    ex = data["queue"][0]["sources"]
    for src in ex.values():
        for e in src["examples"]:
            assert set(e) == {"title", "url"}
            assert "/blob/" in e["url"]


def test_refuses_unpinned_checkout(ds, world):
    work, upstreams, coverage = world
    upstreams["upstreams"][0]["ref"] = "0" * 40
    with pytest.raises(ds.SyncError, match="pinned"):
        ds.build(upstreams, coverage, work, dt.date(2026, 12, 9))


def test_zero_rules_fails_loudly(ds, world):
    work, upstreams, coverage = world
    upstreams["upstreams"][2]["paths"] = ["no_such_dir"]
    with pytest.raises(ds.SyncError, match="0 rules"):
        ds.build(upstreams, coverage, work, dt.date(2026, 12, 9))
