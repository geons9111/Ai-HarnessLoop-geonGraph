#!/usr/bin/env python3
"""Shared CLI & check.schema.json output helper for GCU3 Stage-5 unified checkers (5.3–5.5)."""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import adapter_loader as al  # noqa: E402
import contract_validator as cv  # noqa: E402


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_check_doc(
    *,
    tool_id: str,
    check_name: str,
    tool_version: str,
    selftest: bool,
    task_id: str,
    request_version: int,
    assignment_id: str,
    step_id: str,
    run_id: str,
    target_git_root: str,
    checked_files: int,
    duration_ms: int,
    findings: List[Dict[str, Any]],
    summary_ok: str,
    summary_fail: str,
) -> Tuple[int, Dict[str, Any]]:
    has_err = any(f.get("severity") == "error" for f in findings)
    status = "fail" if has_err else "pass"
    out = {
        "schema_version": "1.0",
        "check_id": f"{'SELFTEST' if selftest else 'CHK'}-{tool_id.upper()}-{int(time.time())}",
        "check_name": check_name,
        "tool_id": tool_id,
        "tool_version": tool_version,
        "task_id": cv.SELFTEST_SENTINEL_TASK_ID if selftest else task_id,
        "request_version": 1 if selftest else int(request_version),
        "assignment_id": "ASG-00" if selftest else assignment_id,
        "step_id": "STEP-00" if selftest else step_id,
        "run_id": "RUN-000" if selftest else run_id,
        "target_git_root": target_git_root,
        "executed_at": utc_now(),
        "status": status,
        "required": (False if selftest else True),
        "summary": summary_ok if status == "pass" else summary_fail,
        "metrics": {
            "duration_ms": max(0, int(duration_ms)),
            "checked_files": max(0, int(checked_files)),
            "errors": sum(1 for f in findings if f.get("severity") == "error"),
            "warnings": sum(1 for f in findings if f.get("severity") == "warning"),
        },
        "findings": findings,
    }
    return (0 if status == "pass" else 1), out


def run_checker_cli(
    tool_id: str,
    check_name: str,
    tool_version: str,
    op_fn: Callable[[pathlib.Path, pathlib.Path, str, int, str, str, str], Tuple[int, List[Dict[str, Any]], str]],
    selftest_fn: Optional[Callable[[pathlib.Path], Tuple[int, List[Dict[str, Any]], str]]] = None,
    argv: Optional[List[str]] = None,
) -> int:
    parser = argparse.ArgumentParser(description=f"GCU3 Unified Checker: {tool_id}")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--selftest", action="store_true")
    mode.add_argument("--operational", action="store_true")
    parser.add_argument("--repo-root", default=str(SCRIPT_DIR.parent))
    parser.add_argument("--task-root", default=None)
    parser.add_argument("--task-id", default=None)
    parser.add_argument("--request-version", type=int, default=1)
    parser.add_argument("--assignment-id", default=None)
    parser.add_argument("--step-id", default="STEP-01")
    parser.add_argument("--run-id", default="RUN-001")
    parser.add_argument("--target-git-root", default=None)
    args = parser.parse_args(argv)

    repo_root = pathlib.Path(args.repo_root).resolve()
    t0 = time.monotonic()

    if args.selftest:
        if selftest_fn is not None:
            checked, findings, target_git = selftest_fn(repo_root)
        else:
            # Verify canonical schema exists cleanly for default selftest
            chk_schema = repo_root / "templates" / "check.schema.json"
            findings = []
            checked = 1
            if not chk_schema.is_file():
                findings.append({"severity": "error", "code": "MISSING_SCHEMA", "message": "templates/check.schema.json missing", "path": "templates/check.schema.json", "line": None})
            target_git = args.target_git_root or str(al.load_adapter(repo_root).get("harness_rel") or ".")
        rc, doc = make_check_doc(
            tool_id=tool_id,
            check_name=check_name,
            tool_version=tool_version,
            selftest=True,
            task_id=cv.SELFTEST_SENTINEL_TASK_ID,
            request_version=1,
            assignment_id="ASG-00",
            step_id="STEP-00",
            run_id="RUN-000",
            target_git_root=target_git,
            checked_files=checked,
            duration_ms=int((time.monotonic() - t0) * 1000),
            findings=findings,
            summary_ok=f"{tool_id} passed [selftest (non-operational sentinel context)]",
            summary_fail=f"{tool_id} failed [selftest]",
        )
        print(json.dumps(doc, indent=2, ensure_ascii=False))
        return rc

    if not args.task_root or not args.task_id or not args.assignment_id:
        parser.error("--operational requires --task-root, --task-id, and --assignment-id")
    task_root = pathlib.Path(args.task_root).resolve()
    checked, findings, target_git = op_fn(
        repo_root, task_root, args.task_id, args.request_version, args.assignment_id, args.step_id, args.run_id
    )
    if args.target_git_root and target_git != args.target_git_root:
        findings.append({
            "severity": "error",
            "code": "TARGET_GIT_ROOT_MISMATCH",
            "message": f"Task target_git_root '{target_git}' does not match runner-pinned '{args.target_git_root}'",
            "path": f".agents/.tasks/{args.task_id}/task-request.yml",
            "line": None,
        })
        target_git = args.target_git_root
    rc, doc = make_check_doc(
        tool_id=tool_id,
        check_name=check_name,
        tool_version=tool_version,
        selftest=False,
        task_id=args.task_id,
        request_version=args.request_version,
        assignment_id=args.assignment_id,
        step_id=args.step_id,
        run_id=args.run_id,
        target_git_root=target_git,
        checked_files=checked,
        duration_ms=int((time.monotonic() - t0) * 1000),
        findings=findings,
        summary_ok=f"{tool_id} passed ({args.task_id}/{args.assignment_id}/{args.run_id})",
        summary_fail=f"{tool_id} failed ({sum(1 for f in findings if f.get('severity')=='error')} errors)",
    )
    print(json.dumps(doc, indent=2, ensure_ascii=False))
    return rc
