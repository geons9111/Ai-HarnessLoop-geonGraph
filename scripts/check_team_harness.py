#!/usr/bin/env python3
"""GCU3 Harness Diagnostics (5.2 check_team_harness.py, v4.1 new spec, Step 3 v2).

Fixes SOL-S3-03 and self-test/operational context separation:
- Verifies Skill requires_tools[].version_pin against registered manifest version & approved vendor_version
- Separates --selftest sentinel output (HRN-00000000-000, required=false) from operational task-bound context
- Outputs templates/check.schema.json-compliant JSON
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import adapter_loader as al  # noqa: E402
import contract_validator as cv  # noqa: E402


def parse_skill_requires_tools(skill_md_path: pathlib.Path) -> List[Tuple[str, Optional[str]]]:
    """Extract (tool_id, version_pin) tuples from SKILL.md YAML frontmatter (SOL-S3-03)."""
    text = skill_md_path.read_text(encoding="utf-8")
    tools: List[Tuple[str, Optional[str]]] = []
    fm = re.match(r"^---\r?\n(.*?)\r?\n---", text, flags=re.S)
    if fm:
        data = cv.yaml.load(fm.group(1), Loader=cv.UniqueKeyLoader)
        if isinstance(data, dict) and isinstance(data.get("requires_tools"), list):
            for item in data["requires_tools"]:
                if isinstance(item, str):
                    tools.append((item, None))
                elif isinstance(item, dict) and isinstance(item.get("tool_id"), str):
                    vpin = item.get("version_pin")
                    tools.append((item["tool_id"], str(vpin) if vpin is not None else None))
    return tools


def run_diagnostics(
    repo_root: pathlib.Path,
    *,
    selftest_mode: bool = True,
    task_root: Optional[pathlib.Path] = None,
    task_id: str = cv.SELFTEST_SENTINEL_TASK_ID,
    request_version: int = 1,
    assignment_id: str = "ASG-00",
    step_id: str = "STEP-00",
    run_id: str = "RUN-000",
    target_git_root: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    t0 = time.monotonic()
    findings: List[Dict[str, Any]] = []
    checked_files = 0

    for rel in ("README.md", "docs/harness-requirements.md", "docs/tool-index.md", "templates/check.schema.json", "templates/tool-input.schema.json"):
        p = repo_root / rel
        checked_files += 1
        if not p.is_file():
            findings.append({"severity": "error", "code": "MISSING_CANONICAL_FILE", "message": f"Required file missing: {rel}", "path": rel, "line": None})

    tool_index_text = (repo_root / "docs/tool-index.md").read_text(encoding="utf-8") if (repo_root / "docs/tool-index.md").is_file() else ""

    manifests_dir = repo_root / "tools" / "manifests"
    registered_tools: Dict[str, Dict[str, Any]] = {}
    if not manifests_dir.is_dir():
        findings.append({"severity": "error", "code": "MISSING_MANIFEST_DIR", "message": "tools/manifests directory missing", "path": "tools/manifests", "line": None})
    else:
        for mf in sorted(manifests_dir.glob("*.manifest.yml")):
            checked_files += 1
            rel = mf.relative_to(repo_root).as_posix()
            try:
                doc = cv.load_yaml_strict(mf)
            except Exception as exc:
                findings.append({"severity": "error", "code": "MANIFEST_PARSE_ERROR", "message": str(exc), "path": rel, "line": None})
                continue

            for msg in cv.validate_tool_manifest(doc, repo_root=repo_root, enforce_real_hash=True):
                findings.append({"severity": "error", "code": "MANIFEST_CONTRACT_ERROR", "message": msg, "path": rel, "line": None})

            tid = doc.get("tool_id", "")
            if tid and tid not in tool_index_text:
                findings.append({"severity": "error", "code": "TOOL_NOT_IN_INDEX", "message": f"tool_id '{tid}' missing from docs/tool-index.md", "path": rel, "line": None})

            src = doc.get("source", {})
            appr = doc.get("approval", {})
            op = appr.get("operational_registration_approval", {})
            vpath_str = src.get("vendor_path", "")
            local_rel = vpath_str.replace("90_common/devenv-ai-harness/", "", 1)
            vfile = repo_root / local_rel
            if not vfile.is_file():
                findings.append({"severity": "error", "code": "VENDOR_FILE_MISSING", "message": f"vendor file missing: {local_rel}", "path": rel, "line": None})
            else:
                actual_sha = cv.file_raw_sha256(vfile)
                if actual_sha != src.get("sha256") or actual_sha != op.get("vendor_sha256"):
                    findings.append({"severity": "error", "code": "VENDOR_HASH_MISMATCH", "message": f"SHA-256 mismatch for {tid}: actual={actual_sha}", "path": rel, "line": None})
                if src.get("vendor_path") != op.get("vendor_path"):
                    findings.append({"severity": "error", "code": "VENDOR_PATH_MISMATCH", "message": f"source.vendor_path != approval.vendor_path for {tid}", "path": rel, "line": None})
                if doc.get("version") != op.get("vendor_version"):
                    findings.append({"severity": "error", "code": "VENDOR_VERSION_MISMATCH", "message": f"version != approval.vendor_version for {tid}", "path": rel, "line": None})

            if appr.get("status") == "registered" and op.get("approved") is True:
                registered_tools[tid] = doc

    skills_dir = repo_root / "skills"
    if not skills_dir.is_dir():
        findings.append({"severity": "error", "code": "MISSING_SKILLS_DIR", "message": "skills directory missing", "path": "skills", "line": None})
    else:
        skill_files = sorted(skills_dir.glob("*/SKILL.md"))
        if not skill_files:
            findings.append({"severity": "error", "code": "NO_SKILLS_FOUND", "message": "No skills/*/SKILL.md found", "path": "skills", "line": None})
        for sf in skill_files:
            checked_files += 1
            rel = sf.relative_to(repo_root).as_posix()
            req_tools = parse_skill_requires_tools(sf)
            if not req_tools:
                findings.append({"severity": "warning", "code": "SKILL_NO_REQUIRES_TOOLS", "message": "Skill declares no requires_tools", "path": rel, "line": None})
            for rt_id, rt_ver in req_tools:
                if rt_id not in registered_tools:
                    findings.append({"severity": "error", "code": "UNREGISTERED_SKILL_TOOL", "message": f"Skill requires unregistered tool: {rt_id}", "path": rel, "line": None})
                    continue
                reg_doc = registered_tools[rt_id]
                reg_ver = reg_doc.get("version")
                op_ver = reg_doc.get("approval", {}).get("operational_registration_approval", {}).get("vendor_version")
                if not rt_ver:
                    findings.append({"severity": "error", "code": "SKILL_TOOL_VERSION_MISSING", "message": f"Skill missing version_pin for tool: {rt_id}", "path": rel, "line": None})
                elif rt_ver != reg_ver or rt_ver != op_ver:
                    findings.append({
                        "severity": "error",
                        "code": "SKILL_TOOL_VERSION_MISMATCH",
                        "message": f"Skill requires {rt_id}@{rt_ver}, but registered version is {reg_ver} (approved={op_ver})",
                        "path": rel,
                        "line": None,
                    })

    # 4. In operational mode, verify actual task files exist and match context under task_root (SOL-S3-03)
    if not selftest_mode:
        if not target_git_root or not isinstance(target_git_root, str) or not target_git_root.strip():
            findings.append({"severity": "error", "code": "MISSING_TARGET_GIT_ROOT", "message": "Operational mode requires --target-git-root", "path": None, "line": None})
        if task_root is None:
            findings.append({"severity": "error", "code": "MISSING_TASK_ROOT", "message": "Operational mode requires --task-root", "path": None, "line": None})
        else:
            troot = task_root / ".agents" / ".tasks" / task_id
            req_p = troot / "task-request.yml"
            plan_p = troot / "assignments" / assignment_id / "task-plan.yml"
            res_p = troot / "runs" / run_id / "result.yml"
            checked_files += 2
            if not req_p.is_file():
                findings.append({"severity": "error", "code": "MISSING_TASK_REQUEST", "message": f"Actual task-request.yml missing under {task_root}", "path": f".agents/.tasks/{task_id}/task-request.yml", "line": None})
            else:
                try:
                    req_d = cv.load_yaml_strict(req_p)
                    if req_d.get("task_id") != task_id or req_d.get("request_version") != request_version:
                        findings.append({"severity": "error", "code": "TASK_REQUEST_CONTEXT_MISMATCH", "message": "Actual task-request.yml context mismatch", "path": f".agents/.tasks/{task_id}/task-request.yml", "line": None})
                    if target_git_root and req_d.get("target_git_root") != target_git_root:
                        findings.append({"severity": "error", "code": "TASK_REQUEST_TARGET_GIT_ROOT_MISMATCH", "message": f"task-request.yml target_git_root '{req_d.get('target_git_root')}' != '{target_git_root}'", "path": f".agents/.tasks/{task_id}/task-request.yml", "line": None})
                except Exception as exc:
                    findings.append({"severity": "error", "code": "TASK_REQUEST_PARSE_ERROR", "message": str(exc), "path": f".agents/.tasks/{task_id}/task-request.yml", "line": None})
            if not plan_p.is_file():
                findings.append({"severity": "error", "code": "MISSING_TASK_PLAN", "message": f"Actual task-plan.yml missing under {task_root}", "path": f".agents/.tasks/{task_id}/assignments/{assignment_id}/task-plan.yml", "line": None})
            else:
                try:
                    plan_d = cv.load_yaml_strict(plan_p)
                    if (plan_d.get("task_id"), plan_d.get("request_version"), plan_d.get("assignment_id")) != (task_id, request_version, assignment_id):
                        findings.append({"severity": "error", "code": "TASK_PLAN_CONTEXT_MISMATCH", "message": "Actual task-plan.yml context mismatch", "path": f".agents/.tasks/{task_id}/assignments/{assignment_id}/task-plan.yml", "line": None})
                except Exception as exc:
                    findings.append({"severity": "error", "code": "TASK_PLAN_PARSE_ERROR", "message": str(exc), "path": f".agents/.tasks/{task_id}/assignments/{assignment_id}/task-plan.yml", "line": None})
            if res_p.is_file() and target_git_root:
                checked_files += 1
                try:
                    res_d = cv.load_yaml_strict(res_p)
                    if res_d.get("target_git_root") != target_git_root:
                        findings.append({"severity": "error", "code": "RUN_RESULT_TARGET_GIT_ROOT_MISMATCH", "message": f"result.yml target_git_root '{res_d.get('target_git_root')}' != '{target_git_root}'", "path": f".agents/.tasks/{task_id}/runs/{run_id}/result.yml", "line": None})
                except Exception as exc:
                    findings.append({"severity": "error", "code": "RUN_RESULT_PARSE_ERROR", "message": str(exc), "path": f".agents/.tasks/{task_id}/runs/{run_id}/result.yml", "line": None})

    dur = max(0, int((time.monotonic() - t0) * 1000))
    has_err = any(f["severity"] == "error" for f in findings)
    status = "fail" if has_err else "pass"
    mode_tag = "selftest (non-operational sentinel context)" if selftest_mode else f"operational ({task_id}/{run_id})"
    summary = (
        f"check_team_harness passed [{mode_tag}] ({len(registered_tools)} registered tools, {checked_files} files checked)"
        if status == "pass"
        else f"check_team_harness failed [{mode_tag}] ({sum(1 for f in findings if f['severity']=='error')} errors)"
    )
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    prefix = "SELFTEST-HARNESS" if selftest_mode else "CHK-HARNESS"
    effective_tgr = target_git_root if not selftest_mode and target_git_root else (target_git_root or str(al.load_adapter(repo_root).get("harness_rel") or "."))
    out = {
        "schema_version": "1.0",
        "check_id": f"{prefix}-{int(time.time())}",
        "check_name": "check_team_harness",
        "tool_id": "check_team_harness",
        "tool_version": "1.0.0",
        "task_id": cv.SELFTEST_SENTINEL_TASK_ID if selftest_mode else task_id,
        "request_version": 1 if selftest_mode else request_version,
        "assignment_id": "ASG-00" if selftest_mode else assignment_id,
        "step_id": "STEP-00" if selftest_mode else step_id,
        "run_id": "RUN-000" if selftest_mode else run_id,
        "target_git_root": effective_tgr or ".",
        "executed_at": now,
        "status": status,
        "required": False if selftest_mode else True,
        "summary": summary,
        "metrics": {
            "duration_ms": dur,
            "checked_files": checked_files,
            "errors": sum(1 for f in findings if f["severity"] == "error"),
            "warnings": sum(1 for f in findings if f["severity"] == "warning"),
        },
        "findings": findings,
    }
    return (0 if status == "pass" else 1), out


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="GCU3 AI Harness diagnostics (5.2)")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--selftest", action="store_true", help="Run isolated selftest (sentinel context)")
    mode.add_argument("--operational", action="store_true", help="Run bound to operational task context")
    parser.add_argument("--repo-root", default=str(pathlib.Path(__file__).resolve().parent.parent))
    parser.add_argument("--task-root", default=None, help="Root containing actual .agents/.tasks/<task_id>/ (required for --operational)")
    parser.add_argument("--task-id", default=None)
    parser.add_argument("--request-version", type=int, default=1)
    parser.add_argument("--assignment-id", default=None)
    parser.add_argument("--step-id", default=None)
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--target-git-root", default=None)
    args = parser.parse_args(argv)

    repo_root = pathlib.Path(args.repo_root).resolve()
    if args.selftest:
        code, out = run_diagnostics(repo_root, selftest_mode=True, target_git_root=args.target_git_root)
    else:
        if not all([args.task_root, args.task_id, args.assignment_id, args.step_id, args.run_id, args.target_git_root]):
            parser.error("--operational requires --task-root, --task-id, --assignment-id, --step-id, --run-id, and --target-git-root")
        code, out = run_diagnostics(
            repo_root,
            selftest_mode=False,
            task_root=pathlib.Path(args.task_root).resolve(),
            task_id=args.task_id,
            request_version=args.request_version,
            assignment_id=args.assignment_id,
            step_id=args.step_id,
            run_id=args.run_id,
            target_git_root=args.target_git_root,
        )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
