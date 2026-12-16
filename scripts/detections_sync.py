#!/usr/bin/env python3
"""detections_sync.py — what the public detection corpora cover that CortexSim does not.

Part of the research intake lane (docs/research/CHARTER.md, detection lane).
Reads public detection repositories at the commits pinned in
docs/research/upstreams.json, maps every rule to its ATT&CK technique, compares
that against docs/research/coverage.json (scripts/build_coverage.py), and writes
docs/research/detection-queue.json: one row per technique the upstreams detect
and the engine has no scenario or no TTP card for.

It copies no rule text. Each queue row carries the technique, how many rules
each upstream has for it, up to three example rule *titles and links* at the
pinned commit, the upstream's SPDX license, and a pattern_only flag. A row is a
pointer for a human (or the weekly intake routine) to read upstream and author
our own scenario and XQL pair; it is never something to paste.

Unit 42's timely-threat-intel notes carry no technique tags, so they are listed
separately under `recent_reports` (title, date and link only) for triage.

Pinned refs: the upstream commits live in upstreams.json and change only by a
reviewed PR, so a nightly run is reproducible and an upstream force-push or a
license change cannot slip in unseen. `--bump` rewrites the pins to each
upstream's current HEAD (run it by hand, review the diff, open a PR).

Usage:
  scripts/detections_sync.py --clone --workdir /tmp/upstreams
  scripts/detections_sync.py --workdir /tmp/upstreams --coverage docs/research/coverage.json
  scripts/detections_sync.py --bump --workdir /tmp/upstreams
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
import tomllib
from collections import defaultdict
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
UPSTREAMS = REPO_ROOT / "docs" / "research" / "upstreams.json"
COVERAGE = REPO_ROOT / "docs" / "research" / "coverage.json"
OUT = REPO_ROOT / "docs" / "research" / "detection-queue.json"

TECH_RE = re.compile(r"^T\d{4}(\.\d{3})?$")
SIGMA_TAG_RE = re.compile(r"^attack\.(t\d{4}(?:\.\d{3})?)$", re.I)
U42_NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-(.+)\.txt$")
EXAMPLES_PER_SOURCE = 3


class SyncError(RuntimeError):
    pass


def _git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def clone(up: dict, workdir: Path) -> Path:
    """Fetch exactly the pinned commit, sparse, with no blobs outside `paths`."""
    dest = workdir / up["id"]
    url = f"https://github.com/{up['repo']}"
    if not dest.exists():
        _git("init", "-q", str(dest))
        _git("remote", "add", "origin", url, cwd=dest)
    if up.get("paths"):
        _git("sparse-checkout", "set", "--no-cone", *[f"/{p}/" for p in up["paths"]], cwd=dest)
    _git("fetch", "-q", "--depth", "1", "--filter=blob:none", "origin", up["ref"], cwd=dest)
    _git("checkout", "-q", "--detach", "FETCH_HEAD", cwd=dest)
    head = _git("rev-parse", "HEAD", cwd=dest)
    if head != up["ref"]:
        raise SyncError(f"{up['id']}: checked out {head}, pinned {up['ref']}")
    return dest


def _rule_files(root: Path, paths: list[str], suffix: str):
    for p in paths:
        base = root / p
        if base.exists():
            yield from sorted(base.rglob(f"*{suffix}"))


def parse_sigma(root: Path, paths: list[str]):
    for f in _rule_files(root, paths, ".yml"):
        try:
            doc = yaml.safe_load(f.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            continue  # upstream's problem; a broken rule is not a technique
        if not isinstance(doc, dict):
            continue
        techs = {m.group(1).upper() for t in doc.get("tags") or []
                 if isinstance(t, str) and (m := SIGMA_TAG_RE.match(t))}
        if techs:
            yield f, str(doc.get("title") or f.stem), techs


def parse_elastic(root: Path, paths: list[str]):
    for f in _rule_files(root, paths, ".toml"):
        try:
            doc = tomllib.loads(f.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError:
            continue
        rule = doc.get("rule") or {}
        techs = set()
        for threat in rule.get("threat") or []:
            for t in threat.get("technique") or []:
                if TECH_RE.match(str(t.get("id", ""))):
                    techs.add(t["id"])
                for st in t.get("subtechnique") or []:
                    if TECH_RE.match(str(st.get("id", ""))):
                        techs.add(st["id"])
        if techs:
            yield f, str(rule.get("name") or f.stem), techs


def parse_splunk(root: Path, paths: list[str]):
    for f in _rule_files(root, paths, ".yml"):
        try:
            doc = yaml.safe_load(f.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            continue
        if not isinstance(doc, dict):
            continue
        # Newer security_content keeps mitre_attack_id at the top level; older
        # releases nest it under tags. Read both so a re-pin either way works.
        tags = doc.get("tags") if isinstance(doc.get("tags"), dict) else {}
        ids = doc.get("mitre_attack_id") or tags.get("mitre_attack_id")
        techs = {str(i).upper() for i in ids or [] if TECH_RE.match(str(i).upper())}
        if techs:
            yield f, str(doc.get("name") or f.stem), techs


PARSERS = {"sigma": parse_sigma, "elastic": parse_elastic, "splunk": parse_splunk}


def recent_reports(root: Path, up: dict, today: dt.date, days: int) -> list[dict]:
    out = []
    for f in sorted(root.glob("*.txt"), reverse=True):
        m = U42_NAME_RE.match(f.name)
        if not m:
            continue
        when = dt.date.fromisoformat(m.group(1))
        if (today - when).days > days:
            break
        out.append({
            "date": m.group(1),
            "title": m.group(2).replace("-", " "),
            "url": f"https://github.com/{up['repo']}/blob/{up['ref']}/{f.name}",
            "license": up["license"],
            "pattern_only": up["pattern_only"],
            "techniques": [],
            "triage": "needs-technique-mapping",
        })
    return out


def build(upstreams: dict, coverage: dict, workdir: Path, today: dt.date) -> dict:
    covered = coverage["techniques"]
    rows: dict[str, dict] = defaultdict(lambda: {"sources": {}})
    reports: list[dict] = []
    pins = []

    for up in upstreams["upstreams"]:
        root = workdir / up["id"]
        if not root.exists():
            raise SyncError(f"{up['id']}: no checkout at {root}; run with --clone")
        head = _git("rev-parse", "HEAD", cwd=root)
        if head != up["ref"]:
            raise SyncError(f"{up['id']}: checkout is {head}, pinned {up['ref']}")
        pins.append({k: up[k] for k in ("id", "repo", "ref", "license", "pattern_only")})

        if up["parser"] == "unit42_notes":
            reports.extend(recent_reports(root, up, today, up.get("recent_days", 45)))
            continue

        parse = PARSERS.get(up["parser"])
        if parse is None:
            raise SyncError(f"{up['id']}: unknown parser {up['parser']!r}")
        n_rules = 0
        for f, title, techs in parse(root, up.get("paths") or []):
            n_rules += 1
            rel = f.relative_to(root).as_posix()
            for t in techs:
                src = rows[t]["sources"].setdefault(up["id"], {
                    "rules": 0, "license": up["license"],
                    "pattern_only": up["pattern_only"], "examples": [],
                })
                src["rules"] += 1
                if len(src["examples"]) < EXAMPLES_PER_SOURCE:
                    src["examples"].append({
                        "title": title,
                        "url": f"https://github.com/{up['repo']}/blob/{up['ref']}/{rel}",
                    })
        if n_rules == 0:
            raise SyncError(f"{up['id']}: parsed 0 rules; the layout changed or the pin is wrong")

    # A parent counts as covered when any technique under it has a scenario or
    # card, so "T1218 with nothing" next to a covered T1218.011 reads as a
    # softer gap than a family the engine has never touched.
    covered_parents = {v.get("parent") or k.split(".")[0] for k, v in covered.items()
                       if v.get("scenarios") or v.get("cards")}
    queue = []
    for t in sorted(rows):
        cov = covered.get(t) or {}
        has_scenario = bool(cov.get("scenarios"))
        has_card = bool(cov.get("cards"))
        if has_scenario and has_card:
            continue
        sources = rows[t]["sources"]
        queue.append({
            "technique": t,
            "gap": "none" if not (has_scenario or has_card)
                   else ("no_scenario" if not has_scenario else "no_card"),
            "parent_covered": t.split(".")[0] in covered_parents,
            "upstreams": len(sources),
            "upstream_rules": sum(s["rules"] for s in sources.values()),
            "pattern_only": all(s["pattern_only"] for s in sources.values()),
            "sources": dict(sorted(sources.items())),
        })
    # Most-corroborated gaps first: a technique three corpora detect and we
    # have nothing for is the strongest signal this feed can give.
    queue.sort(key=lambda r: (-r["upstreams"], r["parent_covered"], -r["upstream_rules"], r["technique"]))

    return {
        "schema_version": 1,
        "generator": "scripts/detections_sync.py",
        "generated_on": today.isoformat(),
        "note": ("Pointers only. No upstream rule text is stored here; read the "
                 "rule at its pinned link and author our own scenario and XQL pair. "
                 "pattern_only=true means the license allows learning the pattern, "
                 "not copying the rule."),
        "upstreams": pins,
        "counts": {
            "upstream_techniques": len(rows),
            "queue": len(queue),
            "gap_none": sum(1 for r in queue if r["gap"] == "none"),
            "gap_no_scenario": sum(1 for r in queue if r["gap"] == "no_scenario"),
            "gap_no_card": sum(1 for r in queue if r["gap"] == "no_card"),
            "recent_reports": len(reports),
        },
        "queue": queue,
        "recent_reports": reports,
    }


def bump(upstreams: dict) -> dict:
    for up in upstreams["upstreams"]:
        line = _git("ls-remote", f"https://github.com/{up['repo']}", "HEAD")
        up["ref"] = line.split()[0]
    return upstreams


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--workdir", type=Path, required=True)
    ap.add_argument("--clone", action="store_true", help="fetch each pinned upstream first")
    ap.add_argument("--bump", action="store_true", help="re-pin upstreams.json to current HEADs and exit")
    ap.add_argument("--upstreams", type=Path, default=UPSTREAMS)
    ap.add_argument("--coverage", type=Path, default=COVERAGE)
    ap.add_argument("--out", type=Path, default=OUT)
    ap.add_argument("--today", type=dt.date.fromisoformat, default=dt.date.today())
    args = ap.parse_args(argv)

    upstreams = json.loads(args.upstreams.read_text(encoding="utf-8"))
    if args.bump:
        args.upstreams.write_text(json.dumps(bump(upstreams), indent=2) + "\n", encoding="utf-8")
        print(f"re-pinned {args.upstreams}; review the diff and open a PR")
        return 0

    args.workdir.mkdir(parents=True, exist_ok=True)
    if args.clone:
        for up in upstreams["upstreams"]:
            clone(up, args.workdir)

    coverage = json.loads(args.coverage.read_text(encoding="utf-8"))
    data = build(upstreams, coverage, args.workdir, args.today)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    c = data["counts"]
    print(f"wrote {args.out}: {c['queue']} queued techniques "
          f"({c['gap_none']} with nothing, {c['gap_no_scenario']} without a scenario, "
          f"{c['gap_no_card']} without a card) from {c['upstream_techniques']} upstream techniques; "
          f"{c['recent_reports']} recent Unit 42 notes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
