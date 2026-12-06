#!/usr/bin/env python3
"""4.5 Antigravity Hook Input Adapter.

Normalizes Antigravity PreToolUse JSON payloads (e.g., camelCase/tool_input variants such as
`Path`, `TargetFile`, `file_path`, `toolInput`, `toolName`) into the canonical payload schema
consumed by `hooks/pre_tool_use.py:evaluate_pre_tool_use()`.
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
from typing import Any, Dict, Optional

HOOKS_DIR = pathlib.Path(__file__).resolve().parent
if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

import pre_tool_use as ptu  # noqa: E402


def _extract_target_path(raw: Dict[str, Any]) -> Optional[str]:
    direct = raw.get("target_path") or raw.get("TargetFile") or raw.get("Path") or raw.get("file_path") or raw.get("AbsolutePath")
    if direct:
        return str(direct)
    tinput = raw.get("tool_input") or raw.get("toolInput") or raw.get("arguments") or {}
    if isinstance(tinput, dict):
        for k in ("target_path", "TargetFile", "Path", "file_path", "path", "AbsolutePath"):
            if tinput.get(k):
                return str(tinput[k])
    return None


def adapt_antigravity_hook_payload(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Convert Antigravity hook event dict into canonical pre_tool_use dict."""
    tool_name = str(raw.get("tool_name") or raw.get("toolName") or "").strip()
    target_path = _extract_target_path(raw)
    tinput = raw.get("tool_input") or raw.get("toolInput") or raw.get("arguments") or {}
    if not isinstance(tinput, dict):
        tinput = {}

    inferred_root = raw.get("task_root") or os.environ.get("HARNESS_TASK_ROOT")
    if not inferred_root and target_path:
        norm_tp = str(target_path).replace("\\", "/")
        if "/.agents/.tasks/" in norm_tp:
            prefix = norm_tp.split("/.agents/.tasks/", 1)[0]
            if prefix:
                inferred_root = prefix

    adapted: Dict[str, Any] = {
        "role": raw.get("role") or os.environ.get("HARNESS_CALLER_ROLE") or "",
        "tool_name": tool_name,
        "target_path": target_path,
        "task_root": inferred_root,
        "run_id": raw.get("run_id") or os.environ.get("HARNESS_RUN_ID"),
        "board_section": raw.get("board_section") or tinput.get("board_section"),
        "write_scope": raw.get("write_scope"),
        "lease_id": raw.get("lease_id") or os.environ.get("HARNESS_PM_LEASE_ID"),
        "lease_epoch": raw.get("lease_epoch") if raw.get("lease_epoch") is not None else os.environ.get("HARNESS_PM_LEASE_EPOCH"),
        "sender_id": raw.get("sender_id") or os.environ.get("HARNESS_PM_SESSION_ID"),
        "sender_client": raw.get("sender_client") or os.environ.get("HARNESS_PM_CLIENT"),
    }
    if raw.get("operation") is not None:
        adapted["operation"] = raw.get("operation")
    return adapted


def main() -> int:
    raw_text = sys.stdin.read().strip()
    if not raw_text:
        print(json.dumps({"decision": "deny", "reason": "empty_adapter_input_fail_closed", "role": ""}))
        return 2
    try:
        raw_obj = json.loads(raw_text)
    except Exception as exc:
        print(json.dumps({"decision": "deny", "reason": f"invalid_adapter_json:{exc}", "role": ""}))
        return 2
    if not isinstance(raw_obj, dict):
        print(json.dumps({"decision": "deny", "reason": "adapter_input_must_be_object", "role": ""}))
        return 2

    canonical = adapt_antigravity_hook_payload(raw_obj)
    res = ptu.evaluate_pre_tool_use(canonical)
    print(json.dumps(res))
    return 0 if res["decision"] == "allow" else 2


if __name__ == "__main__":
    sys.exit(main())
