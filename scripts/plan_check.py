#!/usr/bin/env python3
"""5.3 plan_check.py — Specialized Task Plan Contract, Tool Pin, DAG, Scope & Model Checker."""
from __future__ import annotations

import pathlib
import sys
from typing import Any, Dict, List, Set, Tuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import boundary_runner as br  # noqa: E402
import checker_common as cc  # noqa: E402
import contract_validator as cv  # noqa: E402


def check_plan_operational(
    repo_root: pathlib.Path,
    task_root: pathlib.Path,
    task_id: str,
    request_version: int,
    assignment_id: str,
    step_id: str,
    run_id: str,
) -> Tuple[int, List[Dict[str, Any]], str]:
    tdir = task_root / ".agents" / ".tasks" / task_id
    req_p = tdir / "task-request.yml"
    plan_p = tdir / "assignments" / assignment_id / "task-plan.yml"
    findings: List[Dict[str, Any]] = []
    checked = 0
    target_git = "90_common/devenv-ai-harness"

    req_doc: Dict[str, Any] = {}
    if not req_p.is_file():
        findings.append({"severity": "error", "code": "MISSING_TASK_REQUEST", "message": "task-request.yml missing", "path": f".agents/.tasks/{task_id}/task-request.yml", "line": None})
        return checked, findings, target_git
    checked += 1
    try:
        req_doc = cv.load_yaml_strict(req_p)
        target_git = str(req_doc.get("target_git_root") or target_git)
        for msg in cv.validate_task_request(req_doc):
            findings.append({"severity": "error", "code": "TASK_REQUEST_INVALID", "message": msg, "path": f".agents/.tasks/{task_id}/task-request.yml", "line": None})
    except Exception as exc:
        findings.append({"severity": "error", "code": "TASK_REQUEST_PARSE_ERROR", "message": str(exc), "path": f".agents/.tasks/{task_id}/task-request.yml", "line": None})
        return checked, findings, target_git

    if not plan_p.is_file():
        findings.append({"severity": "error", "code": "MISSING_TASK_PLAN", "message": "task-plan.yml missing", "path": f".agents/.tasks/{task_id}/assignments/{assignment_id}/task-plan.yml", "line": None})
        return checked, findings, target_git
    checked += 1
    plan_rel = f".agents/.tasks/{task_id}/assignments/{assignment_id}/task-plan.yml"
    try:
        plan_doc = cv.load_yaml_strict(plan_p)
    except Exception as exc:
        findings.append({"severity": "error", "code": "TASK_PLAN_PARSE_ERROR", "message": str(exc), "path": plan_rel, "line": None})
        return checked, findings, target_git

    for msg in cv.validate_task_plan(plan_doc):
        findings.append({"severity": "error", "code": "TASK_PLAN_CONTRACT_ERROR", "message": msg, "path": plan_rel, "line": None})

    if (plan_doc.get("task_id"), plan_doc.get("request_version"), plan_doc.get("assignment_id")) != (task_id, request_version, assignment_id):
        findings.append({"severity": "error", "code": "PLAN_CONTEXT_MISMATCH", "message": "task_id/request_version/assignment_id mismatch", "path": plan_rel, "line": None})

    asg = next((a for a in req_doc.get("assignments", []) if a.get("assignment_id") == assignment_id), None)
    if asg is None:
        findings.append({"severity": "error", "code": "ASSIGNMENT_NOT_IN_REQUEST", "message": f"assignment {assignment_id} not found", "path": plan_rel, "line": None})
        return checked, findings, target_git

    req_scopes = list(req_doc.get("write_scope") or [])
    asg_scopes = list(asg.get("write_scope") or req_scopes)
    steps = plan_doc.get("steps") or []
    step_ids = {s.get("step_id") for s in steps if isinstance(s, dict)}
    deps: Dict[str, List[str]] = {}

    for s in steps:
        sid = str(s.get("step_id") or "")
        deps[sid] = list(s.get("depends_on") or [])
        for dep in deps[sid]:
            if dep not in step_ids:
                findings.append({"severity": "error", "code": "MISSING_STEP_DEPENDENCY", "message": f"{sid} depends_on unknown step {dep}", "path": plan_rel, "line": None})
        for sp in (s.get("write_scope") or []):
            if not br._scope_within_outer(sp, asg_scopes) or not br._scope_within_outer(sp, req_scopes):
                findings.append({"severity": "error", "code": "PLAN_SCOPE_EXCEEDS_REQUEST", "message": f"{sid} write_scope {sp!r} exceeds outer request/assignment scope", "path": plan_rel, "line": None})
        ok_t, msg_t, _ = br._verify_pinned_tools(repo_root, s)
        if not ok_t:
            findings.append({"severity": "error", "code": "PLAN_TOOL_PIN_INVALID", "message": f"{sid}: {msg_t}", "path": plan_rel, "line": None})

    # Detect cycles in step DAG
    visiting: Set[str] = set()
    visited: Set[str] = set()

    def _has_cycle(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        for nxt in deps.get(node, []):
            if nxt in step_ids and _has_cycle(nxt):
                return True
        visiting.remove(node)
        visited.add(node)
        return False

    for sid in step_ids:
        if _has_cycle(str(sid)):
            findings.append({"severity": "error", "code": "STEP_DEPENDENCY_CYCLE", "message": f"Cycle detected involving {sid}", "path": plan_rel, "line": None})
            break

    return checked, findings, target_git


def _selftest(repo_root: pathlib.Path) -> Tuple[int, List[Dict[str, Any]], str]:
    tpl = repo_root / "templates" / "task-plan.yml"
    findings: List[Dict[str, Any]] = []
    if not tpl.is_file():
        findings.append({"severity": "error", "code": "MISSING_TEMPLATE", "message": "templates/task-plan.yml missing", "path": "templates/task-plan.yml", "line": None})
        return 1, findings, "90_common/devenv-ai-harness"
    doc = cv.load_yaml_strict(tpl)
    for m in cv.validate_task_plan(doc):
        findings.append({"severity": "error", "code": "TEMPLATE_INVALID", "message": m, "path": "templates/task-plan.yml", "line": None})
    return 1, findings, "90_common/devenv-ai-harness"


if __name__ == "__main__":
    sys.exit(cc.run_checker_cli("plan_check", "plan_check", "1.0.0", check_plan_operational, _selftest))
