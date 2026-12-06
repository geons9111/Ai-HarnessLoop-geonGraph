#!/usr/bin/env python3
"""5.4 result_facts.py — Execution Unit Facts, Boundary & Required Check Integrity Checker."""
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


def check_result_facts_operational(
    repo_root: pathlib.Path,
    task_root: pathlib.Path,
    task_id: str,
    request_version: int,
    assignment_id: str,
    step_id: str,
    run_id: str,
) -> Tuple[int, List[Dict[str, Any]], str]:
    tdir = task_root / ".agents" / ".tasks" / task_id
    res_rel = f".agents/.tasks/{task_id}/runs/{run_id}/result.yml"
    res_p = tdir / "runs" / run_id / "result.yml"
    plan_p = tdir / "assignments" / assignment_id / "task-plan.yml"
    findings: List[Dict[str, Any]] = []
    checked = 0
    target_git = "90_common/devenv-ai-harness"

    if not res_p.is_file():
        findings.append({"severity": "error", "code": "MISSING_RESULT_YML", "message": f"Missing {res_rel}", "path": res_rel, "line": None})
        return checked, findings, target_git
    checked += 1
    try:
        res_doc = cv.load_yaml_strict(res_p)
        target_git = str(res_doc.get("target_git_root") or target_git)
    except Exception as exc:
        findings.append({"severity": "error", "code": "RESULT_PARSE_ERROR", "message": str(exc), "path": res_rel, "line": None})
        return checked, findings, target_git

    for m in cv.validate_result_doc(res_doc):
        findings.append({"severity": "error", "code": "RESULT_CONTRACT_INVALID", "message": m, "path": res_rel, "line": None})

    if (res_doc.get("task_id"), res_doc.get("request_version"), res_doc.get("assignment_id"), res_doc.get("step_id"), res_doc.get("run_id")) != (
        task_id, request_version, assignment_id, step_id, run_id
    ):
        findings.append({"severity": "error", "code": "RESULT_ATTRIBUTION_MISMATCH", "message": "Context IDs mismatch", "path": res_rel, "line": None})

    facts = res_doc.get("facts") or {}
    peb = res_doc.get("pre_execution_boundary") or {}
    if peb.get("enforced_without_hook") is not True:
        findings.append({"severity": "error", "code": "BOUNDARY_NOT_HOOK_INDEPENDENT", "message": "enforced_without_hook must be true", "path": res_rel, "line": None})
    if facts.get("scope_violation_detected"):
        findings.append({"severity": "error", "code": "SCOPE_VIOLATION_DETECTED", "message": "Observed scope violation in result.yml", "path": res_rel, "line": None})
    if facts.get("run_status") != "passed" or facts.get("facts_verified") is not True:
        findings.append({"severity": "error", "code": "RESULT_NOT_PASSED", "message": f"run_status={facts.get('run_status')!r}, facts_verified={facts.get('facts_verified')!r}", "path": res_rel, "line": None})

    needed_checks = {"scope_and_lint"}
    if plan_p.is_file():
        checked += 1
        pdoc = cv.load_yaml_strict(plan_p)
        st = next((s for s in pdoc.get("steps", []) if s.get("step_id") == step_id), None)
        if st:
            needed_checks |= set(st.get("verification", {}).get("checks", []))
            if res_doc.get("plan_version") != pdoc.get("plan_version"):
                findings.append({"severity": "error", "code": "RESULT_PLAN_VERSION_MISMATCH", "message": "result plan_version != task-plan", "path": res_rel, "line": None})

    schema = json.loads((repo_root / "templates" / "check.schema.json").read_text(encoding="utf-8"))
    refs = {r.get("check_name"): r for r in facts.get("check_refs", []) if isinstance(r, dict)}
    for cname in sorted(needed_checks):
        # Avoid infinite self-recursion if running result_facts itself
        if cname == "result_facts":
            continue
        ref = refs.get(cname)
        if not ref or ref.get("status") != "pass":
            findings.append({"severity": "error", "code": "MISSING_OR_FAILED_CHECK_REF", "message": f"Required check '{cname}' missing or non-pass", "path": res_rel, "line": None})
            continue
        cpath = task_root / ref["path"]
        checked += 1
        if not cpath.is_file():
            findings.append({"severity": "error", "code": "MISSING_CHECK_FILE", "message": f"Referenced check missing: {ref['path']}", "path": ref["path"], "line": None})
            continue
        cobj = json.loads(cpath.read_text(encoding="utf-8"))
        cerrs = cv.validate_check_output(cobj, schema)
        if cerrs or cobj.get("status") != "pass":
            findings.append({"severity": "error", "code": "CHECK_OUTPUT_INVALID_OR_FAILED", "message": f"{cname}: {cerrs or cobj.get('status')}", "path": ref["path"], "line": None})
    return checked, findings, target_git


def _selftest(repo_root: pathlib.Path) -> Tuple[int, List[Dict[str, Any]], str]:
    tpl = repo_root / "templates" / "result.yml"
    findings: List[Dict[str, Any]] = []
    if not tpl.is_file():
        findings.append({"severity": "error", "code": "MISSING_TEMPLATE", "message": "templates/result.yml missing", "path": "templates/result.yml", "line": None})
        return 1, findings, "90_common/devenv-ai-harness"
    doc = cv.load_yaml_strict(tpl)
    for m in cv.validate_result_doc(doc):
        findings.append({"severity": "error", "code": "TEMPLATE_INVALID", "message": m, "path": "templates/result.yml", "line": None})
    return 1, findings, "90_common/devenv-ai-harness"


if __name__ == "__main__":
    sys.exit(cc.run_checker_cli("result_facts", "result_facts", "1.0.0", check_result_facts_operational, _selftest))
