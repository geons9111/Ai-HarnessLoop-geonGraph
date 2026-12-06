#!/usr/bin/env python3
"""5.5 trace_check.py — End-to-End Artifact & JEV Traceability Checker (C9, C10)."""
from __future__ import annotations

import pathlib
import re
import sys
from typing import Any, Dict, List, Tuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import checker_common as cc  # noqa: E402
import contract_validator as cv  # noqa: E402

ASPICE_PRODUCT_ID_RE = re.compile(r"\b(?:SYS|SWE|SUP)\.[0-9]+\b|\bSYS-[A-Z0-9-]+\b")


def check_trace_operational(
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

    req_p = tdir / "task-request.yml"
    plan_p = tdir / "assignments" / assignment_id / "task-plan.yml"
    res_p = tdir / "runs" / run_id / "result.yml"
    rep_p = tdir / "task-report.yml"

    for label, p in (("task-request.yml", req_p), ("task-plan.yml", plan_p), ("result.yml", res_p)):
        if not p.is_file():
            findings.append({"severity": "error", "code": "TRACE_MISSING_ARTIFACT", "message": f"Missing {label} in trace chain", "path": str(p.relative_to(task_root).as_posix()), "line": None})
        else:
            checked += 1

    if req_p.is_file():
        req = cv.load_yaml_strict(req_p)
        target_git = str(req.get("target_git_root") or target_git)
        if not cv.TASK_ID_RE.match(str(req.get("task_id") or "")):
            findings.append({"severity": "error", "code": "INVALID_HARNESS_TASK_ID", "message": "task_id must follow HRN-YYYYMMDD-nnn", "path": f".agents/.tasks/{task_id}/task-request.yml", "line": None})
        for field_name in ("purpose",):
            val = str(req.get(field_name) or "")
            if ASPICE_PRODUCT_ID_RE.search(val):
                findings.append({"severity": "error", "code": "ASPICE_PRODUCT_ID_CONTAMINATION", "message": f"Product A-SPICE ID detected in harness {field_name}", "path": f".agents/.tasks/{task_id}/task-request.yml", "line": None})

    # Verify any JEV records on disk under runs/<run_id>/jev/*.jev.yml
    jev_dir = tdir / "runs" / run_id / "jev"
    if jev_dir.is_dir():
        for jp in sorted(jev_dir.glob("*.jev.yml")):
            checked += 1
            jrel = jp.relative_to(task_root).as_posix()
            jdoc = cv.load_yaml_strict(jp)
            for m in cv.validate_jev_doc(jdoc):
                findings.append({"severity": "error", "code": "JEV_TRACE_INVALID", "message": m, "path": jrel, "line": None})
            if (jdoc.get("task_id"), jdoc.get("request_version"), jdoc.get("assignment_id"), jdoc.get("run_id")) != (
                task_id, request_version, assignment_id, run_id
            ):
                findings.append({"severity": "error", "code": "JEV_CONTEXT_MISMATCH", "message": "JEV record context mismatch", "path": jrel, "line": None})

    # Verify task-report.yml gate3 linkage, A-SPICE non-contamination, & jev_records links
    if rep_p.is_file():
        checked += 1
        rrel = f".agents/.tasks/{task_id}/task-report.yml"
        rep = cv.load_yaml_strict(rep_p)
        for rk in ("schema_version", "task_id", "request_version", "result_set_hash", "gate3_evidence_id", "final_status", "included_runs", "jev_records"):
            if rk not in rep:
                findings.append({"severity": "error", "code": "TASK_REPORT_TRACE_INVALID", "message": f"task-report.yml missing key: {rk}", "path": rrel, "line": None})
        if rep.get("task_id") != task_id or rep.get("request_version") != request_version:
            findings.append({"severity": "error", "code": "TASK_REPORT_CONTEXT_MISMATCH", "message": "task-report.yml task_id or request_version mismatch", "path": rrel, "line": None})
        if ASPICE_PRODUCT_ID_RE.search(str(rep.get("summary") or "")):
            findings.append({"severity": "error", "code": "ASPICE_PRODUCT_ID_CONTAMINATION", "message": "Product A-SPICE ID detected in task-report summary", "path": rrel, "line": None})
        g3_id = rep.get("gate3_evidence_id")
        if g3_id:
            g3_p = tdir / "evidence" / f"gate3-{g3_id}.json"
            if not g3_p.is_file():
                findings.append({"severity": "error", "code": "TASK_REPORT_GATE3_EVIDENCE_MISSING", "message": f"Gate3 evidence file missing: gate3-{g3_id}.json", "path": rrel, "line": None})
            else:
                import json as _json
                g3_obj = _json.loads(g3_p.read_text(encoding="utf-8"))
                if g3_obj.get("result_set_hash") != rep.get("result_set_hash"):
                    findings.append({"severity": "error", "code": "TASK_REPORT_GATE3_HASH_MISMATCH", "message": "task-report result_set_hash != gate3 evidence", "path": rrel, "line": None})
        for rec in rep.get("jev_records") or []:
            va = rec.get("vote_agreement")
            if va is not None and not isinstance(va, dict):
                findings.append({"severity": "error", "code": "TASK_REPORT_JEV_VOTE_TYPE_INVALID", "message": "jev_records[].vote_agreement must be object or null", "path": rrel, "line": None})
            jpath = rec.get("jev_record_path") or rec.get("record_path")
            if jpath and not (task_root / jpath).is_file():
                findings.append({"severity": "error", "code": "JEV_RECORD_REF_MISSING", "message": f"Referenced JEV file missing: {jpath}", "path": rrel, "line": None})

    return checked, findings, target_git


def _selftest(repo_root: pathlib.Path) -> Tuple[int, List[Dict[str, Any]], str]:
    pos1 = repo_root / "tests" / "fixtures" / "pos_01_complete"
    findings: List[Dict[str, Any]] = []
    checked = 0
    if pos1.is_dir():
        checked, findings, target_git = check_trace_operational(
            repo_root, pos1, "HRN-20261206-001", 1, "ASG-01", "STEP-01", "RUN-001"
        )
        return checked, findings, target_git
    return 1, findings, "90_common/devenv-ai-harness"


if __name__ == "__main__":
    sys.exit(cc.run_checker_cli("trace_check", "trace_check", "1.0.0", check_trace_operational, _selftest))
