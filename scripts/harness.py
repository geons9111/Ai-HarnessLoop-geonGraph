#!/usr/bin/env python3
"""harness CLI — Generic AI Harness Loop Entrypoint (tool / board / adapter).

Operational path (selftest=false, default) binds exclusively to a runner-pinned
run-context JSON file (--run-context or HARNESS_RUN_CONTEXT_FILE):
  { task_root, task_id, request_version, assignment_id, step_id, run_id,
    caller_role, plan_sha256 }
Diagnostic selftest path (selftest=true) is isolated (required=false, sentinel HRN-00000000-000).
Project-specific layout/rules are resolved via adapters/<adapter_id>/adapter.yml.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import adapter_loader as al  # noqa: E402
import contract_validator as cv  # noqa: E402

HARNESS_PREFIX = "90_common/devenv-ai-harness/"


def resolve_harness_path(
    repo_root: pathlib.Path,
    declared_path: str,
    *,
    adapter_id: Optional[str] = None,
) -> pathlib.Path:
    adapter = al.load_adapter(repo_root, adapter_id=adapter_id)
    h_rel = str(adapter.get("harness_rel") or "").strip().strip("/")
    prefixes: List[str] = []
    if h_rel and h_rel != ".":
        prefixes.append(f"{h_rel}/")
    if HARNESS_PREFIX not in prefixes:
        prefixes.append(HARNESS_PREFIX)
    rel = declared_path
    for pref in prefixes:
        if rel.startswith(pref):
            rel = rel[len(pref):]
            break
    return (repo_root / rel).resolve()


def load_catalog(repo_root: pathlib.Path) -> Dict[str, Tuple[pathlib.Path, Dict[str, Any]]]:
    mdir = repo_root / "tools" / "manifests"
    catalog: Dict[str, Tuple[pathlib.Path, Dict[str, Any]]] = {}
    if not mdir.is_dir():
        return catalog
    for mf in sorted(mdir.glob("*.manifest.yml")):
        doc = cv.load_yaml_strict(mf)
        tid = doc.get("tool_id")
        if isinstance(tid, str) and tid:
            catalog[tid] = (mf, doc)
    return catalog


def _load_and_verify_runner_context(
    run_context_path: pathlib.Path,
    claimed_role: str,
    tool_id: str,
    version_pin: str,
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """Load runner-pinned run-context.json, verify caller_role, plan_sha256, and tool version_pin."""
    if not run_context_path.is_file():
        return False, f"pre_launch_runner_context_missing:{run_context_path}", None
    try:
        ctx = json.loads(run_context_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return False, f"pre_launch_runner_context_invalid_json:{exc}", None
    if not isinstance(ctx, dict):
        return False, "pre_launch_runner_context_not_object", None

    for k in ("task_root", "task_id", "request_version", "assignment_id", "step_id", "run_id", "target_git_root", "caller_role", "plan_sha256"):
        if k not in ctx or ctx[k] is None or ctx[k] == "":
            return False, f"pre_launch_runner_context_missing_field:{k}", None
    if not isinstance(ctx["target_git_root"], str) or not ctx["target_git_root"].strip():
        return False, "pre_launch_runner_context_invalid_target_git_root", None
    if not cv._is_pos_int(ctx["request_version"]):
        return False, "pre_launch_runner_context_invalid_request_version", None
    if claimed_role != ctx["caller_role"]:
        return False, f"pre_launch_caller_role_context_mismatch:claimed={claimed_role},runner_ctx={ctx['caller_role']}", None

    task_root = pathlib.Path(ctx["task_root"]).resolve()
    req_path = task_root / ".agents" / ".tasks" / ctx["task_id"] / "task-request.yml"
    if not req_path.is_file():
        return False, f"pre_launch_task_request_missing:{req_path}", None
    try:
        req_doc = cv.load_yaml_strict(req_path)
    except Exception as exc:
        return False, f"pre_launch_task_request_parse_error:{exc}", None
    if req_doc.get("task_id") != ctx["task_id"] or req_doc.get("request_version") != ctx["request_version"]:
        return False, "pre_launch_task_request_context_mismatch", None
    if req_doc.get("target_git_root") != ctx["target_git_root"]:
        return False, f"pre_launch_target_git_root_mismatch:ctx={ctx['target_git_root']},req={req_doc.get('target_git_root')}", None
    plan_path = task_root / ".agents" / ".tasks" / ctx["task_id"] / "assignments" / ctx["assignment_id"] / "task-plan.yml"
    if not plan_path.is_file():
        return False, f"pre_launch_plan_file_missing:{plan_path}", None
    actual_plan_sha = cv.file_raw_sha256(plan_path)
    if actual_plan_sha != ctx["plan_sha256"]:
        return False, "pre_launch_plan_sha256_mismatch", None

    try:
        plan_doc = cv.load_yaml_strict(plan_path)
    except Exception as exc:
        return False, f"pre_launch_plan_parse_error:{exc}", None
    p_errs = cv.validate_task_plan(plan_doc)
    if p_errs:
        return False, f"pre_launch_plan_invalid:{';'.join(p_errs)}", None
    if (
        plan_doc.get("task_id") != ctx["task_id"]
        or plan_doc.get("request_version") != ctx["request_version"]
        or plan_doc.get("assignment_id") != ctx["assignment_id"]
    ):
        return False, "pre_launch_plan_task_context_mismatch", None

    step = next((s for s in plan_doc.get("steps", []) if isinstance(s, dict) and s.get("step_id") == ctx["step_id"]), None)
    if step is None:
        return False, f"pre_launch_step_not_found_in_plan:{ctx['step_id']}", None
    entry = next((t for t in step.get("requires_tools", []) if isinstance(t, dict) and t.get("tool_id") == tool_id), None)
    if entry is None:
        return False, f"pre_launch_tool_not_declared_in_plan:{ctx['step_id']}:{tool_id}", None
    plan_pin = entry.get("version_pin")
    if not isinstance(plan_pin, str) or not plan_pin:
        return False, f"pre_launch_plan_version_pin_missing:{ctx['step_id']}:{tool_id}", None
    if plan_pin != version_pin:
        return False, f"pre_launch_plan_version_pin_mismatch:plan={plan_pin},arg={version_pin}", None

    ctx_out = dict(ctx)
    ctx_out["task_root_resolved"] = str(task_root)
    return True, "ok", ctx_out


def pre_launch_check(
    repo_root: pathlib.Path,
    manifest: Dict[str, Any],
    *,
    role: str,
    version_pin: Optional[str],
    raw_input: Dict[str, Any],
    run_context_path: Optional[pathlib.Path] = None,
    adapter_id: Optional[str] = None,
) -> Tuple[bool, str, List[str], pathlib.Path]:
    """Perform all pre-launch checks (README.md v4.1 §6.4). Zero spawns on any failure."""
    m_errs = cv.validate_tool_manifest(manifest, repo_root=repo_root, enforce_real_hash=True)
    if m_errs:
        return False, f"manifest_invalid:{';'.join(m_errs)}", [], repo_root

    inv = manifest["invocation"]
    in_schema = json.loads((repo_root / inv["input_schema_ref"]).read_text(encoding="utf-8"))
    in_errs, normalized_in = cv.validate_tool_input(raw_input, in_schema)
    if in_errs:
        return False, f"input_schema_validation_failed:{';'.join(in_errs)}", [], repo_root

    is_selftest = normalized_in.get("selftest") is True
    tool_id = manifest["tool_id"]

    if not version_pin or not isinstance(version_pin, str):
        return False, "pre_launch_version_pin_required", [], repo_root

    verified_ctx: Optional[Dict[str, Any]] = None
    if not is_selftest:
        if run_context_path is None:
            return False, "pre_launch_runner_context_required_for_operational_run", [], repo_root
        c_ok, c_reason, verified_ctx = _load_and_verify_runner_context(run_context_path, role, tool_id, version_pin)
        if not c_ok:
            return False, c_reason, [], repo_root

    appr = manifest["approval"]
    op = appr.get("operational_registration_approval", {})
    if appr.get("status") != "registered" or op.get("approved") is not True:
        return False, f"tool_not_operationally_registered:{appr.get('status')}", [], repo_root

    if manifest["version"] != op.get("vendor_version") or version_pin != op.get("vendor_version"):
        return False, "pre_launch_vendor_version_mismatch", [], repo_root

    if role not in inv.get("allowed_roles", []):
        return False, f"role_not_allowed:{role}", [], repo_root

    src = manifest["source"]
    src_vpath = resolve_harness_path(repo_root, src["vendor_path"], adapter_id=adapter_id)
    op_vpath = resolve_harness_path(repo_root, op["vendor_path"], adapter_id=adapter_id)
    if src_vpath != op_vpath:
        return False, "pre_launch_vendor_path_mismatch", [], repo_root

    idx = inv.get("target_script_arg_index")
    args_list = list(inv["args"])
    verified_exec_path: Optional[pathlib.Path] = None
    if idx is not None:
        if not isinstance(idx, int) or idx < 0 or idx >= len(args_list):
            return False, "invalid_target_script_arg_index", [], repo_root
        script_path = resolve_harness_path(repo_root, args_list[idx], adapter_id=adapter_id)
        if script_path != src_vpath or script_path != op_vpath:
            return False, "pre_launch_vendor_path_mismatch", [], repo_root
        if not script_path.is_file():
            return False, f"vendor_script_missing:{script_path}", [], repo_root
        actual_sha = cv.file_raw_sha256(script_path)
        args_list[idx] = str(script_path)
    else:
        verified_exec_path = resolve_harness_path(repo_root, inv["executable"], adapter_id=adapter_id)
        if verified_exec_path != src_vpath or verified_exec_path != op_vpath or not verified_exec_path.is_file():
            return False, "pre_launch_vendor_path_mismatch", [], repo_root
        actual_sha = cv.file_raw_sha256(verified_exec_path)

    if (
        cv.is_placeholder_sha256(src.get("sha256"))
        or cv.is_placeholder_sha256(op.get("vendor_sha256"))
        or actual_sha != src.get("sha256")
        or actual_sha != op.get("vendor_sha256")
    ):
        return False, "pre_launch_vendor_hash_mismatch", [], repo_root

    arg_mapping = inv.get("arg_mapping", {})
    for key, mapping in arg_mapping.items():
        if key in normalized_in and isinstance(normalized_in[key], bool):
            extra = mapping.get("when_true_append_args", []) if normalized_in[key] else mapping.get("when_false_append_args", [])
            args_list.extend(extra)

    if not is_selftest and verified_ctx is not None:
        args_list.extend([
            "--repo-root", str(repo_root),
            "--task-root", verified_ctx["task_root_resolved"],
            "--task-id", str(verified_ctx["task_id"]),
            "--request-version", str(verified_ctx["request_version"]),
            "--assignment-id", str(verified_ctx["assignment_id"]),
            "--step-id", str(verified_ctx["step_id"]),
            "--run-id", str(verified_ctx["run_id"]),
            "--target-git-root", str(verified_ctx["target_git_root"]),
        ])
    else:
        args_list.extend(["--repo-root", str(repo_root)])

    if verified_exec_path is not None:
        executable = str(verified_exec_path)
    else:
        executable = sys.executable if inv["executable"] == "python3" else inv["executable"]
    argv = [executable, *args_list]
    out_schema_path = repo_root / inv["output_schema_ref"]
    return True, "ok", argv, out_schema_path


def run_tool(
    repo_root: pathlib.Path,
    tool_id: str,
    *,
    role: str,
    version_pin: Optional[str],
    raw_input: Optional[Dict[str, Any]] = None,
    run_context_path: Optional[pathlib.Path] = None,
    manifest_override: Optional[Dict[str, Any]] = None,
    spawner: Optional[Callable[[List[str]], subprocess.CompletedProcess]] = None,
    adapter_id: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Run a registered local tool with strict pre-launch and post-execution verification."""
    if manifest_override is not None:
        manifest = manifest_override
    else:
        catalog = load_catalog(repo_root)
        if tool_id not in catalog:
            return 2, {"ok": False, "stage": "pre_launch", "error": f"unregistered_tool:{tool_id}"}
        _, manifest = catalog[tool_id]

    ok, reason, argv, out_schema_path = pre_launch_check(
        repo_root,
        manifest,
        role=role,
        version_pin=version_pin,
        raw_input={} if raw_input is None else raw_input,
        run_context_path=run_context_path,
        adapter_id=adapter_id,
    )
    if not ok:
        return 2, {"ok": False, "stage": "pre_launch", "error": reason}

    exec_fn = spawner or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", check=False))
    proc = exec_fn(argv)

    try:
        parsed_out = json.loads(proc.stdout)
    except Exception as exc:
        return 3, {
            "ok": False,
            "stage": "post_execution",
            "failure_classification": "invalid_output",
            "error": f"stdout_not_valid_json:{exc}",
            "exit_code": proc.returncode,
        }

    out_schema = json.loads(out_schema_path.read_text(encoding="utf-8"))
    out_errs = cv.validate_check_output(parsed_out, out_schema)
    if out_errs:
        return 3, {
            "ok": False,
            "stage": "post_execution",
            "failure_classification": "invalid_output",
            "error": f"output_schema_validation_failed:{';'.join(out_errs)}",
            "exit_code": proc.returncode,
        }

    is_selftest = isinstance(raw_input, dict) and raw_input.get("selftest") is True
    if not is_selftest and run_context_path is not None and run_context_path.is_file():
        expected_tgr = json.loads(run_context_path.read_text(encoding="utf-8")).get("target_git_root")
        if parsed_out.get("target_git_root") != expected_tgr:
            return 3, {
                "ok": False,
                "stage": "post_execution",
                "failure_classification": "invalid_output",
                "error": f"output_target_git_root_mismatch:expected={expected_tgr},actual={parsed_out.get('target_git_root')}",
                "exit_code": proc.returncode,
            }

    return proc.returncode, {"ok": proc.returncode == 0, "stage": "completed", "output": parsed_out}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="harness", description="Generic AI Harness Loop CLI (tool / board / adapter)")
    parser.add_argument("--repo-root", default=str(pathlib.Path(__file__).resolve().parent.parent))
    parser.add_argument("--adapter", default=None, help="Project adapter ID (overrides HARNESS_ADAPTER / config/adapter.yml)")
    sub = parser.add_subparsers(dest="domain", required=True)

    p_tool = sub.add_parser("tool", help="Tool Catalog operations")
    tool_sub = p_tool.add_subparsers(dest="action", required=True)
    tool_sub.add_parser("list", help="List registered tools")
    p_desc = tool_sub.add_parser("describe", help="Describe a tool manifest")
    p_desc.add_argument("tool_id")
    p_run = tool_sub.add_parser("run", help="Run a registered tool (operational path requires runner-pinned run-context.json)")
    p_run.add_argument("tool_id")
    p_run.add_argument("--role", required=True, choices=["pmo", "skill_leader", "member"])
    p_run.add_argument("--version-pin", required=True)
    p_run.add_argument("--input-json", default="{}")
    p_run.add_argument("--run-context", default=None, help="Path to runner-pinned run-context.json (or HARNESS_RUN_CONTEXT_FILE env)")

    p_board = sub.add_parser("board", help="Leader board operations")
    board_sub = p_board.add_subparsers(dest="action", required=True)
    p_bval = board_sub.add_parser("validate", help="Validate a board.yml file")
    p_bval.add_argument("board_path")

    p_adp = sub.add_parser("adapter", help="Project adapter inspection")
    adp_sub = p_adp.add_subparsers(dest="action", required=True)
    adp_sub.add_parser("list", help="List available project adapters")
    p_ashow = adp_sub.add_parser("show", help="Show active or specified project adapter configuration")
    p_ashow.add_argument("--adapter", dest="show_adapter", default=None)

    args = parser.parse_args(argv)
    repo_root = pathlib.Path(args.repo_root).resolve()
    adapter_id = args.adapter

    if args.domain == "adapter":
        if args.action == "list":
            print(json.dumps({
                "active_adapter": al.resolve_adapter_id(repo_root, adapter_id=adapter_id),
                "adapters": al.list_adapters(repo_root),
            }, ensure_ascii=False, indent=2))
            return 0
        if args.action == "show":
            try:
                cfg = al.load_adapter(repo_root, adapter_id=args.show_adapter or adapter_id)
            except Exception as exc:
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
                return 2
            print(json.dumps(cfg, ensure_ascii=False, indent=2))
            return 0

    if args.domain == "tool":
        if args.action == "list":
            cat = load_catalog(repo_root)
            items = [
                {
                    "tool_id": tid,
                    "version": doc.get("version"),
                    "approval_status": doc.get("approval", {}).get("status"),
                    "output_schema_ref": doc.get("invocation", {}).get("output_schema_ref"),
                }
                for tid, (_, doc) in cat.items()
            ]
            print(json.dumps({"tools": items}, ensure_ascii=False, indent=2))
            return 0
        if args.action == "describe":
            cat = load_catalog(repo_root)
            if args.tool_id not in cat:
                print(json.dumps({"ok": False, "error": f"unregistered_tool:{args.tool_id}"}, ensure_ascii=False))
                return 2
            print(json.dumps(cat[args.tool_id][1], ensure_ascii=False, indent=2))
            return 0
        if args.action == "run":
            try:
                raw_in = json.loads(args.input_json)
            except Exception as exc:
                print(json.dumps({"ok": False, "stage": "pre_launch", "error": f"invalid_input_json:{exc}"}, ensure_ascii=False))
                return 2
            ctx_str = args.run_context or os.environ.get("HARNESS_RUN_CONTEXT_FILE")
            ctx_path = pathlib.Path(ctx_str).resolve() if ctx_str else None
            code, res = run_tool(
                repo_root,
                args.tool_id,
                role=args.role,
                version_pin=args.version_pin,
                raw_input=raw_in,
                run_context_path=ctx_path,
                adapter_id=adapter_id,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return code

    if args.domain == "board" and args.action == "validate":
        bpath = pathlib.Path(args.board_path)
        doc = cv.load_yaml_strict(bpath)
        errs = cv.validate_board_doc(doc)
        print(json.dumps({"ok": not errs, "errors": errs}, ensure_ascii=False, indent=2))
        return 0 if not errs else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
