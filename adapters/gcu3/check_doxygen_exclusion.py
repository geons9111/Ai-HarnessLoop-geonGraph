#!/usr/bin/env python3
"""10.3 check_doxygen_exclusion.py — GCU3 Adapter: Verify Product Doxygen Output & Traceability Exclusion (C10 / HRN-REQ-002).

Scans generated Doxygen HTML/XML portal directories for any accidental leakage of
harness IDs (`HRN-REQ-nnn`, `HRN-YYYYMMDD-nnn`), `devenv-ai-harness` paths, or harness artifacts.
Also optionally inspects Doxyfile `EXCLUDE` / `EXCLUDE_PATTERNS` if passed.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

LEAK_PATTERNS = [
    ("HRN_REQ_ID_LEAK", re.compile(r"\bHRN-REQ-[0-9]{3}\b")),
    ("HRN_TASK_ID_LEAK", re.compile(r"\bHRN-[0-9]{8}-[0-9]{3}\b")),
    ("HARNESS_PATH_LEAK", re.compile(r"devenv-ai-harness")),
]

TEXT_EXTENSIONS = {".html", ".htm", ".xml", ".md", ".txt", ".json", ".js", ".search"}


def scan_doxygen_portal(
    portal_root: pathlib.Path,
    *,
    doxyfile_path: Optional[pathlib.Path] = None,
) -> Tuple[bool, Dict[str, Any]]:
    portal_root = portal_root.resolve()
    if not portal_root.is_dir():
        return False, {"ok": False, "error": f"Portal directory not found: {portal_root}", "leaks": []}

    leaks: List[Dict[str, Any]] = []
    scanned_files = 0
    for p in portal_root.rglob("*"):
        if not p.is_file():
            continue
        if p.suffix.lower() not in TEXT_EXTENSIONS:
            continue
        scanned_files += 1
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rel = p.relative_to(portal_root).as_posix()
        for code, rx in LEAK_PATTERNS:
            m = rx.search(text)
            if m:
                leaks.append({"code": code, "match": m.group(0), "file": rel})

    doxy_excludes_harness: Optional[bool] = None
    if doxyfile_path is not None and doxyfile_path.is_file():
        dtext = doxyfile_path.read_text(encoding="utf-8", errors="ignore")
        doxy_excludes_harness = ("devenv-ai-harness" in dtext) or ("90_common/devenv-ai-harness" in dtext)

    ok = len(leaks) == 0
    return ok, {
        "ok": ok,
        "portal_root": str(portal_root),
        "scanned_files": scanned_files,
        "leak_count": len(leaks),
        "leaks": leaks[:50],
        "doxyfile_explicitly_excludes_harness": doxy_excludes_harness,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="GCU3 Adapter: Verify Doxygen portal excludes AI harness content (10.3)")
    parser.add_argument("--portal-root", required=True)
    parser.add_argument("--doxyfile", default=None)
    args = parser.parse_args(argv)

    ok, rep = scan_doxygen_portal(
        pathlib.Path(args.portal_root),
        doxyfile_path=pathlib.Path(args.doxyfile) if args.doxyfile else None,
    )
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
