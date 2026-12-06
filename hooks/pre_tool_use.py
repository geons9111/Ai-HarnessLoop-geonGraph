#!/usr/bin/env python3
"""4.1 & 4.3 PreToolUse Hook (Auxiliary Layer) — Role-Based Write Scope & Board Section Gate.

IMPORTANT (architecture.md §2.1, SOL-01):
This hook is an AUXILIARY inspection/guard layer only. Primary confinement MUST be enforced
independently of any Hook by delegate-copilot.sh / boundary_runner.py prior to worker spawn.

Fail-closed policy (AGY-REV-S4-03 / AGY-REV-S4-04):
- Only explicitly whitelisted pure-read tool names default to 'read'; ALL other tools
  (including run_command, replace_file_content, unknown tools) default to 'write'.
- PM writes under .agents/.tasks/<task_id>/ verify active pm_lease match when status.yml exists,
  and PM cannot directly modify arbitrary product/source paths or worker deliverables.
- Single-writer rules cover task-request.yml, task-plan.yml, leader-judgment.yml, handoff.yml
  (exact run_id match required), result.yml, checks/, *.jev.yml (jev_eval only), status.yml,
  events.jsonl, evidence/, board.yml (section-locked), and inbox/.
"""
from __future__ import annotations

import fnmatch
import json
import os
import pathlib
import sys
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import contract_validator as cv  # noqa: E402

HARNESS_PREFIX = "90_common/devenv-ai-harness/"
READ_ONLY_TOOL_NAMES = {
    "read_file",
    "view_file",
    "grep_search",
    "find_by_name",
    "list_dir",
    "view_file_outline",
    "view_code_item",
    "read",
}


def _norm_rel(path_str: str, base_root: Optional[pathlib.Path] = None) -> Tuple[Optional[str], bool]:
    """Normalize target path to forward-slash relative path if under base_root; detect traversal/escape."""
    raw = str(path_str or "").strip().replace("\\", "/")
    if not raw:
        return None, True
    if base_root is not None:
        base_res = pathlib.Path(os.path.realpath(base_root))
        cand = pathlib.Path(path_str)
        if not cand.is_absolute():
            cand = base_root / raw
        cand_res = pathlib.Path(os.path.realpath(cand))
        try:
            rel = cand_res.relative_to(base_res).as_posix()
            return rel, False
        except ValueError:
            return raw, True
    if raw.startswith("/") or (len(raw) >= 2 and raw[1] == ":") or ".." in pathlib.PurePosixPath(raw).parts:
        return raw, True
    return raw, False


def _match_write_scope(rel_path: str, patterns: List[str]) -> bool:
    candidates = [rel_path]
    if rel_path.startswith(HARNESS_PREFIX):
        candidates.append(rel_path[len(HARNESS_PREFIX):])
    else:
        candidates.append(HARNESS_PREFIX + rel_path)
    for pat in patterns:
        p = str(pat).replace("\\", "/").rstrip("/")
        if ".." in pathlib.PurePosixPath(p).parts:
            continue
        if p.endswith("/**"):
            prefix = p[:-3]
            for c in candidates:
                if c == prefix or c.startswith(prefix + "/"):
                    return True
        elif p.endswith("/*"):
            prefix = p[:-2]
            for c in candidates:
                if c.startswith(prefix + "/") and "/" not in c[len(prefix) + 1:]:
                    return True
        else:
            for c in candidates:
                if fnmatch.fnmatchcase(c, p):
                    return True
    return False


def _verify_pm_lease_if_status_exists(
    payload: Dict[str, Any],
    task_root: Optional[pathlib.Path],
    task_id_from_path: str,
) -> Tuple[bool, str]:
    if task_root is None:
        return True, "no_task_root"
    st_path = task_root / ".agents" / ".tasks" / task_id_from_path / "status.yml"
    if not st_path.is_file():
        return True, "no_status_yet"
    try:
        st_doc = cv.load_yaml_strict(st_path)
    except Exception as exc:
        return False, f"pm_status_parse_error:{exc}"
    lease = st_doc.get("pm_lease") or {}
    p_lid = payload.get("lease_id") or os.environ.get("HARNESS_PM_LEASE_ID")
    p_epoch = payload.get("lease_epoch") if payload.get("lease_epoch") is not None else os.environ.get("HARNESS_PM_LEASE_EPOCH")
    p_sid = payload.get("sender_id") or os.environ.get("HARNESS_PM_SESSION_ID")
    p_cli = payload.get("sender_client") or os.environ.get("HARNESS_PM_CLIENT")
    try:
        p_epoch_int = int(p_epoch) if p_epoch is not None else None
    except (TypeError, ValueError):
        return False, "pm_lease_invalid_epoch"
    if (
        not p_lid
        or p_lid != lease.get("lease_id")
        or p_epoch_int != lease.get("lease_epoch")
        or (p_sid and p_sid != lease.get("holder_session_id"))
        or (p_cli and p_cli != lease.get("holder_client"))
    ):
        return False, "pm_lease_mismatch_or_missing"
    return True, "ok"


def evaluate_pre_tool_use(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Evaluate a PreToolUse hook event JSON object. Fail-closed on unknown tools or missing role."""
    role = str(payload.get("role") or os.environ.get("HARNESS_CALLER_ROLE") or "").strip()
    tool_name = str(payload.get("tool_name") or "").strip()
    raw_op = payload.get("operation")
    if raw_op is not None:
        operation = str(raw_op).strip().lower()
    else:
        operation = "read" if tool_name.lower() in READ_ONLY_TOOL_NAMES else "write"

    target_path = payload.get("target_path")

    if not role:
        return {"decision": "deny", "reason": "missing_caller_role_fail_closed", "role": role}

    if role not in {"pm", "skill_leader", "member", "pmo", "runner", "jev_eval"}:
        return {"decision": "deny", "reason": f"unknown_role:{role}", "role": role}

    if operation in {"read", "inspect", "view"}:
        return {"decision": "allow", "reason": "read_only_operation", "role": role}

    if not target_path:
        return {"decision": "deny", "reason": "missing_target_path_fail_closed", "role": role}

    task_root_str = payload.get("task_root") or os.environ.get("HARNESS_TASK_ROOT")
    task_root = pathlib.Path(task_root_str).resolve() if task_root_str else None
    rel, escaped = _norm_rel(str(target_path), task_root)
    if escaped or rel is None:
        return {"decision": "deny", "reason": f"path_escapes_task_root:{target_path}", "role": role}

    rel_check = rel[len(HARNESS_PREFIX):] if rel.startswith(HARNESS_PREFIX) else rel
    parts = pathlib.PurePosixPath(rel_check).parts

    # Single-writer task metadata files under .agents/.tasks/<task_id>/
    if len(parts) >= 3 and parts[0] == ".agents" and parts[1] == ".tasks":
        if len(parts) < 4:
            return {"decision": "deny", "reason": "invalid_task_metadata_target", "role": role}
        path_task_id = parts[2]
        sub = "/".join(parts[3:])
        board_section = payload.get("board_section")

        if role == "pm":
            ok_lease, l_reason = _verify_pm_lease_if_status_exists(payload, task_root, path_task_id)
            if not ok_lease:
                return {"decision": "deny", "reason": l_reason, "role": role}

        if sub == "board.yml" or (len(parts) >= 6 and parts[3] == "assignments" and parts[5] == "board.yml"):
            if role == "pmo":
                if board_section and board_section != "observed_actuals":
                    return {"decision": "deny", "reason": f"pmo_forbidden_board_section:{board_section}", "role": role}
                return {"decision": "allow", "reason": "pmo_board_observed_actuals", "role": role}
            if role == "skill_leader":
                if board_section not in {"declared_plan", "issues"}:
                    return {"decision": "deny", "reason": f"leader_must_target_declared_plan_or_issues:{board_section}", "role": role}
                return {"decision": "allow", "reason": "leader_board_declared_section", "role": role}
            return {"decision": "deny", "reason": f"role_{role}_cannot_write_board", "role": role}

        if sub in {"status.yml", "events.jsonl"} or sub.startswith("evidence/"):
            return (
                {"decision": "allow", "reason": "pmo_single_writer", "role": role}
                if role == "pmo"
                else {"decision": "deny", "reason": f"only_pmo_may_write:{sub}", "role": role}
            )
        if sub in {"task-request.yml", "judgment.yml", "task-report.yml"}:
            return (
                {"decision": "allow", "reason": "pm_single_writer", "role": role}
                if role == "pm"
                else {"decision": "deny", "reason": f"only_pm_may_write:{sub}", "role": role}
            )
        if len(parts) >= 6 and parts[3] == "assignments" and parts[5] in {"task-plan.yml", "leader-judgment.yml"}:
            return (
                {"decision": "allow", "reason": "leader_single_writer", "role": role}
                if role == "skill_leader"
                else {"decision": "deny", "reason": f"only_skill_leader_may_write:{sub}", "role": role}
            )
        if len(parts) >= 6 and parts[3] == "runs" and parts[5] == "handoff.yml":
            run_id = payload.get("run_id") or os.environ.get("HARNESS_RUN_ID")
            if role == "member" and run_id and parts[4] == run_id:
                return {"decision": "allow", "reason": "member_handoff_writer", "role": role}
            return {"decision": "deny", "reason": f"handoff_write_denied_for_{role}_or_run_mismatch", "role": role}
        if len(parts) >= 6 and parts[3] == "runs" and parts[5] == "jev" and sub.endswith(".jev.yml"):
            return (
                {"decision": "allow", "reason": "jev_eval_single_writer", "role": role}
                if role == "jev_eval"
                else {"decision": "deny", "reason": f"only_jev_eval_may_write:{sub}", "role": role}
            )
        if len(parts) >= 6 and parts[3] == "runs" and (parts[5] in {"result.yml", "checks", "run-context.json", ".runner.pid"}):
            return (
                {"decision": "allow", "reason": "runner_or_pmo_evidence_writer", "role": role}
                if role in {"runner", "pmo"}
                else {"decision": "deny", "reason": f"role_{role}_cannot_write_facts:{sub}", "role": role}
            )
        if sub.startswith("inbox/") and sub.endswith(".yml"):
            return (
                {"decision": "allow", "reason": "append_only_inbox_sender", "role": role}
                if role in {"pm", "skill_leader", "runner"}
                else {"decision": "deny", "reason": f"role_{role}_cannot_write_inbox", "role": role}
            )
        return {"decision": "deny", "reason": f"unrecognized_task_metadata_target:{sub}", "role": role}

    # Non-metadata paths: enforce strict role & write_scope boundaries
    allowed_patterns = list(payload.get("write_scope") or [])
    if not allowed_patterns and os.environ.get("HARNESS_WRITE_SCOPE"):
        allowed_patterns = [p for p in os.environ["HARNESS_WRITE_SCOPE"].split(os.pathsep) if p]

    if role in {"pm", "jev_eval", "pmo", "runner"}:
        # PM, jev_eval, pmo, runner only author their respective .agents/.tasks/ records unless explicitly scoped
        if role == "pm" or not allowed_patterns:
            return {"decision": "deny", "reason": f"role_{role}_forbidden_direct_file_write:{rel}", "role": role}

    if not allowed_patterns:
        return {"decision": "deny", "reason": f"{role}_missing_write_scope_fail_closed", "role": role}
    if not _match_write_scope(rel, allowed_patterns):
        return {"decision": "deny", "reason": f"{role}_write_outside_scope:{rel}", "role": role}
    return {"decision": "allow", "reason": f"{role}_within_write_scope", "role": role}


def main() -> int:
    raw = sys.stdin.read().strip()
    if not raw:
        res = {"decision": "deny", "reason": "empty_hook_input_fail_closed", "role": ""}
        print(json.dumps(res))
        return 2
    try:
        payload = json.loads(raw)
    except Exception as exc:
        res = {"decision": "deny", "reason": f"invalid_hook_json:{exc}", "role": ""}
        print(json.dumps(res))
        return 2
    if not isinstance(payload, dict):
        res = {"decision": "deny", "reason": "hook_input_must_be_object", "role": ""}
        print(json.dumps(res))
        return 2

    res = evaluate_pre_tool_use(payload)
    print(json.dumps(res))
    return 0 if res["decision"] == "allow" else 2


if __name__ == "__main__":
    sys.exit(main())
