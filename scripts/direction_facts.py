#!/usr/bin/env python3
"""5.5 direction_facts.py — Alignment with Task Purpose, Prohibited Boundaries & Submodule Separation."""
from __future__ import annotations

import pathlib
import sys
from typing import Any, Dict, List, Tuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import boundary_runner as br  # noqa: E402
import checker_common as cc  # noqa: E402
import contract_validator as cv  # noqa: E402

FORBIDDEN_PRODUCT_PREFIXES = ("00_", "10_", "20_", "30_", "40_", "50_", "60_", "70_", "80_")
APPROVED_INSTALL_ROOTS = (".github/agents", ".github/hooks", ".github/skills", ".agents", "AGENTS.md")


def _strip_dot_slash(p: str) -> str:
    s = str(p).replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s


def _is_product_root_allowed_path(norm_path: str, approved_scopes: set[str]) -> bool:
    s = _strip_dot_slash(norm_path)
    if s in approved_scopes:
        return True
    if s.startswith("90_common/devenv-ai-harness"):
        return True
    return any(s == r or s.startswith(r + "/") for r in APPROVED_INSTALL_ROOTS)


def check_direction_operational(
    repo_root: pathlib.Path,
    task_root: pathlib.Path,
    task_id: str,
    request_version: int,
    assignment_id: str,
    step_id: str,
    run_id: str,
) -> Tuple[int, List[Dict[str, Any]], str]:
    tdir = task_root / ".agents" / ".tasks" / task_id
    req_rel = f".agents/.tasks/{task_id}/task-request.yml"
    req_p = tdir / "task-request.yml"
    res_p = tdir / "runs" / run_id / "result.yml"
    findings: List[Dict[str, Any]] = []
    checked = 0
    target_git = "90_common/devenv-ai-harness"

    if not req_p.is_file():
        findings.append({"severity": "error", "code": "MISSING_TASK_REQUEST", "message": "task-request.yml missing", "path": req_rel, "line": None})
        return checked, findings, target_git
    checked += 1
    try:
        req = cv.load_yaml_strict(req_p)
    except Exception as exc:
        findings.append({"severity": "error", "code": "TASK_REQUEST_PARSE_ERROR", "message": str(exc), "path": req_rel, "line": None})
        return checked, findings, target_git

    target_git = str(req.get("target_git_root") or target_git)
    if req.get("task_id") != task_id or req.get("request_version") != request_version:
        findings.append({"severity": "error", "code": "DIRECTION_CONTEXT_MISMATCH", "message": "task-request.yml task_id or request_version mismatch", "path": req_rel, "line": None})

    req_kind = str(req.get("target_repo_kind") or "harness_submodule")
    approved_scopes = {
        str(ap.get("approved_scope")).replace("\\", "/")
        for ap in (req.get("required_approvals") or [])
        if isinstance(ap, dict) and ap.get("status") == "approved" and ap.get("approved_scope")
    }

    for ws in (req.get("write_scope") or []):
        s = _strip_dot_slash(str(ws))
        if s.startswith(FORBIDDEN_PRODUCT_PREFIXES) and s not in approved_scopes:
            findings.append({"severity": "error", "code": "PRODUCT_DIR_WRITE_SCOPE_VIOLATION", "message": f"Request write_scope targets product path {s!r} without approval", "path": req_rel, "line": None})
        elif req_kind == "product_root" and not _is_product_root_allowed_path(s, approved_scopes):
            findings.append({"severity": "error", "code": "UNAPPROVED_PRODUCT_ROOT_SCOPE", "message": f"product_root write_scope {s!r} exceeds approved install points", "path": req_rel, "line": None})

    if res_p.is_file():
        checked += 1
        res_rel = f".agents/.tasks/{task_id}/runs/{run_id}/result.yml"
        try:
            res = cv.load_yaml_strict(res_p)
        except Exception as exc:
            findings.append({"severity": "error", "code": "RESULT_PARSE_ERROR", "message": str(exc), "path": res_rel, "line": None})
            return checked, findings, target_git
        for cf in (res.get("facts") or {}).get("changed_files") or []:
            c_norm = _strip_dot_slash(str(cf))
            if c_norm.startswith(FORBIDDEN_PRODUCT_PREFIXES) and c_norm not in approved_scopes:
                findings.append({"severity": "error", "code": "PRODUCT_DRIFT_DETECTED", "message": f"Changed file {c_norm!r} drifts into product directory", "path": c_norm, "line": None})
            elif req_kind == "product_root" and not _is_product_root_allowed_path(c_norm, approved_scopes):
                findings.append({"severity": "error", "code": "UNAPPROVED_PRODUCT_ROOT_DRIFT", "message": f"Changed file {c_norm!r} outside approved product install points", "path": c_norm, "line": None})
            if not br._pattern_matches(c_norm, list(req.get("write_scope") or [])):
                findings.append({"severity": "error", "code": "DIRECTION_OUT_OF_REQUEST_SCOPE", "message": f"Changed file {c_norm!r} outside request write_scope", "path": c_norm, "line": None})
    return checked, findings, target_git


if __name__ == "__main__":
    sys.exit(cc.run_checker_cli("direction_facts", "direction_facts", "1.0.0", check_direction_operational))
