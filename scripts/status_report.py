#!/usr/bin/env python3
"""5.5 status_report.py — PMO Status, Board Consistency, Events & JEV Summary Checker."""
from __future__ import annotations

import json
import pathlib
import sys
from typing import Any, Dict, List, Tuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import checker_common as cc  # noqa: E402
import contract_validator as cv  # noqa: E402


def check_status_report_operational(
    repo_root: pathlib.Path,
    task_root: pathlib.Path,
    task_id: str,
    request_version: int,
    assignment_id: str,
    step_id: str,
    run_id: str,
) -> Tuple[int, List[Dict[str, Any]], str]:
    tdir = task_root / ".agents" / ".tasks" / task_id
    findings: List[Dict[str, Any]] = []
    checked = 0
    target_git = "90_common/devenv-ai-harness"

    st_rel = f".agents/.tasks/{task_id}/status.yml"
    b_rel = f".agents/.tasks/{task_id}/assignments/{assignment_id}/board.yml"
    st_p = tdir / "status.yml"
    b_p = tdir / "assignments" / assignment_id / "board.yml"
    ev_p = tdir / "events.jsonl"

    if not st_p.is_file():
        findings.append({"severity": "error", "code": "MISSING_STATUS_YML", "message": "status.yml missing", "path": st_rel, "line": None})
        return checked, findings, target_git
    checked += 1
    try:
        st = cv.load_yaml_strict(st_p)
    except Exception as exc:
        findings.append({"severity": "error", "code": "STATUS_PARSE_ERROR", "message": str(exc), "path": st_rel, "line": None})
        return checked, findings, target_git

    if st.get("task_status") not in cv.TASK_STATUSES:
        findings.append({"severity": "error", "code": "INVALID_TASK_STATUS", "message": f"Invalid task_status: {st.get('task_status')!r}", "path": st_rel, "line": None})
    if st.get("task_id") != task_id or st.get("request_version") != request_version:
        findings.append({"severity": "error", "code": "STATUS_CONTEXT_MISMATCH", "message": "status.yml task_id or request_version mismatch", "path": st_rel, "line": None})

    if b_p.is_file():
        checked += 1
        try:
            bdoc = cv.load_yaml_strict(b_p)
            for m in cv.validate_board_doc(bdoc):
                findings.append({"severity": "error", "code": "BOARD_INVALID", "message": m, "path": b_rel, "line": None})
            if (bdoc.get("task_id"), bdoc.get("request_version"), bdoc.get("assignment_id")) != (task_id, request_version, assignment_id):
                findings.append({"severity": "error", "code": "BOARD_CONTEXT_MISMATCH", "message": "board.yml task_id/request_version/assignment_id mismatch", "path": b_rel, "line": None})
        except Exception as exc:
            findings.append({"severity": "error", "code": "BOARD_PARSE_ERROR", "message": str(exc), "path": b_rel, "line": None})

    if ev_p.is_file():
        checked += 1
        prev_seq = 0
        for idx, line in enumerate(ev_p.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
                if int(ev.get("seq", 0)) <= prev_seq:
                    findings.append({"severity": "error", "code": "NON_MONOTONIC_EVENT_SEQ", "message": f"events.jsonl seq did not increase at line {idx}", "path": f".agents/.tasks/{task_id}/events.jsonl", "line": idx})
                prev_seq = int(ev.get("seq", 0))
            except Exception as exc:
                findings.append({"severity": "error", "code": "INVALID_EVENT_JSONL", "message": str(exc), "path": f".agents/.tasks/{task_id}/events.jsonl", "line": idx})
    return checked, findings, target_git


def _selftest(repo_root: pathlib.Path) -> Tuple[int, List[Dict[str, Any]], str]:
    tpl = repo_root / "templates" / "board.yml"
    findings: List[Dict[str, Any]] = []
    if tpl.is_file():
        for m in cv.validate_board_doc(cv.load_yaml_strict(tpl)):
            findings.append({"severity": "error", "code": "TEMPLATE_BOARD_INVALID", "message": m, "path": "templates/board.yml", "line": None})
    return 1, findings, "90_common/devenv-ai-harness"


if __name__ == "__main__":
    sys.exit(cc.run_checker_cli("status_report", "status_report", "1.0.0", check_status_report_operational, _selftest))
