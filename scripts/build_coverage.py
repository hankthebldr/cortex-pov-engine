#!/usr/bin/env python3
"""build_coverage.py — what the engine already covers, per ATT&CK / ATLAS technique.

The research intake lane (docs/research/CHARTER.md) scores outside research
against what CortexSim already ships. Its first criterion, *coverage gap*, needs
one honest answer per technique: which scenarios emulate it and which TTP cards
carry detections for it. This script builds that answer from the corpus on disk
and writes it as JSON, so a scheduled job can read it without booting SimCore.

What it reads:
  scenarios/**/*.yml                 (files with a scenario_id; probe, campaign
                                     and package YAML is skipped and counted)
                                     scenario_id, plane, mitre_technique,
                                     additional_techniques[], every detection_id
  detection_scanner/ttps/*.json      id, mitre_attack.techniques[], and the
                                     detections.* arrays (counted by type)

What it writes (default docs/research/coverage.json, or --out / --stdout):
  per technique: scenario ids, planes, card ids, detection counts by type, and
  `evidence: "authored"`.

Honesty contract (CLAUDE.md, Gate A5):
  * Every entry is **authored**, never tenant-verified. The file says so at the
    top and on every technique, so a reader cannot quote it as proof that a
    Cortex tenant raised an alert. `tenant_verified` is 0 and stays 0 here.
  * An unrecognized shape raises. A scenario without a scenario_id or a card
    without an id is an error, not a silent skip.
  * Output is deterministic (sorted keys, no timestamps) so an unchanged corpus
    produces a byte-identical file and `--check` can compare it.

Usage:
  scripts/build_coverage.py                    # write docs/research/coverage.json
  scripts/build_coverage.py --stdout           # print instead of writing
  scripts/build_coverage.py --check            # exit 1 if the file is stale
  scripts/build_coverage.py --out path.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SCENARIOS_DIR = REPO_ROOT / "scenarios"
TTPS_DIR = REPO_ROOT / "detection_scanner" / "ttps"
DEFAULT_OUT = REPO_ROOT / "docs" / "research" / "coverage.json"

# ATT&CK (T1059, T1059.001) and ATLAS (AML.T0051, AML.T0051.000).
TECHNIQUE_RE = re.compile(r"^(T\d{4}(\.\d{3})?|AML\.T\d{4}(\.\d{3})?)$")

SCHEMA_VERSION = 1


class CoverageError(ValueError):
    """A corpus file has a shape this builder does not recognise."""


def _norm_technique(raw: object, where: str) -> str:
    if not isinstance(raw, str):
        raise CoverageError(f"{where}: technique id is not a string: {raw!r}")
    tid = raw.strip().upper()
    if not TECHNIQUE_RE.match(tid):
        raise CoverageError(f"{where}: unrecognised technique id {raw!r}")
    return tid


def _walk_detection_ids(node: object, out: set[str]) -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "detection_id" and isinstance(v, str):
                out.add(v)
            else:
                _walk_detection_ids(v, out)
    elif isinstance(node, list):
        for v in node:
            _walk_detection_ids(v, out)


def load_scenarios(root: Path = REPO_ROOT, skipped: list[str] | None = None) -> list[dict]:
    rows = []
    if skipped is None:
        skipped = []
    for path in sorted((root / "scenarios").rglob("*.yml")):
        if path.name.startswith("_"):
            continue  # _schema.yml and friends
        rel = path.relative_to(root).as_posix()
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict) or "scenario_id" not in doc:
            # Probe, campaign and package files live under scenarios/ too.
            # The loader skips any YAML without a scenario_id; so do we, and
            # the count is reported so a skip is visible, never silent.
            skipped.append(rel)
            continue
        techniques = []
        if doc.get("mitre_technique"):
            techniques.append(_norm_technique(doc["mitre_technique"], rel))
        for extra in doc.get("additional_techniques") or []:
            raw = extra.get("technique") if isinstance(extra, dict) else extra
            techniques.append(_norm_technique(raw, rel))
        det_ids: set[str] = set()
        _walk_detection_ids(doc, det_ids)
        rows.append({
            "id": doc["scenario_id"],
            "path": rel,
            "plane": doc.get("plane"),
            "status": doc.get("status"),
            "techniques": sorted(set(techniques)),
            "detection_ids": sorted(det_ids),
        })
    return rows


def load_cards(root: Path = REPO_ROOT) -> list[dict]:
    rows = []
    for path in sorted((root / "detection_scanner" / "ttps").glob("*.json")):
        rel = path.relative_to(root).as_posix()
        doc = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict) or "id" not in doc:
            raise CoverageError(f"{rel}: not a TTP card (no id)")
        techniques = []
        for t in (doc.get("mitre_attack") or {}).get("techniques") or []:
            raw = t.get("subtechnique_id") or t.get("technique_id")
            techniques.append(_norm_technique(raw, rel))
        detections = doc.get("detections") or {}
        if not isinstance(detections, dict):
            raise CoverageError(f"{rel}: detections is not an object")
        counts = {k: len(v) for k, v in sorted(detections.items()) if isinstance(v, list) and v}
        rows.append({
            "id": doc["id"],
            "path": rel,
            "status": doc.get("status"),
            "techniques": sorted(set(techniques)),
            "detections": counts,
        })
    return rows


def build(root: Path = REPO_ROOT) -> dict:
    skipped: list[str] = []
    scenarios = load_scenarios(root, skipped)
    cards = load_cards(root)

    by_tech: dict[str, dict] = defaultdict(lambda: {
        "scenarios": set(), "planes": set(), "cards": set(),
        "detections": defaultdict(int),
    })
    for s in scenarios:
        for t in s["techniques"]:
            e = by_tech[t]
            e["scenarios"].add(s["id"])
            if s["plane"]:
                e["planes"].add(s["plane"])
    for c in cards:
        for t in c["techniques"]:
            e = by_tech[t]
            e["cards"].add(c["id"])
            for kind, n in c["detections"].items():
                e["detections"][kind] += n

    techniques = {}
    for t in sorted(by_tech):
        e = by_tech[t]
        techniques[t] = {
            "parent": t.split(".")[0] if t.startswith("T") else ".".join(t.split(".")[:2]),
            "scenarios": sorted(e["scenarios"]),
            "planes": sorted(e["planes"]),
            "cards": sorted(e["cards"]),
            "detections": dict(sorted(e["detections"].items())),
            "evidence": "authored",
        }

    parents = {v["parent"] for v in techniques.values()}
    return {
        "schema_version": SCHEMA_VERSION,
        "generator": "scripts/build_coverage.py",
        "evidence": "authored",
        "tenant_verified": 0,
        "note": (
            "Authored coverage only. No entry here has been executed against a "
            "live Cortex tenant; do not quote it as detection proof."
        ),
        "counts": {
            "scenarios": len(scenarios),
            "non_scenario_yaml_skipped": len(skipped),
            "cards": len(cards),
            "techniques": len(techniques),
            "parent_techniques": len(parents),
            "techniques_with_scenario": sum(1 for v in techniques.values() if v["scenarios"]),
            "techniques_with_card": sum(1 for v in techniques.values() if v["cards"]),
            "techniques_with_both": sum(
                1 for v in techniques.values() if v["scenarios"] and v["cards"]
            ),
        },
        "techniques": techniques,
    }


def render(data: dict) -> str:
    return json.dumps(data, indent=2, sort_keys=False, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--stdout", action="store_true")
    ap.add_argument("--check", action="store_true",
                    help="exit 1 if --out differs from a fresh build")
    args = ap.parse_args(argv)

    text = render(build())
    if args.stdout:
        sys.stdout.write(text)
        return 0
    if args.check:
        current = args.out.read_text(encoding="utf-8") if args.out.exists() else ""
        if current != text:
            print(f"{args.out} is stale; run scripts/build_coverage.py", file=sys.stderr)
            return 1
        print(f"{args.out} is current")
        return 0
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8")
    counts = json.loads(text)["counts"]
    print(f"wrote {args.out.relative_to(REPO_ROOT) if args.out.is_relative_to(REPO_ROOT) else args.out}: "
          f"{counts['techniques']} techniques from {counts['scenarios']} scenarios "
          f"and {counts['cards']} cards")
    return 0


if __name__ == "__main__":
    sys.exit(main())
