#!/usr/bin/env python3
"""check_provenance.py — the research intake's license and provenance gate.

detection_scanner/scripts/validate.py already proves that every TTP card's
source_refs and publisher_ids resolve to the source registry and that each card
has one primary reference. This check adds only what the intake lane needs on
top of that, and runs on every pull request:

  1. Every upstream in docs/research/upstreams.json is pinned to a full commit
     SHA, names a GitHub repo, carries a license identifier, and says whether
     it is pattern_only. A copyleft or source-available license must be
     pattern_only, so nothing from it can be read as copyable.
  2. Ratchet on the source registry: an id that is not in
     docs/research/provenance-baseline.json must carry a `license` field. The
     40 sources registered before this rule are grandfathered; the baseline may
     shrink, never grow.

Exit 0 on pass, 1 on any failure. `--list` prints what was checked.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
UPSTREAMS = REPO_ROOT / "docs" / "research" / "upstreams.json"
BASELINE = REPO_ROOT / "docs" / "research" / "provenance-baseline.json"
REGISTRY = REPO_ROOT / "detection_scanner" / "sources" / "source-registry.json"

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")
LICENSE_RE = re.compile(r"^(LicenseRef-[A-Za-z0-9.-]+|proprietary-terms|[A-Za-z0-9.+-]+)$")
# Licenses whose terms forbid copying rule text into this repo (copyleft or
# source-available). Upstreams under these must be pattern_only.
PATTERN_ONLY_LICENSES = re.compile(
    r"^(GPL|AGPL|LGPL|SSPL|Elastic-|BUSL|LicenseRef-DRL|CC-BY-SA|CC-BY-NC|proprietary-terms)", re.I)


def check(upstreams: dict, registry: dict, baseline: dict) -> list[str]:
    errs: list[str] = []
    seen = set()
    for up in upstreams.get("upstreams", []):
        uid = up.get("id", "<no id>")
        if uid in seen:
            errs.append(f"upstreams.json: duplicate id {uid}")
        seen.add(uid)
        if not SHA_RE.match(str(up.get("ref", ""))):
            errs.append(f"upstreams.json[{uid}]: ref must be a full 40-character commit SHA")
        if not REPO_RE.match(str(up.get("repo", ""))):
            errs.append(f"upstreams.json[{uid}]: repo must be owner/name on GitHub")
        lic = str(up.get("license", ""))
        if not lic or not LICENSE_RE.match(lic):
            errs.append(f"upstreams.json[{uid}]: license must be an SPDX id or LicenseRef-*")
        if not isinstance(up.get("pattern_only"), bool):
            errs.append(f"upstreams.json[{uid}]: pattern_only must be true or false")
        elif PATTERN_ONLY_LICENSES.match(lic) and not up["pattern_only"]:
            errs.append(f"upstreams.json[{uid}]: {lic} does not allow copying; set pattern_only true")

    grandfathered = set(baseline.get("registry_ids_without_license", []))
    for src in registry.get("sources", []):
        sid = src.get("id")
        lic = src.get("license")
        if sid in grandfathered:
            continue
        if not lic or not LICENSE_RE.match(str(lic)):
            errs.append(f"source-registry[{sid}]: new sources need a license "
                        "(SPDX id, LicenseRef-*, or proprietary-terms)")
    stale = grandfathered - {s.get("id") for s in registry.get("sources", [])}
    if stale:
        errs.append(f"provenance-baseline.json lists ids no longer in the registry: {sorted(stale)}")
    return errs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args(argv)
    up = json.loads(UPSTREAMS.read_text(encoding="utf-8"))
    reg = json.loads(REGISTRY.read_text(encoding="utf-8"))
    base = json.loads(BASELINE.read_text(encoding="utf-8"))
    errs = check(up, reg, base)
    if args.list:
        print(f"upstreams: {len(up.get('upstreams', []))}; registry sources: "
              f"{len(reg.get('sources', []))}; grandfathered: "
              f"{len(base.get('registry_ids_without_license', []))}")
    for e in errs:
        print(f"FAIL {e}")
    if not errs:
        print("provenance: ok")
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
