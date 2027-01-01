"""A card's detection matches what a step emits, never how CortexSim ran it (#364).

A rule keyed on CortexSim's own command line fires whenever the harness runs and
never on the behaviour it is named for.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

HARNESS = re.compile(
    r"eal_simulator|cortexsim[-_]agent|llm_provider_egress|\beal --relay\b", re.IGNORECASE)
BODIES = (("biocs", "logic"), ("xql_queries", "query"), ("correlation_rules", "logic"),
          ("modeling_rules", "logic"))


def harness_matches(card: dict) -> list[str]:
    detections = card["detections"]
    return [f"{card['id']} {kind}: {obj.get('name')}"
            for kind, body in BODIES for obj in detections.get(kind) or []
            if HARNESS.search(obj.get(body) or "")]


def test_no_detection_matches_the_harness(repo_root: Path) -> None:
    cards = [json.loads(p.read_text())
             for p in sorted((repo_root / "detection_scanner" / "ttps").glob("*.json"))]
    assert len(cards) > 100, "the corpus did not load; this check would pass on nothing"
    assert [m for card in cards for m in harness_matches(card)] == []


def test_the_check_finds_a_harness_command_line() -> None:
    card = {"id": "T", "detections": {"biocs": [{
        "name": "n", "logic": 'action_process_image_command_line contains "scripts.eal_simulator.cli"'}]}}
    assert harness_matches(card) == ["T biocs: n"]
