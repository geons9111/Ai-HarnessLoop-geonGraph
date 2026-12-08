#!/usr/bin/env python3
"""2.1 pmo.py — Deterministic PMO Engine (Single Atomic Commit, .pmo.lock, 3-Point Auth, Crash Recovery, Board Observed Sync).

Strict boundary (architecture.md §2, C5, C11):
- Mechanical state transitions, inbox consumption, 3-point lease + common precondition checks,
  single atomic status.yml commits, Gate 3 execution & evidence archival, and board observed sync.
- NEVER creates specialized task-plans, NEVER alters Leader board sections, and NEVER transitions
  to 'completed' without all 6 conditions in README.md §6.2 passing inside .pmo.lock.
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import errno
import hashlib
import json
import math
import os
import pathlib
import posixpath
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid

if os.name == "nt":
    import msvcrt
else:
    import fcntl
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Mapping, Optional, Set, Tuple

import yaml

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import adapter_loader as al  # noqa: E402
import boundary_runner as br  # noqa: E402
import contract_validator as cv  # noqa: E402
import doc_lint_check as dlc  # noqa: E402

COMMAND_ID_RE = re.compile(r"^CMD-[0-9]{8}T[0-9]{6}Z-[a-z0-9-]+$")
LEASE_ID_RE = re.compile(r"^LEASE-[0-9]{8}T[0-9]{6}Z-[a-z0-9]{4,}$")
ASG_ID_RE = re.compile(r"^ASG-[0-9]{2}$")
STEP_ID_RE = re.compile(r"^STEP-[0-9]{2}$")
SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

INBOX_COMMAND_KEYS = {
    "schema_version",
    "command_id",
    "task_id",
    "created_at",
    "sender_role",
    "sender_id",
    "sender_client",
    "lease_id",
    "lease_epoch",
    "action",
    "request_version",
    "target_assignment_id",
    "target_step_id",
    "expected_result_set_hash",
    "payload_ref",
}
INBOX_MANDATORY_8_KEYS = (
    "schema_version",
    "command_id",
    "task_id",
    "created_at",
    "sender_role",
    "sender_id",
    "action",
    "request_version",
)


class PmoValidationError(ValueError):
    """Raised on static validation or uninitialized task errors (exit code 2)."""


class PmoConflictError(ValueError):
    """Raised on producer-side duplicate refusal (exit code 3)."""


class PmoSymlinkError(RuntimeError):
    """Raised when a symlink or reparse point is detected in task/inbox paths."""


def _resolve_isolation_driver(
    repo_root: pathlib.Path,
    isolation_driver: str,
    adapter_id: Optional[str] = None,
) -> str:
    """Resolve and strictly enforce effective isolation driver against active adapter policy."""
    adapter = al.load_adapter(repo_root, adapter_id=adapter_id)
    mode = str(adapter.get("runtime", {}).get("confinement_mode") or "bwrap_if_available")
    if isolation_driver == "auto":
        if mode == "bwrap_required":
            return "bwrap"
        if mode == "process_snapshot":
            return "mock-strict"
        return "auto"
    if mode == "bwrap_required" and isolation_driver != "bwrap":
        raise ValueError(
            f"isolation_driver={isolation_driver!r} forbidden under adapter confinement_mode='bwrap_required'"
        )
    return isolation_driver


def _validate_dispatch_policy(
    repo_root: pathlib.Path,
    isolation_driver: str,
    adapter_id: Optional[str] = None,
) -> str:
    """Validate adapter confinement policy and OS isolation availability before lock or state mutation."""
    effective_driver = _resolve_isolation_driver(repo_root, isolation_driver, adapter_id=adapter_id)
    iso_ok, _, iso_reason = br._establish_isolation_mode(effective_driver)
    if not iso_ok:
        raise RuntimeError(f"isolation_policy_rejected:{iso_reason}")
    return effective_driver


def _resolve_worker_cmd(worker_cmd: Optional[str]) -> Optional[str]:
    """Resolve explicit worker command or HARNESS_WORKER_CMD environment fallback."""
    if isinstance(worker_cmd, str) and worker_cmd.strip():
        return worker_cmd.strip()
    env_cmd = os.environ.get("HARNESS_WORKER_CMD", "").strip()
    return env_cmd or None


def _is_strict_pos_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 1


def _has_control_chars(val: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in val)


def _is_valid_iso8601(val: Any) -> bool:
    if not isinstance(val, str) or not val.strip() or _has_control_chars(val):
        return False
    if "T" not in val and "t" not in val:
        return False
    try:
        s = val[:-1] + "+00:00" if val.endswith(("Z", "z")) else val
        datetime.fromisoformat(s)
        return True
    except ValueError:
        return False


def _ensure_non_symlink_task_paths(
    task_root_res: pathlib.Path,
    task_id: str,
    *,
    require_initialized: bool = True,
) -> pathlib.Path:
    """Validate task_id syntax, initialization state, and non-symlink/non-reparse integrity."""
    if not isinstance(task_id, str) or not cv.TASK_ID_RE.match(task_id):
        raise PmoValidationError(f"invalid_task_id:{task_id}")

    agents_dir = task_root_res / ".agents"
    tasks_dir = agents_dir / ".tasks"
    task_dir = tasks_dir / task_id

    for d in (agents_dir, tasks_dir, task_dir):
        try:
            st = os.lstat(d)
        except FileNotFoundError:
            if require_initialized:
                raise PmoValidationError(f"task_not_initialized:{task_id}")
            return task_dir
        if dlc._is_symlink_or_reparse_point(st) or not stat.S_ISDIR(st.st_mode):
            raise PmoSymlinkError("symlinked_task_or_inbox_path_forbidden")

    inbox_dir = task_dir / "inbox"
    for sub_d in (inbox_dir, inbox_dir / "processed", inbox_dir / "rejected"):
        try:
            st = os.lstat(sub_d)
        except FileNotFoundError:
            continue
        if dlc._is_symlink_or_reparse_point(st) or not stat.S_ISDIR(st.st_mode):
            raise PmoSymlinkError("symlinked_task_or_inbox_path_forbidden")

    for reg_name in (".pmo.lock", "status.yml", "task-request.yml", "events.jsonl"):
        fp = task_dir / reg_name
        try:
            st = os.lstat(fp)
        except FileNotFoundError:
            if require_initialized and reg_name in {"status.yml", "task-request.yml"}:
                raise PmoValidationError(f"task_not_initialized:{task_id}")
            continue
        if dlc._is_symlink_or_reparse_point(st) or not stat.S_ISREG(st.st_mode):
            raise PmoSymlinkError("symlinked_task_or_inbox_path_forbidden")

    return task_dir


def _fsync_dir_best_effort(dir_path: pathlib.Path) -> None:
    try:
        dfd = os.open(str(dir_path), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def _atomic_publish_file_locked(
    target_dir: pathlib.Path,
    dest_name: str,
    content_bytes: bytes,
) -> pathlib.Path:
    """Atomically publish bytes into target_dir/dest_name via temp + fsync + os.link (no overwrite)."""
    tmp_path = target_dir / f".tmp.{os.getpid()}.{uuid.uuid4().hex}.part"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    fd = os.open(str(tmp_path), flags, 0o644)
    try:
        try:
            view = memoryview(content_bytes)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("short write during atomic publish")
                written += n
            os.fsync(fd)
        finally:
            os.close(fd)

        dest_path = target_dir / dest_name
        try:
            os.link(str(tmp_path), str(dest_path))
        except FileExistsError as exc:
            raise PmoConflictError(f"duplicate_inbox_filename:{dest_name}") from exc
        except OSError as exc:
            unsupported_errnos = {
                errno.EPERM,
                errno.EXDEV,
                errno.EOPNOTSUPP,
                errno.ENOSYS,
                getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
                errno.EMLINK,
            }
            if exc.errno in unsupported_errnos or getattr(exc, "winerror", None) in {1, 50, 1142}:
                raise RuntimeError("atomic_publish_unsupported_filesystem") from exc
            raise
    finally:
        try:
            os.unlink(str(tmp_path))
        except FileNotFoundError:
            pass
    _fsync_dir_best_effort(target_dir)
    return dest_path


def _archive_inbox_file_locked(cpath: pathlib.Path, target_dir: pathlib.Path) -> pathlib.Path:
    """Move cpath into target_dir without overwriting existing files (caller holds .pmo.lock)."""
    dest = target_dir / cpath.name
    try:
        os.lstat(dest)
        exists = True
    except FileNotFoundError:
        exists = False

    if not exists:
        os.replace(str(cpath), str(dest))
        _fsync_dir_best_effort(target_dir)
        return dest

    stem = cpath.stem
    utc_ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    while True:
        cand = target_dir / f"{stem}.dup-{utc_ts}-{uuid.uuid4().hex[:8]}.yml"
        try:
            os.lstat(cand)
        except FileNotFoundError:
            os.replace(str(cpath), str(cand))
            _fsync_dir_best_effort(target_dir)
            return cand


def _check_payload_ref_rule(
    action: str,
    payload_ref: Any,
    task_id: str,
    aid: Optional[str],
    *,
    strict_required: bool,
) -> bool:
    prefix = f".agents/.tasks/{task_id}"
    if payload_ref is None:
        if action == "request_complete":
            return False
        if not strict_required:
            return True
        return action in {"approve_rerun", "execute_gate3", "handover"}

    if not isinstance(payload_ref, str) or not payload_ref or _has_control_chars(payload_ref):
        return False
    if "\\" in payload_ref or payload_ref.startswith("/") or ".." in payload_ref.split("/"):
        return False
    norm = posixpath.normpath(payload_ref)
    if norm != payload_ref:
        return False

    if action == "submit_request":
        return payload_ref == f"{prefix}/task-request.yml"
    if action in {"submit_plan", "run_step"}:
        return bool(aid) and payload_ref == f"{prefix}/assignments/{aid}/task-plan.yml"
    if action == "approve_rerun":
        return payload_ref.startswith(f"{prefix}/") and payload_ref.endswith(".yml")
    if action == "execute_gate3":
        return payload_ref == f"{prefix}/status.yml"
    if action == "request_complete":
        return payload_ref == f"{prefix}/judgment.yml"
    if action in {"pause_task", "resume_task", "abort_task"}:
        return payload_ref in {f"{prefix}/judgment.yml", f"{prefix}/task-request.yml"}
    if action == "handover":
        return False
    return False


def _validate_submit_command_static(
    command_file_arg: str,
    expected_task_id: str,
) -> Tuple[Dict[str, Any], bytes, str, List[str]]:
    """Read and strictly validate a submit command YAML before acquiring .pmo.lock (§2.3.1)."""
    if not isinstance(expected_task_id, str) or not cv.TASK_ID_RE.match(expected_task_id):
        raise PmoValidationError(f"invalid_task_id:{expected_task_id}")

    raw_path = pathlib.Path(command_file_arg)
    dest_name = raw_path.name
    if not dest_name or dest_name.startswith(".") or not dest_name.endswith(".yml"):
        raise PmoValidationError(f"invalid_command_filename:{dest_name}")

    cwd_res = pathlib.Path(os.path.realpath(pathlib.Path.cwd()))
    if raw_path.is_absolute():
        anchor_root = pathlib.Path(raw_path.anchor)
        target_path = raw_path
    else:
        anchor_root = cwd_res
        target_path = cwd_res / raw_path

    try:
        raw_bytes = dlc.read_regular_file_bytes_nonblocking(target_path, anchor_root=anchor_root)
    except (dlc.NonRegularFileError, FileNotFoundError, OSError) as exc:
        raise PmoValidationError(f"command_file_unreadable_or_non_regular:{exc}") from exc

    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        raise PmoValidationError("command_file_utf8_bom_forbidden")
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PmoValidationError(f"command_file_invalid_utf8:{exc}") from exc

    try:
        doc = yaml.load(text, Loader=cv.UniqueKeyLoader)
    except (cv.DuplicateKeyError, yaml.YAMLError, ValueError) as exc:
        raise PmoValidationError(f"command_file_invalid_yaml:{exc}") from exc
    if not isinstance(doc, dict):
        raise PmoValidationError("command_file_must_be_mapping")

    action = doc.get("action")
    allowed_keys = set(INBOX_COMMAND_KEYS)
    if action == "pause_task":
        allowed_keys.add("pause_reason")
    unknown_keys = set(doc.keys()) - allowed_keys
    if unknown_keys:
        raise PmoValidationError(f"unknown_command_keys:{sorted(unknown_keys)}")

    for req_k in INBOX_MANDATORY_8_KEYS:
        if req_k not in doc:
            raise PmoValidationError(f"missing_required_key:{req_k}")

    cmd: Dict[str, Any] = {k: doc.get(k, None) for k in INBOX_COMMAND_KEYS}
    if "pause_reason" in doc:
        pr = doc["pause_reason"]
        if pr is not None and (not isinstance(pr, str) or _has_control_chars(pr)):
            raise PmoValidationError("invalid_pause_reason")
        cmd["pause_reason"] = pr

    if cmd["schema_version"] != "1.0":
        raise PmoValidationError(f"invalid_schema_version:{cmd['schema_version']!r}")
    cid = cmd["command_id"]
    if not isinstance(cid, str) or not COMMAND_ID_RE.match(cid):
        raise PmoValidationError(f"invalid_command_id:{cid!r}")
    if cmd["task_id"] != expected_task_id:
        raise PmoValidationError(f"task_id_mismatch:{cmd['task_id']!r}")
    if not _is_valid_iso8601(cmd["created_at"]):
        raise PmoValidationError(f"invalid_created_at:{cmd['created_at']!r}")
    sid_sender = cmd["sender_id"]
    if not isinstance(sid_sender, str) or not sid_sender.strip() or _has_control_chars(sid_sender):
        raise PmoValidationError(f"invalid_sender_id:{sid_sender!r}")
    if not _is_strict_pos_int(cmd["request_version"]):
        raise PmoValidationError(f"invalid_request_version:{cmd['request_version']!r}")

    if action == "handover":
        raise PmoValidationError("handover_requires_dedicated_subcommand")

    srole = cmd["sender_role"]
    if srole == "runner":
        raise PmoValidationError("runner_sender_role_forbidden")

    matrix: Dict[str, Set[str]] = {
        "submit_request": {"pm"},
        "submit_plan": {"skill_leader"},
        "run_step": {"skill_leader"},
        "approve_rerun": {"pm", "skill_leader"},
        "execute_gate3": {"pm", "skill_leader"},
        "request_complete": {"pm"},
        "pause_task": {"pm"},
        "resume_task": {"pm"},
        "abort_task": {"pm"},
    }
    if not isinstance(action, str) or action not in matrix:
        raise PmoValidationError(f"unsupported_action:{action!r}")
    if not isinstance(srole, str) or srole not in matrix[action]:
        raise PmoValidationError(f"forbidden_sender_role_for_action:{srole!r}:{action}")

    if srole == "pm":
        if cmd["sender_client"] not in cv.PM_CLIENTS:
            raise PmoValidationError(f"invalid_pm_sender_client:{cmd['sender_client']!r}")
        lid = cmd["lease_id"]
        if not isinstance(lid, str) or not LEASE_ID_RE.match(lid):
            raise PmoValidationError(f"invalid_pm_lease_id:{lid!r}")
        if not _is_strict_pos_int(cmd["lease_epoch"]):
            raise PmoValidationError(f"invalid_pm_lease_epoch:{cmd['lease_epoch']!r}")
    elif srole == "skill_leader":
        if cmd["sender_client"] is not None or cmd["lease_id"] is not None or cmd["lease_epoch"] is not None:
            raise PmoValidationError("leader_action_must_omit_pm_lease")

    aid = cmd["target_assignment_id"]
    sid = cmd["target_step_id"]
    exp_hash = cmd["expected_result_set_hash"]
    pref = cmd["payload_ref"]

    if action in {"submit_plan", "run_step", "approve_rerun"}:
        if not isinstance(aid, str) or not ASG_ID_RE.match(aid):
            raise PmoValidationError(f"invalid_target_assignment_id:{aid!r}")
    else:
        if aid is not None:
            raise PmoValidationError(f"target_assignment_id_must_be_null:{aid!r}")

    if action in {"run_step", "approve_rerun"}:
        if not isinstance(sid, str) or not STEP_ID_RE.match(sid):
            raise PmoValidationError(f"invalid_target_step_id:{sid!r}")
    else:
        if sid is not None:
            raise PmoValidationError(f"target_step_id_must_be_null:{sid!r}")

    if action in {"execute_gate3", "request_complete"}:
        if not isinstance(exp_hash, str) or not SHA256_RE.match(exp_hash):
            raise PmoValidationError(f"invalid_expected_result_set_hash:{exp_hash!r}")
    else:
        if exp_hash is not None:
            raise PmoValidationError(f"expected_result_set_hash_must_be_null:{exp_hash!r}")

    if not _check_payload_ref_rule(action, pref, expected_task_id, aid, strict_required=True):
        raise PmoValidationError(f"invalid_payload_ref:{pref!r}")

    warnings: List[str] = []
    if dest_name != f"{cid}.yml":
        warnings.append("filename_command_id_mismatch")

    return cmd, raw_bytes, dest_name, warnings


def _build_handover_command(
    *,
    task_id: str,
    client: str,
    session_id: str,
    lease_id: str,
    request_version: int,
) -> Tuple[Dict[str, Any], bytes, str]:
    """Build 15-key handover command YAML bytes (UTF-8, no BOM, LF) per §2.3.1."""
    now = datetime.now(timezone.utc)
    ts = now.strftime("%Y%m%dT%H%M%SZ")
    created_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    slug = re.sub(r"[^a-z0-9]", "", session_id.lower())
    while len(slug) < 4:
        slug += "0"
    hex6 = uuid.uuid4().hex[:6]
    eff_lease_id = lease_id if lease_id else f"LEASE-{ts}-{slug}{hex6}"
    cmd_id = f"CMD-{ts}-handover-{slug}-{hex6}"
    doc: Dict[str, Any] = {
        "schema_version": "1.0",
        "command_id": cmd_id,
        "task_id": task_id,
        "created_at": created_at,
        "sender_role": "pm",
        "sender_id": session_id,
        "sender_client": client,
        "lease_id": eff_lease_id,
        "lease_epoch": 0,
        "action": "handover",
        "request_version": int(request_version),
        "target_assignment_id": None,
        "target_step_id": None,
        "expected_result_set_hash": None,
        "payload_ref": None,
    }
    raw = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True).encode("utf-8")
    return doc, raw, f"{cmd_id}.yml"


def _check_producer_duplicate_locked(
    task_root_res: pathlib.Path,
    task_dir: pathlib.Path,
    st_doc: Dict[str, Any],
    dest_name: str,
    command_id: str,
) -> None:
    """Reject duplicate filename or command_id across inbox/processed/rejected/status.yml (§2.3.2)."""
    inbox_dir = task_dir / "inbox"
    dirs = (inbox_dir, inbox_dir / "processed", inbox_dir / "rejected")

    for d in dirs:
        try:
            os.lstat(d / dest_name)
            raise PmoConflictError(f"duplicate_command_filename:{dest_name}")
        except FileNotFoundError:
            pass

    if command_id in (st_doc.get("processed_command_ids") or []):
        raise PmoConflictError(f"duplicate_command_id:{command_id}")

    for d in dirs:
        if not d.is_dir():
            continue
        for entry in sorted(d.iterdir(), key=lambda p: p.name):
            if not entry.name.endswith(".yml"):
                continue
            try:
                raw = dlc.read_regular_file_bytes_nonblocking(entry, anchor_root=task_root_res)
                parsed = yaml.load(raw.decode("utf-8"), Loader=cv.UniqueKeyLoader)
            except dlc.NonRegularFileError:
                continue
            except Exception:
                continue
            if isinstance(parsed, dict) and parsed.get("command_id") == command_id:
                raise PmoConflictError(f"duplicate_command_id:{command_id}")


def _gate3_readonly_preflight(
    repo_root_res: pathlib.Path,
    task_root_res: pathlib.Path,
    task_dir: pathlib.Path,
    sim_req: Dict[str, Any],
    sim_st: Dict[str, Any],
) -> Tuple[bool, str]:
    """Read-only Gate 3 preflight mirroring stop_gate.py L45-L282 without any disk writes."""
    task_id = str(sim_req["task_id"])
    req_ver = int(sim_req["request_version"])
    check_schema = json.loads((repo_root_res / "templates" / "check.schema.json").read_text(encoding="utf-8"))

    expected_keys: Set[Tuple[str, str]] = set()
    needed_by_key: Dict[Tuple[str, str], Set[str]] = {}
    has_findings = False

    for asg in sim_req.get("assignments", []):
        if not asg.get("required", True):
            continue
        aid = asg["assignment_id"]
        pp = task_dir / "assignments" / aid / "task-plan.yml"
        if not pp.is_file():
            has_findings = True
            continue
        pdoc = cv.load_yaml_strict(pp)
        req_steps = [st for st in pdoc.get("steps", []) if st.get("required", True)]
        if not req_steps:
            has_findings = True
        for st in req_steps:
            sid = st["step_id"]
            expected_keys.add((aid, sid))
            needed_by_key[(aid, sid)] = {"scope_and_lint"} | set(st.get("verification", {}).get("checks", []))

    crs = sim_st.get("current_result_set") or {}
    req_runs = crs.get("required_runs") or []
    all_runs_passed = all(
        isinstance(r, dict) and r.get("run_status") == "passed" and r.get("facts_verified") is True
        for r in req_runs
    )
    rs_hash = (
        cv.compute_result_set_hash(req_runs, expected_required_keys=expected_keys)
        if (expected_keys and all_runs_passed and not has_findings)
        else None
    )
    recorded_hash = crs.get("result_set_hash")

    jev_required = bool(sim_req.get("jev_required") is True)
    referenced_jev_paths: List[str] = []
    for doc_name in ("judgment.yml", "task-report.yml"):
        dp = task_dir / doc_name
        if dp.is_file():
            try:
                ddoc = cv.load_yaml_strict(dp)
                for jref in ddoc.get("jev_records") or []:
                    if isinstance(jref, str) and jref.strip():
                        referenced_jev_paths.append(jref.strip())
                    elif isinstance(jref, dict) and isinstance(jref.get("path"), str) and jref["path"].strip():
                        referenced_jev_paths.append(jref["path"].strip())
            except Exception:
                has_findings = True
    if referenced_jev_paths:
        jev_required = True

    evaluated_pairs: Set[Tuple[str, str]] = set()
    if rs_hash is None or recorded_hash != rs_hash:
        has_findings = True
    else:
        for r in req_runs:
            aid, sid, rid = r["assignment_id"], r["step_id"], r["run_id"]
            res_p = task_dir / "runs" / rid / "result.yml"
            if not res_p.is_file():
                has_findings = True
                continue
            actual_sha = cv.file_raw_sha256(res_p)
            if actual_sha != r.get("result_sha256"):
                has_findings = True
                continue
            evaluated_pairs.add((aid, rid))
            res_doc = cv.load_yaml_strict(res_p)
            facts = res_doc.get("facts") or {}
            if facts.get("run_status") != "passed" or facts.get("facts_verified") is not True:
                has_findings = True
            if facts.get("scope_violation_detected"):
                has_findings = True
            if not res_doc.get("claims", {}).get("handoff_present"):
                has_findings = True
            refs = {c.get("check_name"): c for c in facts.get("check_refs", []) if isinstance(c, dict)}
            for cname in sorted(needed_by_key.get((aid, sid), set())):
                ref = refs.get(cname)
                if not ref or ref.get("status") != "pass":
                    has_findings = True
                    continue
                cp = task_root_res / ref["path"]
                if not cp.is_file():
                    has_findings = True
                    continue
                # Intentionally propagate json.JSONDecodeError identically to stop_gate.py L144
                cobj = json.loads(cp.read_text(encoding="utf-8"))
                cerrs = cv.validate_check_output(cobj, check_schema)
                if cerrs or cobj.get("status") != "pass" or (
                    cobj.get("task_id"),
                    cobj.get("request_version"),
                    cobj.get("assignment_id"),
                    cobj.get("step_id"),
                    cobj.get("run_id"),
                    cobj.get("check_name"),
                ) != (task_id, req_ver, aid, sid, rid, cname):
                    has_findings = True

    runs_dir = task_dir / "runs"
    for aid_r, rid_r in sorted(evaluated_pairs):
        jev_dir = runs_dir / rid_r / "jev"
        if jev_dir.is_dir():
            for jp in sorted(jev_dir.glob("*.jev.yml")):
                try:
                    jdoc = cv.load_yaml_strict(jp)
                    if cv.validate_jev_doc(jdoc) or jdoc.get("egress_check", {}).get("blocked"):
                        has_findings = True
                except Exception:
                    has_findings = True

    if jev_required and referenced_jev_paths:
        for ref_p in referenced_jev_paths:
            ref_norm = ref_p.replace("\\", "/")
            if pathlib.PurePosixPath(ref_norm).is_absolute() or ".." in pathlib.PurePosixPath(ref_norm).parts:
                has_findings = True
                continue
            jp = task_root_res / ref_norm
            if jp.is_file():
                try:
                    jdoc = cv.load_yaml_strict(jp)
                    if cv.validate_jev_doc(jdoc) or jdoc.get("egress_check", {}).get("blocked"):
                        has_findings = True
                except Exception:
                    has_findings = True
            else:
                has_findings = True

    overall = "pass" if not has_findings else "fail"
    return (overall == "pass"), f"GATE3-DRYRUN-{uuid.uuid4().hex[:8]}"


def _verify_complete_transition_readonly(
    task_root_res: pathlib.Path,
    repo_root_res: pathlib.Path,
    task_id: str,
    sim_req: Dict[str, Any],
    sim_st: Dict[str, Any],
    cmd: Dict[str, Any],
) -> Tuple[bool, str]:
    """Read-only 6-condition complete transition check mirroring contract_validator.verify_complete_transition."""
    task_prefix = f".agents/.tasks/{task_id}"
    troot = task_root_res / ".agents" / ".tasks" / task_id
    check_schema = json.loads((repo_root_res / "templates" / "check.schema.json").read_text(encoding="utf-8"))

    # Match verify_complete_transition L728-L729: missing/corrupt judgment.yml or task-report.yml propagates
    jdg = cv.load_yaml_strict(troot / "judgment.yml")
    rep = cv.load_yaml_strict(troot / "task-report.yml")

    req_errs = cv.validate_task_request(sim_req)
    if req_errs:
        return False, f"task_request_invalid:{';'.join(req_errs)}"

    req_ver = sim_req["request_version"]
    if sim_req.get("task_id") != task_id or sim_st.get("task_id") != task_id:
        return False, "task_id_mismatch"
    if sim_st.get("request_version") != req_ver or sim_st.get("current_result_set", {}).get("request_version") != req_ver:
        return False, "status_request_version_mismatch"
    if sim_st.get("task_status") != "running":
        return False, f"invalid_task_status_for_complete:{sim_st.get('task_status')}"

    expected_tgr = sim_req.get("target_git_root")
    status_asg_by_id = {
        a["assignment_id"]: a
        for a in sim_st.get("assignments", [])
        if isinstance(a, dict) and isinstance(a.get("assignment_id"), str)
    }
    expected_keys: Set[Tuple[str, str]] = set()
    needed_checks_by_key: Dict[Tuple[str, str], Set[str]] = {}
    expected_plan_ver_by_asg: Dict[str, int] = {}
    for asg in sim_req["assignments"]:
        if not asg.get("required", True):
            continue
        aid = asg["assignment_id"]
        st_asg = status_asg_by_id.get(aid)
        if st_asg is None:
            return False, f"missing_status_assignment:{aid}"
        plan_path = troot / "assignments" / aid / "task-plan.yml"
        if not plan_path.is_file():
            return False, f"missing_task_plan:{aid}"
        plan = cv.load_yaml_strict(plan_path)
        plan_errs = cv.validate_task_plan(plan)
        if plan_errs:
            return False, f"task_plan_invalid:{aid}:{';'.join(plan_errs)}"
        if plan.get("task_id") != task_id or plan.get("request_version") != req_ver or plan.get("assignment_id") != aid:
            return False, f"task_plan_context_mismatch:{aid}"
        p_ver = plan.get("plan_version")
        st_p_ver = st_asg.get("plan_version")
        if not (_is_strict_pos_int(p_ver) and _is_strict_pos_int(st_p_ver)) or p_ver != st_p_ver:
            return False, f"plan_version_mismatch_plan_vs_status:{aid}"
        expected_plan_ver_by_asg[aid] = p_ver
        for step in plan["steps"]:
            if not step.get("required", True):
                continue
            sid = step["step_id"]
            key = (aid, sid)
            if key in expected_keys:
                return False, f"duplicate_required_step:{aid}:{sid}"
            expected_keys.add(key)
            needed_checks_by_key[key] = {"scope_and_lint"} | set(step.get("verification", {}).get("checks", []))

    if not expected_keys:
        return False, "no_required_steps_defined"

    # Condition 1: required runs passed, facts_verified, result.yml valid & raw SHA-256 matches
    req_runs = sim_st["current_result_set"]["required_runs"]
    runs_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    result_docs_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for r in req_runs:
        key = (r["assignment_id"], r["step_id"])
        if key in runs_by_key:
            return False, f"duplicate_required_run:{key[0]}:{key[1]}"
        runs_by_key[key] = r
        if r.get("run_status") != "passed" or r.get("facts_verified") is not True:
            return False, f"run_not_passed_or_unverified:{key[0]}:{key[1]}"
        rid = r["run_id"]
        res_path = troot / "runs" / rid / "result.yml"
        if not res_path.is_file():
            return False, f"missing_result_file:{rid}"
        res_doc = cv.load_yaml_strict(res_path)
        res_errs = cv.validate_result_doc(res_doc)
        if res_errs:
            return False, f"result_invalid:{rid}:{';'.join(res_errs)}"
        if (
            res_doc["task_id"],
            res_doc["request_version"],
            res_doc["assignment_id"],
            res_doc["step_id"],
            res_doc["run_id"],
        ) != (task_id, req_ver, key[0], key[1], rid):
            return False, f"result_attribution_mismatch:{rid}"
        if expected_tgr and res_doc.get("target_git_root") != expected_tgr:
            return False, f"result_target_git_root_mismatch:{rid}"
        if res_doc.get("plan_version") != expected_plan_ver_by_asg.get(key[0]):
            return False, f"plan_version_mismatch_result_vs_plan:{key[0]}:{rid}"
        if res_doc["facts"]["run_status"] != "passed" or res_doc["facts"]["facts_verified"] is not True:
            return False, f"result_doc_not_passed:{rid}"
        actual_res_sha = cv.file_raw_sha256(res_path)
        if r["result_sha256"] != actual_res_sha:
            return False, f"raw_result_sha_mismatch:{rid}"
        result_docs_by_key[key] = res_doc

    rs_hash = cv.compute_result_set_hash(req_runs, expected_required_keys=expected_keys)
    if rs_hash is None or rs_hash != sim_st["current_result_set"]["result_set_hash"]:
        return False, "result_set_hash_mismatch"

    # Condition 3: gate3_latest pass + evidence file verification
    gl = sim_st.get("gate3_latest")
    if not gl or gl.get("overall_status") != "pass":
        return False, "gate3_latest_not_pass"
    if gl.get("request_version") != req_ver or gl.get("result_set_hash") != rs_hash:
        return False, "gate3_latest_version_or_hash_mismatch"

    g3_path = troot / "evidence" / f"gate3-{gl['evidence_id']}.json"
    if not g3_path.is_file():
        return False, f"gate3_evidence_file_missing:{gl['evidence_id']}"
    g3 = json.loads(g3_path.read_text(encoding="utf-8"))
    if (
        g3.get("task_id") != task_id
        or g3.get("evidence_id") != gl["evidence_id"]
        or g3.get("request_version") != req_ver
        or g3.get("overall_status") != "pass"
        or g3.get("result_set_hash") != rs_hash
    ):
        return False, "gate3_doc_context_or_status_mismatch"

    s_req = {(r["assignment_id"], r["step_id"], r["run_id"], r["result_sha256"]) for r in req_runs}
    s_ev = {(r["assignment_id"], r["step_id"], r["run_id"], r["result_sha256"]) for r in g3.get("evaluated_runs", [])}
    if s_req != s_ev or cv.compute_result_set_hash(g3["evaluated_runs"], expected_required_keys=expected_keys) != rs_hash:
        return False, "gate3_runs_or_hash_mismatch"

    # Condition 2: 3-way required checks cross-verification
    g3_checks_map: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    for c in g3.get("evaluated_checks", []):
        ck = (c["assignment_id"], c["step_id"], c["run_id"], c["check_name"])
        if ck in g3_checks_map:
            return False, f"duplicate_gate3_evaluated_check:{ck[0]}:{ck[1]}:{ck[2]}:{ck[3]}"
        g3_checks_map[ck] = c

    for key in sorted(expected_keys):
        aid, sid = key
        rid = runs_by_key[key]["run_id"]
        res_doc = result_docs_by_key[key]
        res_refs_map: Dict[str, Dict[str, Any]] = {}
        for ref in res_doc["facts"].get("check_refs", []):
            cname = ref["check_name"]
            if cname in res_refs_map:
                return False, f"duplicate_result_check_ref:{aid}:{sid}:{cname}"
            res_refs_map[cname] = ref

        for chk_name in sorted(needed_checks_by_key[key]):
            ref_entry = res_refs_map.get(chk_name)
            if not ref_entry or ref_entry.get("status") != "pass":
                return False, f"missing_or_failed_result_check_ref:{aid}:{sid}:{chk_name}"
            g3_entry = g3_checks_map.get((aid, sid, rid, chk_name))
            if not g3_entry or g3_entry.get("status") != "pass":
                return False, f"missing_or_failed_gate3_check:{aid}:{sid}:{chk_name}"
            if g3_entry.get("path") != ref_entry.get("path"):
                return False, f"check_path_mismatch_between_result_and_gate3:{aid}:{sid}:{chk_name}"
            chk_path = task_root_res / ref_entry["path"]
            if not chk_path.is_file():
                return False, f"missing_check_file_on_disk:{ref_entry['path']}"
            try:
                cobj = json.loads(chk_path.read_text(encoding="utf-8"))
            except Exception:
                return False, f"invalid_check_json:{ref_entry['path']}"
            cerrs = cv.validate_check_output(cobj, check_schema)
            if cerrs:
                return False, f"check_schema_invalid:{chk_name}:{';'.join(cerrs)}"
            if (
                cobj["task_id"],
                cobj["request_version"],
                cobj["assignment_id"],
                cobj["step_id"],
                cobj["run_id"],
                cobj["check_name"],
                cobj["status"],
            ) != (task_id, req_ver, aid, sid, rid, chk_name, "pass"):
                return False, f"check_attribution_or_status_mismatch:{aid}:{sid}:{chk_name}"
            if expected_tgr and cobj.get("target_git_root") != expected_tgr:
                return False, f"check_target_git_root_mismatch:{aid}:{sid}:{chk_name}"

    for ap in sim_req["required_approvals"]:
        if ap.get("status") != "approved":
            return False, "approval_not_approved"

    # Condition 4: judgment matches
    if (
        jdg.get("task_id") != task_id
        or jdg.get("decision") != "complete"
        or jdg.get("request_version") != req_ver
        or jdg.get("result_set_hash") != rs_hash
        or jdg.get("gate3_evidence_id") != gl["evidence_id"]
    ):
        return False, "judgment_mismatch"

    # Condition 5: command & judgment authority + payload_ref + expected_result_set_hash
    pl = sim_st["pm_lease"]
    pl_tuple = (pl["lease_id"], pl["lease_epoch"], pl["holder_session_id"], pl["holder_client"])
    if cmd.get("task_id") != task_id or cmd.get("request_version") != req_ver:
        return False, "cmd_task_or_request_version_mismatch"
    if cmd.get("sender_role") != "pm" or cmd.get("action") != "request_complete":
        return False, "cmd_sender_role_or_action_invalid"
    if cmd.get("payload_ref") != f"{task_prefix}/judgment.yml":
        return False, "cmd_payload_ref_mismatch"
    if cmd.get("expected_result_set_hash") != rs_hash:
        return False, "cmd_result_set_hash_mismatch"
    if (cmd.get("lease_id"), cmd.get("lease_epoch"), cmd.get("sender_id"), cmd.get("sender_client")) != pl_tuple:
        return False, "cmd_lease_mismatch"
    if (jdg.get("lease_id"), jdg.get("lease_epoch"), jdg.get("sender_id"), jdg.get("sender_client")) != pl_tuple:
        return False, "jdg_lease_mismatch"

    # Condition 6: task-report matches
    if (
        rep.get("task_id") != task_id
        or rep.get("request_version") != req_ver
        or rep.get("result_set_hash") != rs_hash
        or rep.get("gate3_evidence_id") != gl["evidence_id"]
    ):
        return False, "task_report_mismatch"

    return True, "ok"


def _batch_requires_worker_cmd_dryrun(
    task_root_res: pathlib.Path,
    repo_root_res: pathlib.Path,
    task_id: str,
    req_doc: Dict[str, Any],
    st_doc: Dict[str, Any],
    *,
    include_inbox: bool = True,
    virtual_insert: Optional[Tuple[str, Dict[str, Any]]] = None,
) -> bool:
    """Side-effect-free ordered simulation matching _process_inbox_locked (§2.3.3)."""
    sim_req = copy.deepcopy(req_doc)
    sim_st = copy.deepcopy(st_doc)

    def _has_reserved() -> bool:
        return any(r.get("state") == "reserved" for r in (sim_st.get("reserved_attempts") or {}).values())

    if not include_inbox:
        return _has_reserved()

    task_dir = task_root_res / ".agents" / ".tasks" / task_id
    inbox_dir = task_dir / "inbox"

    items: List[Tuple[str, Optional[pathlib.Path], Optional[Dict[str, Any]]]] = []
    if inbox_dir.is_dir():
        for entry in sorted(inbox_dir.iterdir(), key=lambda p: p.name):
            if entry.name.endswith(".yml"):
                items.append((entry.name, entry, None))
    if virtual_insert is not None:
        vname, vcmd = virtual_insert
        items.append((vname, None, copy.deepcopy(vcmd)))
    items.sort(key=lambda x: x[0])

    seen_processed_ids: Set[str] = set(sim_st.get("processed_command_ids") or [])
    seen_rejected_ids: Set[str] = set()

    for cname, cpath, vcmd in items:
        if vcmd is not None:
            cmd = vcmd
        else:
            assert cpath is not None
            try:
                raw = dlc.read_regular_file_bytes_nonblocking(cpath, anchor_root=task_root_res)
                cmd = yaml.load(raw.decode("utf-8"), Loader=cv.UniqueKeyLoader)
                if not isinstance(cmd, dict):
                    continue
            except Exception:
                continue

        cid = str(cmd.get("command_id") or "")
        action = str(cmd.get("action") or "")
        srole = str(cmd.get("sender_role") or "")
        aid = cmd.get("target_assignment_id")
        sid = cmd.get("target_step_id")
        pref = cmd.get("payload_ref")

        if not cid or cid in seen_processed_ids:
            continue
        if cmd.get("task_id") != task_id:
            seen_rejected_ids.add(cid)
            continue

        if action == "handover":
            if (
                srole != "pm"
                or cmd.get("sender_client") not in cv.PM_CLIENTS
                or not cmd.get("sender_id")
                or not cmd.get("lease_id")
                or not _check_payload_ref_rule(action, pref, task_id, aid, strict_required=False)
            ):
                seen_rejected_ids.add(cid)
                continue
            cur_ep = int(sim_st["pm_lease"]["lease_epoch"])
            new_ep = cur_ep + 1
            sim_st["pm_lease"] = {
                "lease_id": str(cmd["lease_id"]),
                "lease_epoch": new_ep,
                "holder_client": str(cmd["sender_client"]),
                "holder_session_id": str(cmd["sender_id"]),
                "issued_at": _utc_now(),
            }
            for resv in (sim_st.get("reserved_attempts") or {}).values():
                if resv.get("state") == "reserved" and resv.get("authorized_by_role") == "pm":
                    resv["state"] = "cancelled"
            seen_processed_ids.add(cid)
            continue

        if not _check_payload_ref_rule(action, pref, task_id, aid, strict_required=False):
            seen_rejected_ids.add(cid)
            continue

        if action in {"submit_request", "request_complete", "pause_task", "resume_task", "abort_task"}:
            ok_l, _ = _verify_pm_cmd_lease(cmd, sim_st)
            if not ok_l:
                seen_rejected_ids.add(cid)
                continue
        elif action in {"submit_plan", "run_step"}:
            if srole != "skill_leader" or any(cmd.get(k) is not None for k in ("lease_id", "lease_epoch", "sender_client")):
                seen_rejected_ids.add(cid)
                continue
        elif action in {"approve_rerun", "execute_gate3"}:
            if srole == "pm":
                ok_l, _ = _verify_pm_cmd_lease(cmd, sim_st)
                if not ok_l:
                    seen_rejected_ids.add(cid)
                    continue
            elif srole == "skill_leader":
                if any(cmd.get(k) is not None for k in ("lease_id", "lease_epoch", "sender_client")):
                    seen_rejected_ids.add(cid)
                    continue
            else:
                seen_rejected_ids.add(cid)
                continue
        else:
            seen_rejected_ids.add(cid)
            continue

        try:
            if action == "submit_request":
                sim_req = cv.load_yaml_strict(task_dir / "task-request.yml")
                if cv.validate_task_request(sim_req):
                    seen_rejected_ids.add(cid)
                    continue
                new_rv = int(sim_req["request_version"])
                sim_st["request_version"] = new_rv
                sim_st["current_result_set"] = {"request_version": new_rv, "result_set_hash": None, "required_runs": []}
                sim_st["gate3_latest"] = None
                seen_processed_ids.add(cid)

            elif action == "submit_plan":
                if not aid:
                    seen_rejected_ids.add(cid)
                    continue
                pfile = task_dir / "assignments" / aid / "task-plan.yml"
                if not pfile.is_file():
                    seen_rejected_ids.add(cid)
                    continue
                pdoc = cv.load_yaml_strict(pfile)
                if cv.validate_task_plan(pdoc):
                    seen_rejected_ids.add(cid)
                    continue
                st_asg = next((a for a in sim_st.get("assignments", []) if a.get("assignment_id") == aid), None)
                if st_asg is None:
                    seen_rejected_ids.add(cid)
                    continue
                st_asg["plan_version"] = int(pdoc["plan_version"])
                if st_asg["status"] == "assigned":
                    st_asg["status"] = "planning"
                crs = sim_st.setdefault("current_result_set", {})
                existing_pairs = {(r["assignment_id"], r["step_id"]) for r in crs.get("required_runs", [])}
                for s in pdoc.get("steps", []):
                    if s.get("required", True) and (aid, s["step_id"]) not in existing_pairs:
                        crs.setdefault("required_runs", []).append({
                            "assignment_id": aid,
                            "step_id": s["step_id"],
                            "run_id": None,
                            "run_status": "queued",
                            "facts_verified": False,
                            "result_sha256": None,
                        })
                _recompute_result_set_hash_into_status(task_dir, sim_req, sim_st)
                seen_processed_ids.add(cid)

            elif action in {"run_step", "approve_rerun"}:
                if sim_st.get("task_status") in {"aborted", "completed"} or not aid or not sid:
                    seen_rejected_ids.add(cid)
                    continue
                st_asg = next((a for a in sim_st.get("assignments", []) if a.get("assignment_id") == aid), None)
                if st_asg is None:
                    seen_rejected_ids.add(cid)
                    continue
                pfile = task_dir / "assignments" / aid / "task-plan.yml"
                if not pfile.is_file():
                    seen_rejected_ids.add(cid)
                    continue
                pdoc = cv.load_yaml_strict(pfile)
                if cv.validate_task_plan(pdoc):
                    seen_rejected_ids.add(cid)
                    continue
                if not any(isinstance(s, dict) and s.get("step_id") == sid for s in pdoc.get("steps", [])):
                    seen_rejected_ids.add(cid)
                    continue
                new_rid = _allocate_next_run_id(task_dir, sim_st)
                existing_rkeys = sim_st.get("reserved_attempts") or {}
                key_prefix = f"{aid}:{sid}:{int(pdoc['plan_version'])}:"
                used_seqs = [
                    int(k.split(":")[-1])
                    for k in existing_rkeys.keys()
                    if k.startswith(key_prefix) and k.split(":")[-1].isdigit()
                ]
                attempt_n = max([int(st_asg.get("runs_used", 0)) + 1] + [s + 1 for s in used_seqs])
                rkey = f"{key_prefix}{attempt_n}"
                while rkey in existing_rkeys:
                    attempt_n += 1
                    rkey = f"{key_prefix}{attempt_n}"
                resv = {
                    "run_id": new_rid,
                    "state": "reserved",
                    "command_id": cid,
                    "request_version": int(cmd.get("request_version") or sim_st["request_version"]),
                    "authorized_by_role": srole,
                    "lease_id": cmd.get("lease_id") if srole == "pm" else None,
                    "lease_epoch": cmd.get("lease_epoch") if srole == "pm" else None,
                    "sender_id": cmd.get("sender_id") if srole == "pm" else None,
                    "sender_client": cmd.get("sender_client") if srole == "pm" else None,
                    "leader_skill": pdoc.get("leader_skill") if srole == "skill_leader" else None,
                    "assignment_id": aid,
                    "plan_version": int(pdoc["plan_version"]),
                    "run_token": f"{task_id}:{new_rid}",
                    "reserved_at": _utc_now(),
                    "dispatched_at": None,
                    "worker_ref": None,
                }
                ok_d, _ = cv.check_dispatch_allowed_from_contracts(resv, sim_req, sim_st)
                if not ok_d:
                    seen_rejected_ids.add(cid)
                    continue
                if action == "approve_rerun":
                    crs = sim_st.setdefault("current_result_set", {})
                    found = False
                    for r in crs.get("required_runs", []):
                        if r.get("assignment_id") == aid and r.get("step_id") == sid:
                            r["run_id"] = new_rid
                            r["run_status"] = "pending_rerun"
                            r["facts_verified"] = False
                            r["result_sha256"] = None
                            found = True
                    if not found:
                        crs.setdefault("required_runs", []).append({
                            "assignment_id": aid,
                            "step_id": sid,
                            "run_id": new_rid,
                            "run_status": "pending_rerun",
                            "facts_verified": False,
                            "result_sha256": None,
                        })
                    crs["result_set_hash"] = None
                sim_st.setdefault("reserved_attempts", {})[rkey] = resv
                seen_processed_ids.add(cid)

            elif action == "execute_gate3":
                if sim_st.get("task_status") in {"aborted", "completed"}:
                    seen_rejected_ids.add(cid)
                    continue
                cur_rs_hash = (sim_st.get("current_result_set") or {}).get("result_set_hash")
                exp_hash = cmd.get("expected_result_set_hash")
                if cmd.get("request_version") != sim_st.get("request_version") or not exp_hash or exp_hash != cur_rs_hash:
                    seen_rejected_ids.add(cid)
                    continue
                g3_ok, synth_ev_id = _gate3_readonly_preflight(repo_root_res, task_root_res, task_dir, sim_req, sim_st)
                sim_st["gate3_latest"] = {
                    "evidence_id": synth_ev_id,
                    "request_version": int(sim_req["request_version"]),
                    "result_set_hash": cur_rs_hash,
                    "overall_status": "pass" if g3_ok else "fail",
                    "executed_at": _utc_now(),
                }
                seen_processed_ids.add(cid)

            elif action == "request_complete":
                if sim_st.get("task_status") != "running":
                    seen_rejected_ids.add(cid)
                    continue
                ok_comp, _ = _verify_complete_transition_readonly(
                    task_root_res, repo_root_res, task_id, sim_req, sim_st, cmd
                )
                if ok_comp:
                    sim_st["task_status"] = "completed"
                    for a in sim_st.get("assignments", []):
                        if a.get("status") != "aborted":
                            a["status"] = "completed"
                    seen_processed_ids.add(cid)
                else:
                    seen_rejected_ids.add(cid)

            elif action == "pause_task":
                sim_st["task_status"] = "waiting_human"
                seen_processed_ids.add(cid)

            elif action == "resume_task":
                if sim_st.get("task_status") in {"aborted", "completed"}:
                    seen_rejected_ids.add(cid)
                    continue
                sim_req = cv.load_yaml_strict(task_dir / "task-request.yml")
                sim_st["request_version"] = int(sim_req["request_version"])
                sim_st["task_status"] = "running"
                seen_processed_ids.add(cid)

            elif action == "abort_task":
                sim_st["task_status"] = "aborted"
                for resv in (sim_st.get("reserved_attempts") or {}).values():
                    if resv.get("state") == "reserved":
                        resv["state"] = "cancelled"
                seen_processed_ids.add(cid)
        except Exception:
            # Cutoff point k: actual consumer would abort here, so evaluate reserved state at cutoff
            return _has_reserved()

    return _has_reserved()


def _has_pending_dispatch_work(task_dir: pathlib.Path, *, include_inbox: bool = False) -> bool:
    """Compatibility helper checking if status.yml or inbox/*.yml requires worker execution."""
    task_id = task_dir.name
    task_root_res = pathlib.Path(os.path.realpath(task_dir.parent.parent.parent))
    st_path = task_dir / "status.yml"
    req_path = task_dir / "task-request.yml"
    if not st_path.is_file():
        return False
    st_doc = cv.load_yaml_strict(st_path)
    if not include_inbox or not req_path.is_file():
        return any(resv.get("state") == "reserved" for resv in (st_doc.get("reserved_attempts") or {}).values())
    req_doc = cv.load_yaml_strict(req_path)
    return _batch_requires_worker_cmd_dryrun(
        task_root_res,
        REPO_ROOT_DEFAULT,
        task_id,
        req_doc,
        st_doc,
        include_inbox=True,
    )


_WIN_LOCK_OFFSET = 4096
_INPROC_LOCK_GUARD = threading.Lock()
_INPROC_LOCKS: Dict[str, threading.Lock] = {}


def _get_inproc_lock(lock_path: pathlib.Path) -> threading.Lock:
    key = str(lock_path.resolve())
    with _INPROC_LOCK_GUARD:
        lk = _INPROC_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _INPROC_LOCKS[key] = lk
        return lk


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_text(path: pathlib.Path, content: str) -> None:
    """Single atomic commit: write temp file -> flush -> fsync -> atomic replace -> dir fsync."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())
    for attempt in range(10):
        try:
            os.replace(tmp, path)
            break
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.01)
    # Best-effort directory fsync (POSIX guarantees durability; Windows raises PermissionError on dirs)
    try:
        dfd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


@contextlib.contextmanager
def pmo_lock(task_dir: pathlib.Path, timeout_sec: float = 10.0, stale_after_sec: float = 300.0) -> Iterator[pathlib.Path]:
    """Cross-platform OS kernel exclusive lock (flock / msvcrt.locking) + in-process mutex on .pmo.lock."""
    del stale_after_sec  # OS kernel releases file locks immediately upon holder crash/exit
    task_dir.mkdir(parents=True, exist_ok=True)
    lock_path = task_dir / ".pmo.lock"
    deadline = time.monotonic() + timeout_sec
    inproc_lk = _get_inproc_lock(lock_path)

    while not inproc_lk.acquire(blocking=False):
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out acquiring {lock_path}")
        time.sleep(0.01)

    fd: Optional[int] = None
    os_locked = False
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        while True:
            try:
                if os.name == "nt":
                    os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os_locked = True
                break
            except (BlockingIOError, OSError):
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out acquiring {lock_path}")
                time.sleep(0.015)

        # Write owner diagnostic metadata while keeping byte 0 stably locked on Windows/POSIX
        meta = f"L pid={os.getpid()} ts={_utc_now()}\n".encode("utf-8")
        if os.name != "nt":
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, meta)
        else:
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, meta)
            os.ftruncate(fd, len(meta))

        yield lock_path
    finally:
        try:
            if fd is not None:
                if os_locked:
                    try:
                        if os.name == "nt":
                            os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
                            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                        else:
                            fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                try:
                    os.close(fd)
                except OSError:
                    pass
        finally:
            inproc_lk.release()


def _load_events(task_dir: pathlib.Path) -> List[Dict[str, Any]]:
    ep = task_dir / "events.jsonl"
    if not ep.is_file():
        return []
    out: List[Dict[str, Any]] = []
    for line in ep.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s:
            out.append(json.loads(s))
    return out


def append_event_locked(
    task_dir: pathlib.Path,
    *,
    task_id: str,
    event_type: str,
    severity: str,
    summary: str,
    request_version: int,
    assignment_id: Optional[str] = None,
    run_id: Optional[str] = None,
    lease_id: Optional[str] = None,
    lease_epoch: Optional[int] = None,
    attempted_lease_id: Optional[str] = None,
    attempted_lease_epoch: Optional[int] = None,
    evidence_ref: Optional[str] = None,
) -> Dict[str, Any]:
    existing = _load_events(task_dir)
    next_seq = (existing[-1]["seq"] + 1) if existing else 1
    ev = {
        "seq": next_seq,
        "timestamp": _utc_now(),
        "task_id": task_id,
        "event_type": event_type,
        "severity": severity,
        "request_version": int(request_version),
        "assignment_id": assignment_id,
        "run_id": run_id,
        "lease_id": lease_id,
        "lease_epoch": lease_epoch,
        "attempted_lease_id": attempted_lease_id,
        "attempted_lease_epoch": attempted_lease_epoch,
        "summary": summary,
        "evidence_ref": evidence_ref,
    }
    ep = task_dir / "events.jsonl"
    with open(ep, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    return ev


def _save_status_locked(task_dir: pathlib.Path, status_doc: Dict[str, Any]) -> None:
    status_doc["updated_at"] = _utc_now()
    atomic_write_text(task_dir / "status.yml", yaml.safe_dump(status_doc, sort_keys=False, allow_unicode=True))


def _derive_expected_required_keys(task_dir: pathlib.Path, req_doc: Dict[str, Any]) -> Tuple[List[Tuple[str, str]], Dict[Tuple[str, str], List[str]]]:
    keys: List[Tuple[str, str]] = []
    checks_by_key: Dict[Tuple[str, str], List[str]] = {}
    for asg in req_doc.get("assignments", []):
        if not asg.get("required", True):
            continue
        aid = asg["assignment_id"]
        ppath = task_dir / "assignments" / aid / "task-plan.yml"
        if not ppath.is_file():
            continue
        pdoc = cv.load_yaml_strict(ppath)
        for st in pdoc.get("steps", []):
            if not st.get("required", True):
                continue
            sid = st["step_id"]
            k = (aid, sid)
            keys.append(k)
            checks_by_key[k] = sorted({"scope_and_lint"} | set(st.get("verification", {}).get("checks", [])))
    return keys, checks_by_key


def _recompute_result_set_hash_into_status(task_dir: pathlib.Path, req_doc: Dict[str, Any], st_doc: Dict[str, Any]) -> Optional[str]:
    crs = st_doc.setdefault("current_result_set", {})
    crs["request_version"] = int(req_doc["request_version"])
    req_runs = crs.setdefault("required_runs", [])
    expected_keys, _ = _derive_expected_required_keys(task_dir, req_doc)
    if not expected_keys:
        crs["result_set_hash"] = None
        return None
    rs_hash = cv.compute_result_set_hash(req_runs, expected_required_keys=set(expected_keys))
    crs["result_set_hash"] = rs_hash
    return rs_hash


def _allocate_next_run_id(task_dir: pathlib.Path, st_doc: Dict[str, Any]) -> str:
    used: set[int] = set()
    for rv in (st_doc.get("reserved_attempts") or {}).values():
        rid = rv.get("run_id", "")
        if isinstance(rid, str) and rid.startswith("RUN-") and rid[4:].isdigit():
            used.add(int(rid[4:]))
    runs_dir = task_dir / "runs"
    if runs_dir.is_dir():
        for child in runs_dir.iterdir():
            if child.name.startswith("RUN-") and child.name[4:].isdigit():
                used.add(int(child.name[4:]))
    n = (max(used) + 1) if used else 1
    return f"RUN-{n:03d}"


def sync_board_observed_locked(task_dir: pathlib.Path, status_doc: Dict[str, Any], assignment_id: str) -> Optional[pathlib.Path]:
    """Update ONLY board.yml:observed_actuals (preserving absolute_rules_ref, declared_plan, issues)."""
    bpath = task_dir / "assignments" / assignment_id / "board.yml"
    if not bpath.is_file():
        return None
    bdoc = cv.load_yaml_strict(bpath)

    obs_items: List[Dict[str, Any]] = []
    # Map latest observed attempts & result.yml per step (NEVER emit pending_rerun into ObservedRunStatus)
    by_step: Dict[str, Dict[str, Any]] = {}
    for _, resv in sorted((status_doc.get("reserved_attempts") or {}).items()):
        if resv.get("assignment_id") != assignment_id:
            continue
        # Key format <aid>:<sid>:<plan_ver>:<attempt>
        parts = _.split(":")
        sid = parts[1] if len(parts) >= 2 else "STEP-01"
        rid = resv.get("run_id")
        rstate = resv.get("state")
        res_file = task_dir / "runs" / str(rid) / "result.yml"
        if res_file.is_file():
            rdoc = cv.load_yaml_strict(res_file)
            facts = rdoc.get("facts", {})
            by_step[sid] = {
                "step_id": sid,
                "latest_run_id": rid,
                "actual_start": facts.get("started_at"),
                "actual_end": facts.get("finished_at"),
                "observed_status": facts.get("run_status", "unobservable"),
                "progress_evidence_ref": f".agents/.tasks/{status_doc['task_id']}/runs/{rid}/result.yml",
                "long_running_build_heartbeat": None,
            }
        elif rstate == "dispatched":
            by_step[sid] = {
                "step_id": sid,
                "latest_run_id": rid,
                "actual_start": resv.get("dispatched_at"),
                "actual_end": None,
                "observed_status": "running",
                "progress_evidence_ref": f".agents/.tasks/{status_doc['task_id']}/runs/{rid}/.runner.pid",
                "long_running_build_heartbeat": None,
            }
        elif rstate == "reserved":
            by_step[sid] = {
                "step_id": sid,
                "latest_run_id": rid,
                "actual_start": None,
                "actual_end": None,
                "observed_status": "queued",
                "progress_evidence_ref": f".agents/.tasks/{status_doc['task_id']}/status.yml",
                "long_running_build_heartbeat": None,
            }

    # Preserve existing long_running_build_heartbeat if previously set for active step
    prev_hb = {
        item.get("step_id"): item.get("long_running_build_heartbeat")
        for item in (bdoc.get("observed_actuals") or {}).get("items", [])
        if isinstance(item, dict) and item.get("step_id")
    }
    for sid in sorted(by_step.keys()):
        item = by_step[sid]
        if prev_hb.get(sid) and not item.get("long_running_build_heartbeat"):
            item["long_running_build_heartbeat"] = prev_hb[sid]
        obs_items.append(item)

    bdoc["observed_actuals"] = {
        "updated_by": "pmo",
        "updated_at": _utc_now(),
        "items": obs_items,
    }
    atomic_write_text(bpath, yaml.safe_dump(bdoc, sort_keys=False, allow_unicode=True))
    return bpath


def init_task(
    task_root: pathlib.Path,
    task_id: str,
    *,
    lease_id: str = "LEASE-20261206T000000Z-pm01",
    holder_client: str = "antigravity",
    holder_session_id: str = "session-001",
) -> pathlib.Path:
    """Initialize status.yml, events.jsonl, inbox/, and board.yml scaffolds from task-request.yml."""
    task_dir = task_root.resolve() / ".agents" / ".tasks" / task_id
    req_doc = cv.load_yaml_strict(task_dir / "task-request.yml")
    errs = cv.validate_task_request(req_doc)
    if errs:
        raise ValueError(f"Invalid task-request.yml: {'; '.join(errs)}")

    with pmo_lock(task_dir):
        if (task_dir / "status.yml").is_file():
            raise FileExistsError(f"status.yml already exists under {task_dir}")
        (task_dir / "inbox").mkdir(parents=True, exist_ok=True)
        (task_dir / "evidence").mkdir(parents=True, exist_ok=True)
        now = _utc_now()
        assignments_st: List[Dict[str, Any]] = []
        for asg in req_doc.get("assignments", []):
            aid = asg["assignment_id"]
            max_runs = min(4, int((asg.get("budget") or {}).get("max_runs", 4)))
            assignments_st.append({
                "assignment_id": aid,
                "status": "assigned",
                "plan_version": 1,
                "runs_used": 0,
                "max_runs": max_runs,
                "active_run_id": None,
                "latest_run_id": None,
                "no_progress_streak": 0,
            })
            bdir = task_dir / "assignments" / aid
            bdir.mkdir(parents=True, exist_ok=True)
            bpath = bdir / "board.yml"
            if not bpath.is_file():
                bdoc = {
                    "schema_version": "1.0",
                    "task_id": task_id,
                    "request_version": int(req_doc["request_version"]),
                    "assignment_id": aid,
                    "leader_skill": asg["skill_name"],
                    "absolute_rules_ref": {
                        "harness_readme_commit": "UNSET_COMMIT_SHA",
                        "requirements_doc": "docs/harness-requirements.md@v3.1",
                        "prohibited_summary": list(req_doc.get("prohibited") or []),
                    },
                    "declared_plan": {"plan_version": 1, "updated_at": now, "items": []},
                    "observed_actuals": {"updated_by": "pmo", "updated_at": now, "items": []},
                    "issues": [],
                }
                atomic_write_text(bpath, yaml.safe_dump(bdoc, sort_keys=False, allow_unicode=True))

        status_doc: Dict[str, Any] = {
            "schema_version": "1.0",
            "task_id": task_id,
            "request_version": int(req_doc["request_version"]),
            "updated_at": now,
            "task_status": "running",
            "pause_reason": None,
            "resume_precondition": None,
            "pm_lease": {
                "lease_id": lease_id,
                "lease_epoch": 1,
                "holder_client": holder_client,
                "holder_session_id": holder_session_id,
                "issued_at": now,
            },
            "pm_cursors": {holder_session_id: 0},
            "usage": {"wall_minutes_elapsed": 0, "runs_total": 0, "external_calls_used": 0},
            "assignments": assignments_st,
            "current_result_set": {
                "request_version": int(req_doc["request_version"]),
                "result_set_hash": None,
                "required_runs": [],
            },
            "gate3_latest": None,
            "processed_command_ids": [],
            "reserved_attempts": {},
        }
        _save_status_locked(task_dir, status_doc)
        append_event_locked(
            task_dir,
            task_id=task_id,
            event_type="handover_completed",
            severity="info",
            summary=f"PM lease initialized for {holder_client} {holder_session_id}",
            request_version=int(req_doc["request_version"]),
            lease_id=lease_id,
            lease_epoch=1,
        )
    return task_dir / "status.yml"


def _verify_pm_cmd_lease(cmd: Dict[str, Any], st_doc: Dict[str, Any]) -> Tuple[bool, str]:
    pl = st_doc.get("pm_lease") or {}
    if cmd.get("sender_role") != "pm":
        return False, "pm_role_required"
    if (
        cmd.get("lease_id") != pl.get("lease_id")
        or cmd.get("lease_epoch") != pl.get("lease_epoch")
        or cmd.get("sender_id") != pl.get("holder_session_id")
        or cmd.get("sender_client") != pl.get("holder_client")
    ):
        return False, "stale_or_invalid_pm_lease"
    return True, "ok"


def _execute_gate3_internal(repo_root: pathlib.Path, task_root: pathlib.Path, task_dir: pathlib.Path, req_doc: Dict[str, Any], st_doc: Dict[str, Any]) -> Tuple[bool, str, Dict[str, Any]]:
    """Run Gate 3 verification (delegating to scripts/stop_gate.py if present, else canonical check)."""
    stop_gate_path = SCRIPT_DIR / "stop_gate.py"
    if stop_gate_path.is_file():
        import stop_gate as sg  # noqa: E402
        return sg.execute_gate3(repo_root=repo_root, task_root=task_root, task_id=req_doc["task_id"], req_doc=req_doc, st_doc=st_doc)

    # Canonical Gate 3 evidence builder (used before Step 6 deploys standalone stop_gate.py)
    task_id = req_doc["task_id"]
    req_ver = int(req_doc["request_version"])
    expected_keys, needed_checks_by_key = _derive_expected_required_keys(task_dir, req_doc)
    crs = st_doc.get("current_result_set") or {}
    req_runs = crs.get("required_runs") or []
    rs_hash = cv.compute_result_set_hash(req_runs, expected_required_keys=set(expected_keys)) if expected_keys else None

    findings: List[Dict[str, Any]] = []
    evaluated_runs: List[Dict[str, Any]] = []
    evaluated_checks: List[Dict[str, Any]] = []
    check_schema = json.loads((repo_root / "templates" / "check.schema.json").read_text(encoding="utf-8"))

    if rs_hash is None:
        findings.append({"severity": "error", "code": "RESULT_SET_INCOMPLETE", "message": "Required result set incomplete or pending_rerun"})
    else:
        for r in req_runs:
            aid, sid, rid = r["assignment_id"], r["step_id"], r["run_id"]
            evaluated_runs.append({
                "assignment_id": aid,
                "step_id": sid,
                "run_id": rid,
                "result_sha256": r["result_sha256"],
            })
            res_doc = cv.load_yaml_strict(task_dir / "runs" / rid / "result.yml")
            refs = {c["check_name"]: c for c in res_doc["facts"].get("check_refs", [])}
            for cname in needed_checks_by_key.get((aid, sid), []):
                ref = refs.get(cname)
                if not ref or ref.get("status") != "pass":
                    findings.append({"severity": "error", "code": "MISSING_REQUIRED_CHECK", "message": f"{aid}:{sid}:{cname} missing/failed"})
                    continue
                cpath = task_root / ref["path"]
                if not cpath.is_file():
                    findings.append({"severity": "error", "code": "CHECK_FILE_MISSING", "message": ref["path"]})
                    continue
                cobj = json.loads(cpath.read_text(encoding="utf-8"))
                cerrs = cv.validate_check_output(cobj, check_schema)
                if cerrs or cobj.get("status") != "pass":
                    findings.append({"severity": "error", "code": "CHECK_SCHEMA_OR_STATUS_FAIL", "message": f"{cname}: {cerrs}"})
                    continue
                evaluated_checks.append({
                    "check_name": cname,
                    "assignment_id": aid,
                    "step_id": sid,
                    "run_id": rid,
                    "status": "pass",
                    "path": ref["path"],
                })

    overall = "pass" if not findings else "fail"
    ev_id = f"GATE3-{int(time.time())}-{uuid.uuid4().hex[:4]}"
    ev_doc = {
        "schema_version": "1.0",
        "evidence_id": ev_id,
        "task_id": task_id,
        "request_version": req_ver,
        "result_set_hash": rs_hash,
        "executed_by": "pmo",
        "tool_id": "stop_gate",
        "tool_version": "1.0.0",
        "executed_at": _utc_now(),
        "overall_status": overall,
        "checks": {
            "scope": overall,
            "jev_gate": "pass",
            "review_claim": overall,
            "lint": overall,
        },
        "evaluated_runs": evaluated_runs,
        "evaluated_checks": evaluated_checks,
        "findings": findings,
    }
    ev_path = task_dir / "evidence" / f"gate3-{ev_id}.json"
    atomic_write_text(ev_path, json.dumps(ev_doc, indent=2, ensure_ascii=False) + "\n")
    st_doc["gate3_latest"] = {
        "evidence_id": ev_id,
        "request_version": req_ver,
        "result_set_hash": rs_hash,
        "overall_status": overall,
        "executed_at": ev_doc["executed_at"],
    }
    return (overall == "pass"), f"gate3_{overall}:{ev_id}", ev_doc


def _process_inbox_locked(
    task_root_res: pathlib.Path,
    repo_root_res: pathlib.Path,
    task_id: str,
) -> Tuple[List[Dict[str, Any]], bool]:
    """Process inbox/*.yml inside caller-held .pmo.lock; returns (outcomes, should_dispatch)."""
    task_dir = _ensure_non_symlink_task_paths(task_root_res, task_id)
    inbox_dir = task_dir / "inbox"
    proc_dir = inbox_dir / "processed"
    rej_dir = inbox_dir / "rejected"
    inbox_dir.mkdir(exist_ok=True)
    proc_dir.mkdir(exist_ok=True)
    rej_dir.mkdir(exist_ok=True)
    _ensure_non_symlink_task_paths(task_root_res, task_id)

    check_schema = json.loads((repo_root_res / "templates" / "check.schema.json").read_text(encoding="utf-8"))
    req_doc = cv.load_yaml_strict(task_dir / "task-request.yml")
    st_doc = cv.load_yaml_strict(task_dir / "status.yml")

    outcomes: List[Dict[str, Any]] = []
    cmd_files = sorted(
        (p for p in inbox_dir.iterdir() if p.name.endswith(".yml")),
        key=lambda p: p.name,
    )
    seen_processed_ids: Set[str] = set(st_doc.get("processed_command_ids") or [])
    seen_rejected_ids: Set[str] = set()

    for cpath in cmd_files:
        _ensure_non_symlink_task_paths(task_root_res, task_id)
        cmd_rel = f".agents/.tasks/{task_id}/inbox/{cpath.name}"

        try:
            raw_bytes = dlc.read_regular_file_bytes_nonblocking(cpath, anchor_root=task_root_res)
            if raw_bytes.startswith(b"\xef\xbb\xbf"):
                raise ValueError("utf8_bom_forbidden")
            cmd = yaml.load(raw_bytes.decode("utf-8"), Loader=cv.UniqueKeyLoader)
            if not isinstance(cmd, dict):
                raise ValueError("inbox_command_must_be_mapping")
        except (dlc.NonRegularFileError, UnicodeDecodeError, cv.DuplicateKeyError, yaml.YAMLError, ValueError, OSError) as exc:
            reason = f"malformed_inbox_command:{exc}"
            append_event_locked(
                task_dir,
                task_id=task_id,
                event_type="pm_command_rejected",
                severity="warn",
                summary=f"Inbox file {cpath.name} rejected: {reason}",
                request_version=int(st_doc["request_version"]),
                lease_id=st_doc.get("pm_lease", {}).get("lease_id"),
                lease_epoch=st_doc.get("pm_lease", {}).get("lease_epoch"),
                evidence_ref=cmd_rel,
            )
            _archive_inbox_file_locked(cpath, rej_dir)
            outcomes.append({"command_id": "", "action": "", "accepted": False, "reason": reason})
            continue

        cid = str(cmd.get("command_id") or "")
        action = str(cmd.get("action") or "")
        srole = str(cmd.get("sender_role") or "")
        aid = cmd.get("target_assignment_id")
        sid = cmd.get("target_step_id")
        pref = cmd.get("payload_ref")

        def _reject(reason: str, ev_type: str = "pm_command_rejected") -> None:
            if cid:
                seen_rejected_ids.add(cid)
            append_event_locked(
                task_dir, task_id=task_id, event_type=ev_type, severity="warn",
                summary=f"{action} rejected ({cid}): {reason}",
                request_version=int(st_doc["request_version"]),
                assignment_id=aid if isinstance(aid, str) else None,
                lease_id=st_doc.get("pm_lease", {}).get("lease_id"),
                lease_epoch=st_doc.get("pm_lease", {}).get("lease_epoch"),
                attempted_lease_id=cmd.get("lease_id") if isinstance(cmd.get("lease_id"), str) else None,
                attempted_lease_epoch=cmd.get("lease_epoch") if isinstance(cmd.get("lease_epoch"), int) and not isinstance(cmd.get("lease_epoch"), bool) else None,
                evidence_ref=cmd_rel,
            )
            _archive_inbox_file_locked(cpath, rej_dir)
            outcomes.append({"command_id": cid, "action": action, "accepted": False, "reason": reason})

        if not isinstance(cmd.get("command_id"), str) or not cid:
            _reject("missing_or_invalid_command_id")
            continue

        if cid in seen_processed_ids:
            _archive_inbox_file_locked(cpath, proc_dir)
            outcomes.append({"command_id": cid, "accepted": False, "reason": "duplicate_command_ignored"})
            continue

        if cmd.get("task_id") != task_id:
            _reject("task_id_mismatch")
            continue

        # Action x sender_role matrix (README §5.2)
        if action == "handover":
            if (
                srole != "pm"
                or cmd.get("sender_client") not in cv.PM_CLIENTS
                or not isinstance(cmd.get("sender_id"), str)
                or not cmd.get("sender_id")
                or not isinstance(cmd.get("lease_id"), str)
                or not cmd.get("lease_id")
            ):
                _reject("invalid_handover_credentials")
                continue
            if not _check_payload_ref_rule(action, pref, task_id, aid, strict_required=False):
                _reject("invalid_payload_ref")
                continue
            cur_ep = int(st_doc["pm_lease"]["lease_epoch"])
            new_ep = cur_ep + 1
            new_lid = str(cmd["lease_id"])
            new_sid = str(cmd["sender_id"])
            new_cli = str(cmd["sender_client"])
            now = _utc_now()
            st_doc["pm_lease"] = {
                "lease_id": new_lid,
                "lease_epoch": new_ep,
                "holder_client": new_cli,
                "holder_session_id": new_sid,
                "issued_at": now,
            }
            st_doc.setdefault("pm_cursors", {}).setdefault(new_sid, 0)
            for rkey, resv in sorted((st_doc.get("reserved_attempts") or {}).items()):
                if resv.get("state") == "reserved" and resv.get("authorized_by_role") == "pm":
                    resv["state"] = "cancelled"
                    append_event_locked(
                        task_dir, task_id=task_id, event_type="pm_command_rejected", severity="warn",
                        summary=f"Reserved run {rkey} cancelled after handover (lease_epoch={new_ep})",
                        request_version=int(st_doc["request_version"]),
                        assignment_id=resv.get("assignment_id"),
                        run_id=resv.get("run_id"),
                        lease_id=new_lid,
                        lease_epoch=new_ep,
                        attempted_lease_id=resv.get("lease_id"),
                        attempted_lease_epoch=resv.get("lease_epoch"),
                        evidence_ref=cmd_rel,
                    )
            st_doc.setdefault("processed_command_ids", []).append(cid)
            seen_processed_ids.add(cid)
            _save_status_locked(task_dir, st_doc)
            append_event_locked(
                task_dir, task_id=task_id, event_type="handover_completed", severity="info",
                summary=f"PM handover to {new_cli} {new_sid} (epoch={new_ep})",
                request_version=int(st_doc["request_version"]),
                lease_id=new_lid, lease_epoch=new_ep, evidence_ref=cmd_rel,
            )
            _archive_inbox_file_locked(cpath, proc_dir)
            outcomes.append({"command_id": cid, "action": action, "accepted": True, "lease_epoch": new_ep})
            continue

        if not _check_payload_ref_rule(action, pref, task_id, aid if isinstance(aid, str) else None, strict_required=False):
            _reject("invalid_payload_ref")
            continue

        if action in {"submit_request", "request_complete", "pause_task", "resume_task", "abort_task"}:
            ok_l, l_msg = _verify_pm_cmd_lease(cmd, st_doc)
            if not ok_l:
                _reject(l_msg)
                continue
        elif action in {"submit_plan", "run_step"}:
            if srole != "skill_leader" or any(cmd.get(k) is not None for k in ("lease_id", "lease_epoch", "sender_client")):
                _reject("leader_action_must_omit_pm_lease")
                continue
        elif action in {"approve_rerun", "execute_gate3"}:
            if srole == "pm":
                ok_l, l_msg = _verify_pm_cmd_lease(cmd, st_doc)
                if not ok_l:
                    _reject(l_msg)
                    continue
            elif srole == "skill_leader":
                if any(cmd.get(k) is not None for k in ("lease_id", "lease_epoch", "sender_client")):
                    _reject("leader_action_must_omit_pm_lease")
                    continue
            else:
                _reject(f"forbidden_role_for_{action}:{srole}")
                continue
        else:
            _reject(f"unsupported_action:{action}")
            continue

        # Dispatch by action
        if action == "submit_request":
            req_doc = cv.load_yaml_strict(task_dir / "task-request.yml")
            rerrs = cv.validate_task_request(req_doc)
            if rerrs:
                _reject(f"invalid_task_request:{';'.join(rerrs)}")
                continue
            new_rv = int(req_doc["request_version"])
            st_doc["request_version"] = new_rv
            st_doc["current_result_set"] = {"request_version": new_rv, "result_set_hash": None, "required_runs": []}
            st_doc["gate3_latest"] = None
            st_doc.setdefault("processed_command_ids", []).append(cid)
            seen_processed_ids.add(cid)
            _save_status_locked(task_dir, st_doc)
            _archive_inbox_file_locked(cpath, proc_dir)
            outcomes.append({"command_id": cid, "action": action, "accepted": True})

        elif action == "submit_plan":
            if not isinstance(aid, str) or not aid:
                _reject("missing_target_assignment_id")
                continue
            st_asg = next((a for a in st_doc.get("assignments", []) if a.get("assignment_id") == aid), None)
            if st_asg is None:
                _reject(f"unknown_assignment:{aid}")
                continue
            pfile = task_dir / "assignments" / aid / "task-plan.yml"
            if not pfile.is_file():
                _reject(f"missing_plan:{pfile}")
                continue
            try:
                pdoc = cv.load_yaml_strict(pfile)
            except Exception as exc:
                _reject(f"invalid_task_plan:{exc}")
                continue
            perrs = cv.validate_task_plan(pdoc)
            if perrs:
                _reject(f"invalid_task_plan:{';'.join(perrs)}")
                continue
            st_asg["plan_version"] = int(pdoc["plan_version"])
            if st_asg["status"] == "assigned":
                st_asg["status"] = "planning"
            crs = st_doc.setdefault("current_result_set", {})
            existing_pairs = {(r["assignment_id"], r["step_id"]) for r in crs.get("required_runs", [])}
            for s in pdoc.get("steps", []):
                if s.get("required", True) and (aid, s["step_id"]) not in existing_pairs:
                    crs.setdefault("required_runs", []).append({
                        "assignment_id": aid,
                        "step_id": s["step_id"],
                        "run_id": None,
                        "run_status": "queued",
                        "facts_verified": False,
                        "result_sha256": None,
                    })
            _recompute_result_set_hash_into_status(task_dir, req_doc, st_doc)
            st_doc.setdefault("processed_command_ids", []).append(cid)
            seen_processed_ids.add(cid)
            _save_status_locked(task_dir, st_doc)
            _archive_inbox_file_locked(cpath, proc_dir)
            outcomes.append({"command_id": cid, "action": action, "accepted": True})

        elif action in {"run_step", "approve_rerun"}:
            if st_doc.get("task_status") in {"aborted", "completed"}:
                _reject(f"task_in_terminal_state:{st_doc.get('task_status')}")
                continue
            if not isinstance(aid, str) or not aid or not isinstance(sid, str) or not sid:
                _reject("missing_target_assignment_or_step")
                continue
            st_asg = next((a for a in st_doc.get("assignments", []) if a.get("assignment_id") == aid), None)
            if st_asg is None:
                _reject(f"unknown_assignment:{aid}")
                continue
            pfile = task_dir / "assignments" / aid / "task-plan.yml"
            if not pfile.is_file():
                _reject(f"missing_plan:{pfile}")
                continue
            try:
                pdoc = cv.load_yaml_strict(pfile)
            except Exception as exc:
                _reject(f"invalid_task_plan:{exc}")
                continue
            perrs = cv.validate_task_plan(pdoc)
            if perrs:
                _reject(f"invalid_task_plan:{';'.join(perrs)}")
                continue
            if not any(isinstance(s, dict) and s.get("step_id") == sid for s in pdoc.get("steps", [])):
                _reject(f"unknown_step:{sid}")
                continue
            new_rid = _allocate_next_run_id(task_dir, st_doc)
            existing_rkeys = st_doc.get("reserved_attempts") or {}
            key_prefix = f"{aid}:{sid}:{int(pdoc['plan_version'])}:"
            used_seqs = [
                int(k.split(":")[-1])
                for k in existing_rkeys.keys()
                if k.startswith(key_prefix) and k.split(":")[-1].isdigit()
            ]
            attempt_n = max([int(st_asg.get("runs_used", 0)) + 1] + [s + 1 for s in used_seqs])
            rkey = f"{key_prefix}{attempt_n}"
            while rkey in existing_rkeys:
                attempt_n += 1
                rkey = f"{key_prefix}{attempt_n}"
            resv = {
                "run_id": new_rid,
                "state": "reserved",
                "command_id": cid,
                "request_version": int(cmd.get("request_version") or st_doc["request_version"]),
                "authorized_by_role": srole,
                "lease_id": cmd.get("lease_id") if srole == "pm" else None,
                "lease_epoch": cmd.get("lease_epoch") if srole == "pm" else None,
                "sender_id": cmd.get("sender_id") if srole == "pm" else None,
                "sender_client": cmd.get("sender_client") if srole == "pm" else None,
                "leader_skill": pdoc.get("leader_skill") if srole == "skill_leader" else None,
                "assignment_id": aid,
                "plan_version": int(pdoc["plan_version"]),
                "run_token": f"{task_id}:{new_rid}",
                "reserved_at": _utc_now(),
                "dispatched_at": None,
                "worker_ref": None,
            }
            ok_d, d_reason = cv.check_dispatch_allowed_from_contracts(resv, req_doc, st_doc)
            if not ok_d:
                _reject(d_reason, ev_type="budget_exceeded" if "budget" in d_reason or "limit" in d_reason else "pm_command_rejected")
                continue

            if action == "approve_rerun":
                crs = st_doc.setdefault("current_result_set", {})
                found = False
                for r in crs.get("required_runs", []):
                    if r.get("assignment_id") == aid and r.get("step_id") == sid:
                        r["run_id"] = new_rid
                        r["run_status"] = "pending_rerun"
                        r["facts_verified"] = False
                        r["result_sha256"] = None
                        found = True
                if not found:
                    crs.setdefault("required_runs", []).append({
                        "assignment_id": aid,
                        "step_id": sid,
                        "run_id": new_rid,
                        "run_status": "pending_rerun",
                        "facts_verified": False,
                        "result_sha256": None,
                    })
                crs["result_set_hash"] = None

            st_doc.setdefault("reserved_attempts", {})[rkey] = resv
            st_doc.setdefault("processed_command_ids", []).append(cid)
            seen_processed_ids.add(cid)
            _save_status_locked(task_dir, st_doc)
            sync_board_observed_locked(task_dir, st_doc, aid)
            if action == "approve_rerun":
                append_event_locked(
                    task_dir, task_id=task_id, event_type="rerun_invalidated", severity="info",
                    summary=f"Rerun approved for {aid}:{sid} ({new_rid}); prior result_set_hash invalidated",
                    request_version=int(st_doc["request_version"]), assignment_id=aid, run_id=new_rid,
                    evidence_ref=cmd_rel,
                )
            _archive_inbox_file_locked(cpath, proc_dir)
            outcomes.append({"command_id": cid, "action": action, "accepted": True, "run_id": new_rid, "reservation_key": rkey})

        elif action == "execute_gate3":
            if st_doc.get("task_status") in {"aborted", "completed"}:
                _reject(f"task_in_terminal_state:{st_doc.get('task_status')}")
                continue
            cur_rs_hash = (st_doc.get("current_result_set") or {}).get("result_set_hash")
            exp_hash = cmd.get("expected_result_set_hash")
            if cmd.get("request_version") != st_doc.get("request_version") or not exp_hash or exp_hash != cur_rs_hash:
                _reject(f"gate3_precondition_mismatch:req_ver={cmd.get('request_version')},exp_hash={exp_hash}")
                continue
            g3_ok, g3_msg, g3_doc = _execute_gate3_internal(repo_root_res, task_root_res, task_dir, req_doc, st_doc)
            st_doc.setdefault("processed_command_ids", []).append(cid)
            seen_processed_ids.add(cid)
            _save_status_locked(task_dir, st_doc)
            append_event_locked(
                task_dir, task_id=task_id, event_type="gate3_executed",
                severity="info" if g3_ok else "warn",
                summary=f"Gate3 executed ({g3_doc['evidence_id']}): overall_status={g3_doc['overall_status']} (not completed yet)",
                request_version=int(st_doc["request_version"]),
                evidence_ref=f".agents/.tasks/{task_id}/evidence/gate3-{g3_doc['evidence_id']}.json",
            )
            _archive_inbox_file_locked(cpath, proc_dir)
            outcomes.append({"command_id": cid, "action": action, "accepted": True, "gate3_ok": g3_ok, "evidence_id": g3_doc["evidence_id"]})

        elif action == "request_complete":
            if st_doc.get("task_status") != "running":
                _reject(f"cannot_complete_from_status:{st_doc.get('task_status')}")
                continue
            ok_comp, c_reason = cv.verify_complete_transition(
                task_root_res, task_id, cmd_rel, ["scope_and_lint"], check_schema
            )
            if not ok_comp:
                _reject(c_reason)
                continue
            st_doc["task_status"] = "completed"
            for a in st_doc.get("assignments", []):
                if a.get("status") != "aborted":
                    a["status"] = "completed"
            st_doc.setdefault("processed_command_ids", []).append(cid)
            seen_processed_ids.add(cid)
            _save_status_locked(task_dir, st_doc)
            append_event_locked(
                task_dir, task_id=task_id, event_type="task_completed", severity="info",
                summary=f"Task {task_id} completed after all 6 mechanical conditions verified",
                request_version=int(st_doc["request_version"]),
                lease_id=st_doc["pm_lease"]["lease_id"], lease_epoch=st_doc["pm_lease"]["lease_epoch"],
                evidence_ref=cmd_rel,
            )
            _archive_inbox_file_locked(cpath, proc_dir)
            outcomes.append({"command_id": cid, "action": action, "accepted": True, "task_status": "completed"})

        elif action == "pause_task":
            st_doc["task_status"] = "waiting_human"
            st_doc["pause_reason"] = str(cmd.get("pause_reason") or "pm_paused")
            st_doc.setdefault("processed_command_ids", []).append(cid)
            seen_processed_ids.add(cid)
            _save_status_locked(task_dir, st_doc)
            append_event_locked(
                task_dir, task_id=task_id, event_type="task_paused", severity="info",
                summary=f"Task paused by PM ({cid})", request_version=int(st_doc["request_version"]),
                evidence_ref=cmd_rel,
            )
            _archive_inbox_file_locked(cpath, proc_dir)
            outcomes.append({"command_id": cid, "action": action, "accepted": True})

        elif action == "resume_task":
            if st_doc.get("task_status") in {"aborted", "completed"}:
                _reject(f"cannot_resume_terminal_state:{st_doc.get('task_status')}")
                continue
            req_doc = cv.load_yaml_strict(task_dir / "task-request.yml")
            st_doc["request_version"] = int(req_doc["request_version"])
            st_doc["task_status"] = "running"
            st_doc["pause_reason"] = None
            st_doc.setdefault("processed_command_ids", []).append(cid)
            seen_processed_ids.add(cid)
            _save_status_locked(task_dir, st_doc)
            _archive_inbox_file_locked(cpath, proc_dir)
            outcomes.append({"command_id": cid, "action": action, "accepted": True})

        elif action == "abort_task":
            st_doc["task_status"] = "aborted"
            for a in st_doc.get("assignments", []):
                if a.get("status") not in {"completed", "aborted"}:
                    a["status"] = "aborted"
            for _, resv in (st_doc.get("reserved_attempts") or {}).items():
                if resv.get("state") == "reserved":
                    resv["state"] = "cancelled"
            st_doc.setdefault("processed_command_ids", []).append(cid)
            seen_processed_ids.add(cid)
            _save_status_locked(task_dir, st_doc)
            append_event_locked(
                task_dir, task_id=task_id, event_type="task_aborted", severity="warn",
                summary=f"Task aborted by PM ({cid})", request_version=int(st_doc["request_version"]),
                evidence_ref=cmd_rel,
            )
            _archive_inbox_file_locked(cpath, proc_dir)
            outcomes.append({"command_id": cid, "action": action, "accepted": True})

    should_dispatch = any(
        r.get("state") == "reserved"
        for r in (st_doc.get("reserved_attempts") or {}).values()
    )
    return outcomes, should_dispatch


def process_inbox(task_root: pathlib.Path, repo_root: pathlib.Path, task_id: str) -> List[Dict[str, Any]]:
    """Single-consumer inbox processor holding .pmo.lock; preserves public List[Dict[str, Any]] return type."""
    task_root_res = pathlib.Path(os.path.realpath(task_root))
    repo_root_res = pathlib.Path(os.path.realpath(repo_root))
    task_dir = _ensure_non_symlink_task_paths(task_root_res, task_id)
    with pmo_lock(task_dir):
        outcomes, _ = _process_inbox_locked(task_root_res, repo_root_res, task_id)
    return outcomes


def _ingest_result_into_status_locked(task_dir: pathlib.Path, req_doc: Dict[str, Any], st_doc: Dict[str, Any], aid: str, sid: str, rid: str, res_path: pathlib.Path) -> None:
    res_doc = cv.load_yaml_strict(res_path)
    facts = res_doc.get("facts", {})
    r_sha = cv.file_raw_sha256(res_path)
    crs = st_doc.setdefault("current_result_set", {})
    req_runs = crs.setdefault("required_runs", [])
    updated = False
    for r in req_runs:
        if r.get("assignment_id") == aid and r.get("step_id") == sid:
            r["run_id"] = rid
            r["run_status"] = facts.get("run_status")
            r["facts_verified"] = bool(facts.get("facts_verified"))
            r["result_sha256"] = r_sha if facts.get("run_status") == "passed" and facts.get("facts_verified") else None
            updated = True
    if not updated:
        req_runs.append({
            "assignment_id": aid,
            "step_id": sid,
            "run_id": rid,
            "run_status": facts.get("run_status"),
            "facts_verified": bool(facts.get("facts_verified")),
            "result_sha256": r_sha if facts.get("run_status") == "passed" and facts.get("facts_verified") else None,
        })
    _recompute_result_set_hash_into_status(task_dir, req_doc, st_doc)


def dispatch_reserved(
    task_root: pathlib.Path,
    repo_root: pathlib.Path,
    task_id: str,
    *,
    isolation_driver: str = "auto",
    adapter_id: Optional[str] = None,
    worker_cmd: Optional[str] = None,
    simulate_crash_after_dispatch_commit: bool = False,
) -> List[Dict[str, Any]]:
    """Validate adapter/isolation policy & worker_cmd BEFORE lock/mutation, then verify Point (c) inside .pmo.lock."""
    task_root = task_root.resolve()
    repo_root = repo_root.resolve()
    effective_driver = _validate_dispatch_policy(repo_root, isolation_driver, adapter_id=adapter_id)
    eff_worker_cmd = _resolve_worker_cmd(worker_cmd)

    task_dir = task_root / ".agents" / ".tasks" / task_id
    results: List[Dict[str, Any]] = []

    to_launch: List[Tuple[str, str, str, str, int]] = []
    with pmo_lock(task_dir):
        req_doc = cv.load_yaml_strict(task_dir / "task-request.yml")
        st_doc = cv.load_yaml_strict(task_dir / "status.yml")
        has_reserved = any(
            resv.get("state") == "reserved"
            for resv in (st_doc.get("reserved_attempts") or {}).values()
        )
        if has_reserved and not simulate_crash_after_dispatch_commit and not eff_worker_cmd:
            raise ValueError("missing_worker_command_for_dispatch")
        for rkey, resv in sorted((st_doc.get("reserved_attempts") or {}).items()):
            if resv.get("state") != "reserved":
                continue
            aid = resv["assignment_id"]
            parts = rkey.split(":")
            sid = parts[1] if len(parts) >= 2 else "STEP-01"
            rid = resv["run_id"]
            attempt_n = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 1

            ok_d, d_reason = cv.check_dispatch_allowed_from_contracts(resv, req_doc, st_doc)
            if not ok_d:
                resv["state"] = "cancelled"
                append_event_locked(
                    task_dir, task_id=task_id, event_type="pm_command_rejected", severity="warn",
                    summary=f"Reserved run {rkey} cancelled at pre-launch Point (c): {d_reason}",
                    request_version=int(st_doc["request_version"]), assignment_id=aid, run_id=rid,
                    lease_id=st_doc.get("pm_lease", {}).get("lease_id"),
                    lease_epoch=st_doc.get("pm_lease", {}).get("lease_epoch"),
                    attempted_lease_id=resv.get("lease_id"),
                    attempted_lease_epoch=resv.get("lease_epoch"),
                )
                results.append({"reservation_key": rkey, "run_id": rid, "state": "cancelled", "reason": d_reason, "worker_invocations": 0})
                continue

            resv["state"] = "dispatched"
            resv["dispatched_at"] = _utc_now()
            resv["run_token"] = f"{task_id}:{rid}"
            st_doc["usage"]["runs_total"] = int(st_doc["usage"]["runs_total"]) + 1
            st_asg = next(a for a in st_doc["assignments"] if a["assignment_id"] == aid)
            st_asg["runs_used"] = int(st_asg["runs_used"]) + 1
            st_asg["status"] = "running"
            st_asg["active_run_id"] = rid
            to_launch.append((rkey, aid, sid, rid, attempt_n))

        _save_status_locked(task_dir, st_doc)
        for _, aid, _, _, _ in to_launch:
            sync_board_observed_locked(task_dir, st_doc, aid)

    if simulate_crash_after_dispatch_commit:
        for rkey, aid, sid, rid, _ in to_launch:
            results.append({"reservation_key": rkey, "run_id": rid, "state": "dispatched_crashed_before_spawn", "worker_invocations": 0})
        return results

    for rkey, aid, sid, rid, attempt_n in to_launch:
        rc, info = br.run_bounded_step(
            repo_root=repo_root,
            task_root=task_root,
            task_id=task_id,
            assignment_id=aid,
            step_id=sid,
            run_id=rid,
            attempt_index=attempt_n,
            isolation_driver=effective_driver,
            adapter_id=adapter_id,
            worker_cmd=eff_worker_cmd,
        )
        res_path = task_dir / "runs" / rid / "result.yml"
        with pmo_lock(task_dir):
            req_doc = cv.load_yaml_strict(task_dir / "task-request.yml")
            st_doc = cv.load_yaml_strict(task_dir / "status.yml")
            resv = st_doc["reserved_attempts"][rkey]
            resv["state"] = "finished"
            resv["worker_ref"] = f"boundary_runner:pid-{os.getpid()}"
            st_asg = next(a for a in st_doc["assignments"] if a["assignment_id"] == aid)
            st_asg["active_run_id"] = None
            st_asg["latest_run_id"] = rid
            st_asg["status"] = "verifying" if rc == 0 else "running"
            if res_path.is_file():
                _ingest_result_into_status_locked(task_dir, req_doc, st_doc, aid, sid, rid, res_path)
            _save_status_locked(task_dir, st_doc)
            sync_board_observed_locked(task_dir, st_doc, aid)
            if info.get("run_status") == "boundary_rejected":
                append_event_locked(
                    task_dir, task_id=task_id, event_type="boundary_rejected", severity="error",
                    summary=f"{rid} rejected by pre-execution boundary: {info.get('rejection_reason')}",
                    request_version=int(st_doc["request_version"]), assignment_id=aid, run_id=rid,
                    evidence_ref=f".agents/.tasks/{task_id}/runs/{rid}/result.yml",
                )
        results.append({"reservation_key": rkey, "run_id": rid, **info})
    return results


def _probe_live_process_with_token(pid_file: pathlib.Path, expected_token: Optional[str]) -> bool:
    """Check OS PID liveness from .runner.pid (and /proc/<pid>/environ run_token on Linux when readable)."""
    if not pid_file.is_file():
        return False
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        if pid <= 0:
            return False
    except Exception:
        return False

    alive = False
    if os.name == "nt":
        try:
            import ctypes
            h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if h:
                try:
                    code = ctypes.c_ulong()
                    ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
                    alive = bool(ok and code.value == 259)
                finally:
                    ctypes.windll.kernel32.CloseHandle(h)
        except Exception:
            alive = False
    else:
        try:
            os.kill(pid, 0)
            alive = True
        except PermissionError:
            alive = True
        except OSError:
            alive = False
    if not alive:
        return False

    proc_env = pathlib.Path(f"/proc/{pid}/environ")
    if expected_token and proc_env.is_file():
        try:
            raw = proc_env.read_bytes().decode("utf-8", errors="ignore")
            return f"HARNESS_RUN_TOKEN={expected_token}" in raw.split("\0")
        except Exception:
            return True
    return True


def recover_task(
    task_root: pathlib.Path,
    repo_root: pathlib.Path,
    task_id: str,
    *,
    observed_procs: Optional[Dict[str, Dict[str, Any]]] = None,
    isolation_driver: str = "auto",
    adapter_id: Optional[str] = None,
    worker_cmd: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Recover crashed/restarted task across boundaries A–F (README.md §5.1(5))."""
    task_root = task_root.resolve()
    repo_root = repo_root.resolve()
    task_dir = task_root / ".agents" / ".tasks" / task_id
    observed_procs = observed_procs or {}
    actions: List[Dict[str, Any]] = []

    # Branch A: process any uncommitted inbox/*.yml files first
    inbox_out = process_inbox(task_root, repo_root, task_id)
    for o in inbox_out:
        actions.append({"branch": "A_inbox", **o})

    check_schema = json.loads((repo_root / "templates" / "check.schema.json").read_text(encoding="utf-8"))
    with pmo_lock(task_dir):
        req_doc = cv.load_yaml_strict(task_dir / "task-request.yml")
        st_doc = cv.load_yaml_strict(task_dir / "status.yml")

        for rkey, resv in sorted((st_doc.get("reserved_attempts") or {}).items()):
            aid = resv["assignment_id"]
            parts = rkey.split(":")
            sid = parts[1] if len(parts) >= 2 else "STEP-01"
            rid = resv["run_id"]
            run_dir = task_dir / "runs" / rid
            pid_file = run_dir / ".runner.pid"
            res_file = run_dir / "result.yml"
            proc_info = observed_procs.get(rid, {})
            if "live_process_with_run_token" in proc_info:
                live_token = bool(proc_info["live_process_with_run_token"])
            else:
                live_token = _probe_live_process_with_token(pid_file, resv.get("run_token"))
            obs_env = {
                "runner_pid_present": bool(proc_info.get("runner_pid_present", pid_file.is_file())),
                "live_process_with_run_token": live_token,
                "result_yml_present": bool(proc_info.get("result_yml_present", res_file.is_file())),
            }
            decision, reason = cv.recover_reservation_on_restart(resv, st_doc, obs_env, task_request=req_doc)
            if decision == "noop":
                continue
            elif decision == "cancel_without_launching":
                resv["state"] = "cancelled"
                append_event_locked(
                    task_dir, task_id=task_id, event_type="pm_command_rejected", severity="warn",
                    summary=f"Recovery cancelled reserved {rkey}: {reason}",
                    request_version=int(st_doc["request_version"]), assignment_id=aid, run_id=rid,
                    lease_id=st_doc.get("pm_lease", {}).get("lease_id"),
                    lease_epoch=st_doc.get("pm_lease", {}).get("lease_epoch"),
                    attempted_lease_id=resv.get("lease_id"),
                    attempted_lease_epoch=resv.get("lease_epoch"),
                )
                actions.append({"branch": "B2_cancel_reserved", "run_id": rid, "decision": decision, "reason": reason})
            elif decision == "dispatch_once":
                actions.append({"branch": "B1_dispatch_once", "run_id": rid, "decision": decision})
            elif decision == "emit_unobservable_failure_result":
                # Branch C: NO auto-relaunch on same run_id; PMO writes unobservable failure result.yml
                now = _utc_now()
                chk_doc = br._make_scope_and_lint_check(
                    task_id=task_id, request_version=int(req_doc["request_version"]), assignment_id=aid,
                    step_id=sid, run_id=rid, target_git_root=str(req_doc.get("target_git_root", "90_common/devenv-ai-harness")),
                    status="error", summary="PMO recovery could not observe spawned process outcome (Branch C unobservable)",
                    checked_files=0, duration_ms=0,
                    findings=[{"severity": "error", "code": "PROCESS_UNOBSERVABLE", "message": reason, "path": None, "line": None}],
                )
                res_p = br._write_check_and_result(
                    repo_root=repo_root, task_root=task_root, task_id=task_id,
                    request_version=int(req_doc["request_version"]), assignment_id=aid,
                    plan_version=int(resv["plan_version"]), step_id=sid, run_id=rid,
                    attempt_index=int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 1,
                    target_git_root=str(req_doc.get("target_git_root", "90_common/devenv-ai-harness")),
                    pinned_inputs={"snapshot_ref": f"refs/harness/snapshots/{task_id}/{rid}", "base_commit": "0" * 40, "tools": []},
                    boundary_meta={"enforced_without_hook": True, "isolation_mode": "recovery_unobservable", "boundary_established": False, "rejection_reason": reason},
                    started_at=resv.get("dispatched_at") or now, finished_at=now,
                    exit_code=None, run_status="unobservable", facts_verified=False,
                    changed_files=[], scope_violation_detected=False, failure_classification="process_crash",
                    check_doc=chk_doc,
                )
                resv["state"] = "finished"
                st_asg = next(a for a in st_doc["assignments"] if a["assignment_id"] == aid)
                st_asg["active_run_id"] = None
                st_asg["latest_run_id"] = rid
                _ingest_result_into_status_locked(task_dir, req_doc, st_doc, aid, sid, rid, res_p)
                sync_board_observed_locked(task_dir, st_doc, aid)
                append_event_locked(
                    task_dir, task_id=task_id, event_type="process_exited", severity="error",
                    summary=f"Run {rid} marked unobservable after restart (same run_id relaunch forbidden)",
                    request_version=int(st_doc["request_version"]), assignment_id=aid, run_id=rid,
                    evidence_ref=f".agents/.tasks/{task_id}/runs/{rid}/result.yml",
                )
                actions.append({"branch": "C_unobservable", "run_id": rid, "decision": decision})
            elif decision == "backfill_worker_ref_and_attach_observer":
                resv["worker_ref"] = str(proc_info.get("worker_ref") or f"vm-copilot-cli:recovered-{rid}")
                actions.append({"branch": "D_backfill_observer", "run_id": rid, "worker_ref": resv["worker_ref"]})
            elif decision == "ingest_existing_result":
                if res_file.is_file():
                    _ingest_result_into_status_locked(task_dir, req_doc, st_doc, aid, sid, rid, res_file)
                    sync_board_observed_locked(task_dir, st_doc, aid)
                resv["state"] = "finished"
                actions.append({"branch": "D_ingest_result", "run_id": rid})
            elif decision == "attach_observer":
                actions.append({"branch": "E_attach_observer", "run_id": rid})

        _save_status_locked(task_dir, st_doc)

    # Dispatch any B1 valid reserved runs outside lock
    if any(a.get("branch") == "B1_dispatch_once" for a in actions):
        dispatch_reserved(
            task_root,
            repo_root,
            task_id,
            isolation_driver=isolation_driver,
            adapter_id=adapter_id,
            worker_cmd=worker_cmd,
        )
    return actions


def abort_run(task_root: pathlib.Path, repo_root: pathlib.Path, task_id: str, run_id: str, reason: str = "timeout") -> Dict[str, Any]:
    """Record timed_out/aborted result.yml cleanly for a terminated run."""
    task_root = task_root.resolve()
    repo_root = repo_root.resolve()
    task_dir = task_root / ".agents" / ".tasks" / task_id
    run_status = "timed_out" if reason == "timeout" else "aborted"
    failure_cls = "timeout" if reason == "timeout" else "process_crash"
    ev_type = "timeout_aborted" if reason == "timeout" else "process_exited"

    with pmo_lock(task_dir):
        req_doc = cv.load_yaml_strict(task_dir / "task-request.yml")
        st_doc = cv.load_yaml_strict(task_dir / "status.yml")
        target_key = next((k for k, v in (st_doc.get("reserved_attempts") or {}).items() if v.get("run_id") == run_id), None)
        if target_key is None:
            raise KeyError(f"Run {run_id} not found in reserved_attempts")
        resv = st_doc["reserved_attempts"][target_key]
        aid = resv["assignment_id"]
        parts = target_key.split(":")
        sid = parts[1] if len(parts) >= 2 else "STEP-01"
        now = _utc_now()
        chk_doc = br._make_scope_and_lint_check(
            task_id=task_id, request_version=int(req_doc["request_version"]), assignment_id=aid,
            step_id=sid, run_id=run_id, target_git_root=str(req_doc.get("target_git_root", "90_common/devenv-ai-harness")),
            status="fail", summary=f"Run aborted by PMO ({reason})", checked_files=0, duration_ms=0,
            findings=[{"severity": "error", "code": "RUN_ABORTED", "message": reason, "path": None, "line": None}],
        )
        res_p = br._write_check_and_result(
            repo_root=repo_root, task_root=task_root, task_id=task_id,
            request_version=int(req_doc["request_version"]), assignment_id=aid,
            plan_version=int(resv["plan_version"]), step_id=sid, run_id=run_id,
            attempt_index=int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 1,
            target_git_root=str(req_doc.get("target_git_root", "90_common/devenv-ai-harness")),
            pinned_inputs={"snapshot_ref": f"refs/harness/snapshots/{task_id}/{run_id}", "base_commit": "0" * 40, "tools": []},
            boundary_meta={"enforced_without_hook": True, "isolation_mode": "abort_handler", "boundary_established": False, "rejection_reason": reason},
            started_at=resv.get("dispatched_at") or now, finished_at=now,
            exit_code=124 if reason == "timeout" else 137, run_status=run_status, facts_verified=False,
            changed_files=[], scope_violation_detected=False, failure_classification=failure_cls,
            check_doc=chk_doc,
        )
        resv["state"] = "finished"
        st_asg = next(a for a in st_doc["assignments"] if a["assignment_id"] == aid)
        st_asg["active_run_id"] = None
        st_asg["latest_run_id"] = run_id
        _ingest_result_into_status_locked(task_dir, req_doc, st_doc, aid, sid, run_id, res_p)
        _save_status_locked(task_dir, st_doc)
        sync_board_observed_locked(task_dir, st_doc, aid)
        append_event_locked(
            task_dir, task_id=task_id, event_type=ev_type, severity="warn",
            summary=f"Run {run_id} terminated ({reason})", request_version=int(st_doc["request_version"]),
            assignment_id=aid, run_id=run_id, evidence_ref=f".agents/.tasks/{task_id}/runs/{run_id}/result.yml",
        )
    return {"ok": True, "run_id": run_id, "run_status": run_status, "result_path": str(res_p)}


def wait_events(task_root: pathlib.Path, task_id: str, session_id: str) -> List[Dict[str, Any]]:
    """Return unacknowledged events for PM session (preserving disconnect backlog) and advance cursor."""
    task_dir = task_root.resolve() / ".agents" / ".tasks" / task_id
    with pmo_lock(task_dir):
        st_doc = cv.load_yaml_strict(task_dir / "status.yml")
        cursors = st_doc.setdefault("pm_cursors", {})
        last_seq = int(cursors.get(session_id, 0))
        events = [e for e in _load_events(task_dir) if int(e["seq"]) > last_seq]
        if events:
            cursors[session_id] = int(events[-1]["seq"])
            _save_status_locked(task_dir, st_doc)
        return events


class _StructuredCliArgError(Exception):
    """Raised by _StructuredJsonArgumentParser to emit structured JSON with exit code 2."""


class _StructuredJsonArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass used ONLY for submit/handover to return structured JSON on CLI errors."""

    def error(self, message: str) -> None:
        raise _StructuredCliArgError(message)


def _make_structured_payload(
    *,
    ok: bool,
    command_outcome: str,
    command_id: Optional[str] = None,
    published_path: Optional[str] = None,
    reason: Optional[str] = None,
    warnings: Optional[List[str]] = None,
    lease_epoch: Optional[int] = None,
    dispatched: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    return {
        "ok": ok,
        "command_outcome": command_outcome,
        "command_id": command_id,
        "published_path": published_path,
        "reason": reason,
        "warnings": list(warnings or []),
        "lease_epoch": lease_epoch,
        "dispatched": list(dispatched or []),
    }


def _single_shot_admissibility_check(
    task_dir: pathlib.Path,
    task_id: str,
    cmd: Dict[str, Any],
    req_doc: Dict[str, Any],
    st_doc: Dict[str, Any],
    *,
    repo_root_res: Optional[pathlib.Path] = None,
    task_root_res: Optional[pathlib.Path] = None,
) -> Tuple[bool, str, str]:
    """Single-shot admissibility check against current (req_doc, st_doc) for submit --no-tick / --dry-run."""
    action = str(cmd["action"])
    srole = str(cmd["sender_role"])
    aid = cmd.get("target_assignment_id")
    sid = cmd.get("target_step_id")

    if srole == "pm":
        ok_l, l_msg = _verify_pm_cmd_lease(cmd, st_doc)
        if not ok_l:
            return False, l_msg, "pm_command_rejected"

    if action == "submit_request":
        try:
            cur_req = cv.load_yaml_strict(task_dir / "task-request.yml")
            rerrs = cv.validate_task_request(cur_req)
        except Exception as exc:
            return False, f"invalid_task_request:{exc}", "pm_command_rejected"
        if rerrs:
            return False, f"invalid_task_request:{';'.join(rerrs)}", "pm_command_rejected"

    elif action == "submit_plan":
        st_asg = next((a for a in st_doc.get("assignments", []) if a.get("assignment_id") == aid), None)
        if st_asg is None:
            return False, f"unknown_assignment:{aid}", "pm_command_rejected"
        pfile = task_dir / "assignments" / str(aid) / "task-plan.yml"
        if not pfile.is_file():
            return False, f"missing_plan:{pfile}", "pm_command_rejected"
        try:
            pdoc = cv.load_yaml_strict(pfile)
        except Exception as exc:
            return False, f"invalid_task_plan:{exc}", "pm_command_rejected"
        perrs = cv.validate_task_plan(pdoc)
        if perrs:
            return False, f"invalid_task_plan:{';'.join(perrs)}", "pm_command_rejected"

    elif action in {"run_step", "approve_rerun"}:
        if st_doc.get("task_status") in {"aborted", "completed"}:
            return False, f"task_in_terminal_state:{st_doc.get('task_status')}", "pm_command_rejected"
        st_asg = next((a for a in st_doc.get("assignments", []) if a.get("assignment_id") == aid), None)
        if st_asg is None:
            return False, f"unknown_assignment:{aid}", "pm_command_rejected"
        pfile = task_dir / "assignments" / str(aid) / "task-plan.yml"
        if not pfile.is_file():
            return False, f"missing_plan:{pfile}", "pm_command_rejected"
        try:
            pdoc = cv.load_yaml_strict(pfile)
        except Exception as exc:
            return False, f"invalid_task_plan:{exc}", "pm_command_rejected"
        perrs = cv.validate_task_plan(pdoc)
        if perrs:
            return False, f"invalid_task_plan:{';'.join(perrs)}", "pm_command_rejected"
        if not any(isinstance(s, dict) and s.get("step_id") == sid for s in pdoc.get("steps", [])):
            return False, f"unknown_step:{sid}", "pm_command_rejected"
        cand_resv = {
            "run_id": _allocate_next_run_id(task_dir, st_doc),
            "state": "reserved",
            "command_id": cmd["command_id"],
            "request_version": int(cmd["request_version"]),
            "authorized_by_role": srole,
            "lease_id": cmd.get("lease_id") if srole == "pm" else None,
            "lease_epoch": cmd.get("lease_epoch") if srole == "pm" else None,
            "sender_id": cmd.get("sender_id") if srole == "pm" else None,
            "sender_client": cmd.get("sender_client") if srole == "pm" else None,
            "leader_skill": pdoc.get("leader_skill") if srole == "skill_leader" else None,
            "assignment_id": aid,
            "plan_version": int(pdoc["plan_version"]),
            "run_token": f"{task_id}:CANDIDATE",
            "reserved_at": _utc_now(),
            "dispatched_at": None,
            "worker_ref": None,
        }
        ok_d, d_reason = cv.check_dispatch_allowed_from_contracts(cand_resv, req_doc, st_doc)
        if not ok_d:
            ev_type = "budget_exceeded" if "budget" in d_reason or "limit" in d_reason else "pm_command_rejected"
            return False, d_reason, ev_type

    elif action == "execute_gate3":
        if st_doc.get("task_status") in {"aborted", "completed"}:
            return False, f"task_in_terminal_state:{st_doc.get('task_status')}", "pm_command_rejected"
        cur_rs_hash = (st_doc.get("current_result_set") or {}).get("result_set_hash")
        exp_hash = cmd.get("expected_result_set_hash")
        if cmd.get("request_version") != st_doc.get("request_version") or not exp_hash or exp_hash != cur_rs_hash:
            return (
                False,
                f"gate3_precondition_mismatch:req_ver={cmd.get('request_version')},exp_hash={exp_hash}",
                "pm_command_rejected",
            )

    elif action == "request_complete":
        if st_doc.get("task_status") != "running":
            return False, f"cannot_complete_from_status:{st_doc.get('task_status')}", "pm_command_rejected"
        eff_task_root = task_root_res if task_root_res is not None else task_dir.parent.parent.parent
        eff_repo_root = repo_root_res if repo_root_res is not None else REPO_ROOT_DEFAULT
        try:
            ok_comp, c_reason = _verify_complete_transition_readonly(
                eff_task_root, eff_repo_root, task_id, req_doc, st_doc, cmd
            )
        except (FileNotFoundError, yaml.YAMLError, json.JSONDecodeError, ValueError) as exc:
            return False, f"complete_artifact_invalid_or_missing:{exc}", "pm_command_rejected"
        if not ok_comp:
            return False, c_reason, "pm_command_rejected"

    elif action == "resume_task":
        if st_doc.get("task_status") in {"aborted", "completed"}:
            return False, f"cannot_resume_terminal_state:{st_doc.get('task_status')}", "pm_command_rejected"

    return True, "ok", "pm_command_rejected"


def submit_command(
    *,
    repo_root: pathlib.Path,
    task_root: pathlib.Path,
    task_id: str,
    command_file: str,
    isolation_driver: str = "auto",
    adapter_id: Optional[str] = None,
    worker_cmd: Optional[str] = None,
    no_tick: bool = False,
    dry_run: bool = False,
) -> Tuple[int, Dict[str, Any]]:
    """Unified submit entrypoint (§2.3.4 / §2.4 / board-integration-design §3)."""
    cmd_id: Optional[str] = None
    warnings: List[str] = []
    published_path: Optional[str] = None
    lease_epoch: Optional[int] = None

    try:
        cmd, raw_bytes, dest_name, warnings = _validate_submit_command_static(command_file, task_id)
        cmd_id = str(cmd["command_id"])
        repo_root_res = pathlib.Path(os.path.realpath(repo_root))
        task_root_res = pathlib.Path(os.path.realpath(task_root))

        if dry_run or no_tick:
            try:
                _resolve_isolation_driver(repo_root_res, isolation_driver, adapter_id=adapter_id)
            except (ValueError, FileNotFoundError) as exc:
                raise PmoValidationError(str(exc)) from exc
            eff_iso = isolation_driver
            eff_worker_cmd = None
        else:
            try:
                eff_iso = _validate_dispatch_policy(repo_root_res, isolation_driver, adapter_id=adapter_id)
            except (ValueError, FileNotFoundError) as exc:
                raise PmoValidationError(str(exc)) from exc
            eff_worker_cmd = _resolve_worker_cmd(worker_cmd)

        task_dir = _ensure_non_symlink_task_paths(task_root_res, task_id)

        if dry_run:
            req_doc = cv.load_yaml_strict(task_dir / "task-request.yml")
            st_doc = cv.load_yaml_strict(task_dir / "status.yml")
            lease_epoch = int((st_doc.get("pm_lease") or {}).get("lease_epoch", 0))
            _check_producer_duplicate_locked(task_root_res, task_dir, st_doc, dest_name, cmd_id)
            ok_adm, adm_reason, _ = _single_shot_admissibility_check(
                task_dir,
                task_id,
                cmd,
                req_doc,
                st_doc,
                repo_root_res=repo_root_res,
                task_root_res=task_root_res,
            )
            if not ok_adm:
                return 1, _make_structured_payload(
                    ok=False,
                    command_outcome="rejected",
                    command_id=cmd_id,
                    published_path=None,
                    reason=adm_reason,
                    warnings=warnings,
                    lease_epoch=lease_epoch,
                    dispatched=[],
                )
            return 0, _make_structured_payload(
                ok=True,
                command_outcome="dry_run_ok",
                command_id=cmd_id,
                published_path=None,
                reason=None,
                warnings=warnings,
                lease_epoch=lease_epoch,
                dispatched=[],
            )

        should_dispatch = False
        outcomes: List[Dict[str, Any]] = []
        with pmo_lock(task_dir):
            _ensure_non_symlink_task_paths(task_root_res, task_id)
            req_doc = cv.load_yaml_strict(task_dir / "task-request.yml")
            st_doc = cv.load_yaml_strict(task_dir / "status.yml")
            lease_epoch = int((st_doc.get("pm_lease") or {}).get("lease_epoch", 0))

            _check_producer_duplicate_locked(task_root_res, task_dir, st_doc, dest_name, cmd_id)

            inbox_dir = task_dir / "inbox"
            rej_dir = inbox_dir / "rejected"
            inbox_dir.mkdir(exist_ok=True)
            rej_dir.mkdir(exist_ok=True)
            _ensure_non_symlink_task_paths(task_root_res, task_id)

            if no_tick:
                ok_adm, adm_reason, ev_type = _single_shot_admissibility_check(
                    task_dir,
                    task_id,
                    cmd,
                    req_doc,
                    st_doc,
                    repo_root_res=repo_root_res,
                    task_root_res=task_root_res,
                )
                if not ok_adm:
                    _atomic_publish_file_locked(rej_dir, dest_name, raw_bytes)
                    append_event_locked(
                        task_dir,
                        task_id=task_id,
                        event_type=ev_type,
                        severity="warn",
                        summary=f"{cmd['action']} rejected before publish ({cmd_id}): {adm_reason}",
                        request_version=int(st_doc["request_version"]),
                        assignment_id=cmd.get("target_assignment_id"),
                        lease_id=(st_doc.get("pm_lease") or {}).get("lease_id"),
                        lease_epoch=lease_epoch,
                        attempted_lease_id=cmd.get("lease_id"),
                        attempted_lease_epoch=cmd.get("lease_epoch"),
                        evidence_ref=f".agents/.tasks/{task_id}/inbox/rejected/{dest_name}",
                    )
                    return 1, _make_structured_payload(
                        ok=False,
                        command_outcome="rejected",
                        command_id=cmd_id,
                        published_path=None,
                        reason=adm_reason,
                        warnings=warnings,
                        lease_epoch=lease_epoch,
                        dispatched=[],
                    )
                pub = _atomic_publish_file_locked(inbox_dir, dest_name, raw_bytes)
                return 0, _make_structured_payload(
                    ok=True,
                    command_outcome="published_only",
                    command_id=cmd_id,
                    published_path=str(pub),
                    reason=None,
                    warnings=warnings,
                    lease_epoch=lease_epoch,
                    dispatched=[],
                )

            if eff_worker_cmd is None:
                needs_worker = _batch_requires_worker_cmd_dryrun(
                    task_root_res,
                    repo_root_res,
                    task_id,
                    req_doc,
                    st_doc,
                    include_inbox=True,
                    virtual_insert=(dest_name, cmd),
                )
                if needs_worker:
                    return 2, _make_structured_payload(
                        ok=False,
                        command_outcome="validation_error",
                        command_id=cmd_id,
                        published_path=None,
                        reason="missing_worker_command_for_dispatch_submit",
                        warnings=warnings,
                        lease_epoch=lease_epoch,
                        dispatched=[],
                    )

            pub = _atomic_publish_file_locked(inbox_dir, dest_name, raw_bytes)
            published_path = str(pub)
            outcomes, should_dispatch = _process_inbox_locked(task_root_res, repo_root_res, task_id)
            st_after = cv.load_yaml_strict(task_dir / "status.yml")
            lease_epoch = int((st_after.get("pm_lease") or {}).get("lease_epoch", 0))

        dispatched: List[Dict[str, Any]] = []
        if should_dispatch:
            dispatched = dispatch_reserved(
                task_root_res,
                repo_root_res,
                task_id,
                isolation_driver=eff_iso,
                adapter_id=adapter_id,
                worker_cmd=eff_worker_cmd,
            )

        my_out = next((o for o in outcomes if o.get("command_id") == cmd_id), None)
        if my_out is None:
            return 1, _make_structured_payload(
                ok=False,
                command_outcome="runtime_error",
                command_id=cmd_id,
                published_path=published_path,
                reason="submitted_command_outcome_missing",
                warnings=warnings,
                lease_epoch=lease_epoch,
                dispatched=dispatched,
            )
        if my_out.get("accepted"):
            return 0, _make_structured_payload(
                ok=True,
                command_outcome="accepted",
                command_id=cmd_id,
                published_path=published_path,
                reason=None,
                warnings=warnings,
                lease_epoch=lease_epoch,
                dispatched=dispatched,
            )
        if my_out.get("reason") == "duplicate_command_ignored":
            return 1, _make_structured_payload(
                ok=False,
                command_outcome="duplicate_ignored",
                command_id=cmd_id,
                published_path=published_path,
                reason="duplicate_command_ignored",
                warnings=warnings,
                lease_epoch=lease_epoch,
                dispatched=dispatched,
            )
        return 1, _make_structured_payload(
            ok=False,
            command_outcome="rejected",
            command_id=cmd_id,
            published_path=published_path,
            reason=str(my_out.get("reason") or "rejected"),
            warnings=warnings,
            lease_epoch=lease_epoch,
            dispatched=dispatched,
        )
    except PmoConflictError as exc:
        return 3, _make_structured_payload(
            ok=False,
            command_outcome="conflict_refused",
            command_id=cmd_id,
            published_path=published_path,
            reason=str(exc),
            warnings=warnings,
            lease_epoch=lease_epoch,
            dispatched=[],
        )
    except PmoValidationError as exc:
        return 2, _make_structured_payload(
            ok=False,
            command_outcome="validation_error",
            command_id=cmd_id,
            published_path=published_path,
            reason=str(exc),
            warnings=warnings,
            lease_epoch=lease_epoch,
            dispatched=[],
        )
    except Exception as exc:
        return 1, _make_structured_payload(
            ok=False,
            command_outcome="runtime_error",
            command_id=cmd_id,
            published_path=published_path,
            reason=str(exc),
            warnings=warnings,
            lease_epoch=lease_epoch,
            dispatched=[],
        )


def handover_command(
    *,
    repo_root: pathlib.Path,
    task_root: pathlib.Path,
    task_id: str,
    client: str = "antigravity",
    session_id: str = "session-001",
    lease_id: str = "",
    no_tick: bool = False,
) -> Tuple[int, Dict[str, Any]]:
    """Unified handover entrypoint (§2.3.1 / §2.3.4 / §2.4)."""
    cmd_id: Optional[str] = None
    published_path: Optional[str] = None
    lease_epoch: Optional[int] = None

    try:
        if not isinstance(task_id, str) or not cv.TASK_ID_RE.match(task_id):
            raise PmoValidationError(f"invalid_task_id:{task_id}")
        if client not in cv.PM_CLIENTS:
            raise PmoValidationError(f"invalid_client:{client!r}")
        if not isinstance(session_id, str) or not session_id.strip() or _has_control_chars(session_id):
            raise PmoValidationError(f"invalid_session_id:{session_id!r}")
        if lease_id and (not isinstance(lease_id, str) or not LEASE_ID_RE.match(lease_id)):
            raise PmoValidationError(f"invalid_lease_id:{lease_id!r}")

        repo_root_res = pathlib.Path(os.path.realpath(repo_root))
        task_root_res = pathlib.Path(os.path.realpath(task_root))
        task_dir = _ensure_non_symlink_task_paths(task_root_res, task_id)

        outcomes: List[Dict[str, Any]] = []
        with pmo_lock(task_dir):
            _ensure_non_symlink_task_paths(task_root_res, task_id)
            st_doc = cv.load_yaml_strict(task_dir / "status.yml")
            lease_epoch = int((st_doc.get("pm_lease") or {}).get("lease_epoch", 0))
            req_ver = int(st_doc.get("request_version", 1))

            cmd_doc, raw_bytes, dest_name = _build_handover_command(
                task_id=task_id,
                client=client,
                session_id=session_id,
                lease_id=lease_id,
                request_version=req_ver,
            )
            cmd_id = str(cmd_doc["command_id"])
            _check_producer_duplicate_locked(task_root_res, task_dir, st_doc, dest_name, cmd_id)

            inbox_dir = task_dir / "inbox"
            inbox_dir.mkdir(exist_ok=True)
            _ensure_non_symlink_task_paths(task_root_res, task_id)

            pub = _atomic_publish_file_locked(inbox_dir, dest_name, raw_bytes)
            published_path = str(pub)
            if no_tick:
                return 0, _make_structured_payload(
                    ok=True,
                    command_outcome="published_only",
                    command_id=cmd_id,
                    published_path=published_path,
                    reason=None,
                    warnings=[],
                    lease_epoch=lease_epoch,
                    dispatched=[],
                )

            outcomes, _ = _process_inbox_locked(task_root_res, repo_root_res, task_id)
            st_after = cv.load_yaml_strict(task_dir / "status.yml")
            lease_epoch = int((st_after.get("pm_lease") or {}).get("lease_epoch", 0))

        my_out = next((o for o in outcomes if o.get("command_id") == cmd_id), None)
        if my_out is None:
            return 1, _make_structured_payload(
                ok=False,
                command_outcome="runtime_error",
                command_id=cmd_id,
                published_path=published_path,
                reason="handover_command_outcome_missing",
                warnings=[],
                lease_epoch=lease_epoch,
                dispatched=[],
            )
        if my_out.get("accepted"):
            return 0, _make_structured_payload(
                ok=True,
                command_outcome="accepted",
                command_id=cmd_id,
                published_path=published_path,
                reason=None,
                warnings=[],
                lease_epoch=lease_epoch,
                dispatched=[],
            )
        if my_out.get("reason") == "duplicate_command_ignored":
            return 1, _make_structured_payload(
                ok=False,
                command_outcome="duplicate_ignored",
                command_id=cmd_id,
                published_path=published_path,
                reason="duplicate_command_ignored",
                warnings=[],
                lease_epoch=lease_epoch,
                dispatched=[],
            )
        return 1, _make_structured_payload(
            ok=False,
            command_outcome="rejected",
            command_id=cmd_id,
            published_path=published_path,
            reason=str(my_out.get("reason") or "rejected"),
            warnings=[],
            lease_epoch=lease_epoch,
            dispatched=[],
        )
    except PmoConflictError as exc:
        return 3, _make_structured_payload(
            ok=False,
            command_outcome="conflict_refused",
            command_id=cmd_id,
            published_path=published_path,
            reason=str(exc),
            warnings=[],
            lease_epoch=lease_epoch,
            dispatched=[],
        )
    except PmoValidationError as exc:
        return 2, _make_structured_payload(
            ok=False,
            command_outcome="validation_error",
            command_id=cmd_id,
            published_path=published_path,
            reason=str(exc),
            warnings=[],
            lease_epoch=lease_epoch,
            dispatched=[],
        )
    except Exception as exc:
        return 1, _make_structured_payload(
            ok=False,
            command_outcome="runtime_error",
            command_id=cmd_id,
            published_path=published_path,
            reason=str(exc),
            warnings=[],
            lease_epoch=lease_epoch,
            dispatched=[],
        )


HEARTBEAT_KEYS: Tuple[str, ...] = (
    "schema_version",
    "pid",
    "host",
    "adapter",
    "state",
    "started_at_utc",
    "last_tick_utc",
    "tick_interval_sec",
    "pending_inbox_count",
    "active_task_ids",
)
HEARTBEAT_STATES = {"running", "stopped"}
TERMINAL_TASK_STATUSES = {"completed", "aborted"}
_UTC_ISO8601_Z_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")


def _resolve_heartbeat_dir(
    *,
    heartbeat_dir: Optional[str],
    no_heartbeat: bool,
    once: bool,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[pathlib.Path]:
    """Resolve daemon PID/heartbeat output directory per board-integration-design §2.1."""
    if heartbeat_dir is not None and no_heartbeat:
        raise ValueError("conflicting_heartbeat_options")
    if no_heartbeat:
        return None
    if heartbeat_dir is not None:
        if not isinstance(heartbeat_dir, str) or not heartbeat_dir.strip():
            raise ValueError("empty_heartbeat_dir")
        return pathlib.Path(heartbeat_dir.strip()).expanduser()
    env_map = os.environ if env is None else env
    cfg_env = str(env_map.get("HARNESS_CONFIG_DIR") or "").strip()
    if cfg_env:
        return pathlib.Path(cfg_env).expanduser()
    if once:
        return None
    return pathlib.Path.home() / ".config" / "ai-harness"


def _anchor_heartbeat_dir(hb_dir: pathlib.Path) -> pathlib.Path:
    p = pathlib.Path(hb_dir).expanduser()
    if p.is_absolute():
        return p
    return pathlib.Path(os.path.realpath(pathlib.Path.cwd())) / p


def _validate_non_symlink_dir_chain(dir_path: pathlib.Path, *, must_exist: bool = False) -> None:
    if ".." in dir_path.parts:
        raise PmoSymlinkError("symlinked_heartbeat_path_forbidden")
    parts = dir_path.parts
    if not parts:
        raise PmoSymlinkError("symlinked_heartbeat_path_forbidden")
    cur = pathlib.Path(parts[0])
    for seg in parts[1:]:
        cur = cur / seg
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            if must_exist:
                raise
            break
        if dlc._is_symlink_or_reparse_point(st) or not stat.S_ISDIR(st.st_mode):
            raise PmoSymlinkError("symlinked_heartbeat_path_forbidden")


def _ensure_non_symlink_heartbeat_paths(hb_dir: pathlib.Path, *, create: bool = False) -> pathlib.Path:
    """Validate heartbeat_dir, existing parent chain, and existing output files are non-symlink (§2.2)."""
    hb_abs = _anchor_heartbeat_dir(hb_dir)
    _validate_non_symlink_dir_chain(hb_abs, must_exist=False)
    if create:
        hb_abs.mkdir(parents=True, exist_ok=True)
        _validate_non_symlink_dir_chain(hb_abs, must_exist=True)
    for fname in ("pmo.pid", "pmo-heartbeat.json"):
        fp = hb_abs / fname
        try:
            st = os.lstat(fp)
        except FileNotFoundError:
            continue
        if dlc._is_symlink_or_reparse_point(st) or not stat.S_ISREG(st.st_mode):
            raise PmoSymlinkError("symlinked_heartbeat_path_forbidden")
    return hb_abs


def _atomic_write_text_strict(path: pathlib.Path, content: str) -> None:
    """Write temp -> flush -> fsync -> os.replace with guaranteed temp cleanup on any failure (§2.2)."""
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    replaced = False
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(10):
            try:
                os.replace(tmp, path)
                replaced = True
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.01)
    finally:
        if not replaced:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    _fsync_dir_best_effort(path.parent)


def _collect_daemon_heartbeat_metrics(task_r: pathlib.Path) -> Tuple[int, List[str]]:
    """Aggregate pending_inbox_count and active_task_ids safely without crashing on corrupt tasks (§2.3)."""
    tasks_dir = task_r / ".agents" / ".tasks"
    try:
        st_root = os.lstat(tasks_dir)
    except OSError:
        return 0, []
    if dlc._is_symlink_or_reparse_point(st_root) or not stat.S_ISDIR(st_root.st_mode):
        return 0, []

    pending_count = 0
    active_ids: List[str] = []
    try:
        entries = sorted(tasks_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return 0, []

    for td in entries:
        try:
            st_td = os.lstat(td)
        except OSError:
            continue
        if dlc._is_symlink_or_reparse_point(st_td) or not stat.S_ISDIR(st_td.st_mode):
            continue
        st_file = td / "status.yml"
        try:
            st_sf = os.lstat(st_file)
        except OSError:
            continue
        if dlc._is_symlink_or_reparse_point(st_sf) or not stat.S_ISREG(st_sf.st_mode):
            continue

        try:
            st_doc = cv.load_yaml_strict(st_file)
        except Exception:
            continue
        if not isinstance(st_doc, dict):
            continue

        tstatus = st_doc.get("task_status")
        if isinstance(tstatus, str) and tstatus.strip() and tstatus not in TERMINAL_TASK_STATUSES:
            active_ids.append(td.name)

        inbox_dir = td / "inbox"
        try:
            st_in = os.lstat(inbox_dir)
            if not dlc._is_symlink_or_reparse_point(st_in) and stat.S_ISDIR(st_in.st_mode):
                for entry in inbox_dir.iterdir():
                    if not entry.name.endswith(".yml"):
                        continue
                    try:
                        st_e = os.lstat(entry)
                    except OSError:
                        continue
                    if not dlc._is_symlink_or_reparse_point(st_e) and stat.S_ISREG(st_e.st_mode):
                        pending_count += 1
        except OSError:
            pass

    return pending_count, sorted(active_ids)


def _write_heartbeat_files(
    hb_dir: pathlib.Path,
    *,
    state: str,
    started_at_utc: str,
    tick_interval_sec: float,
    adapter_id_resolved: str,
    task_r: pathlib.Path,
    write_pid: bool = False,
) -> Dict[str, Any]:
    hb_abs = _ensure_non_symlink_heartbeat_paths(hb_dir, create=True)
    if write_pid:
        _atomic_write_text_strict(hb_abs / "pmo.pid", f"{os.getpid()}\n")
    pending_count, active_ids = _collect_daemon_heartbeat_metrics(task_r)
    host_name = socket.gethostname().strip() or "unknown"
    payload: Dict[str, Any] = {
        "schema_version": "1.0",
        "pid": int(os.getpid()),
        "host": host_name,
        "adapter": adapter_id_resolved,
        "state": state,
        "started_at_utc": started_at_utc,
        "last_tick_utc": _utc_now(),
        "tick_interval_sec": float(tick_interval_sec),
        "pending_inbox_count": int(pending_count),
        "active_task_ids": list(active_ids),
    }
    serialized = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    _atomic_write_text_strict(hb_abs / "pmo-heartbeat.json", serialized)
    return payload


def _remove_own_pid_file(hb_dir: pathlib.Path) -> None:
    """Unlink pmo.pid ONLY when it is a regular non-symlink file matching os.getpid() (§2.4)."""
    hb_abs = _anchor_heartbeat_dir(hb_dir)
    try:
        _validate_non_symlink_dir_chain(hb_abs, must_exist=True)
    except (PmoSymlinkError, OSError):
        return
    pid_path = hb_abs / "pmo.pid"
    try:
        st = os.lstat(pid_path)
    except FileNotFoundError:
        return
    except OSError:
        return
    if dlc._is_symlink_or_reparse_point(st) or not stat.S_ISREG(st.st_mode):
        return
    try:
        raw = dlc.read_regular_file_bytes_nonblocking(pid_path, anchor_root=hb_abs)
        recorded = raw.decode("utf-8").strip()
    except Exception:
        return
    if recorded == str(os.getpid()):
        try:
            pid_path.unlink(missing_ok=True)
        except OSError:
            pass


def _parse_utc_timestamp(val: Any) -> Optional[datetime]:
    if not isinstance(val, str) or not _UTC_ISO8601_Z_RE.match(val):
        return None
    try:
        return datetime.strptime(val, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def evaluate_pmo_heartbeat(
    heartbeat_dir: pathlib.Path,
    *,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Pure 4-state liveness evaluator for pmo-heartbeat.json (never lets pmo.pid override state, §2.5)."""
    hb_abs = _anchor_heartbeat_dir(pathlib.Path(heartbeat_dir))
    pid_present = False

    def _unobs(reason: str) -> Dict[str, Any]:
        return {
            "liveness": "unobservable",
            "reason": reason,
            "pid_file_present": pid_present,
            "heartbeat": None,
        }

    try:
        _validate_non_symlink_dir_chain(hb_abs, must_exist=True)
    except FileNotFoundError:
        return _unobs("heartbeat_dir_missing")
    except (PmoSymlinkError, OSError) as exc:
        return _unobs(f"heartbeat_dir_invalid:{exc}")

    try:
        st_pid = os.lstat(hb_abs / "pmo.pid")
        pid_present = (not dlc._is_symlink_or_reparse_point(st_pid)) and stat.S_ISREG(st_pid.st_mode)
    except OSError:
        pid_present = False

    hb_file = hb_abs / "pmo-heartbeat.json"
    try:
        raw = dlc.read_regular_file_bytes_nonblocking(hb_file, anchor_root=hb_abs)
    except dlc.NonRegularFileError as exc:
        return _unobs(f"heartbeat_non_regular:{exc}")
    except (FileNotFoundError, OSError) as exc:
        return _unobs(f"heartbeat_unreadable:{exc}")

    try:
        text = raw.decode("utf-8")
        data = dlc._loads_json_strict(text)
    except Exception as exc:
        return _unobs(f"heartbeat_invalid_json:{exc}")

    if not isinstance(data, dict):
        return _unobs("heartbeat_not_object")
    if set(data.keys()) != set(HEARTBEAT_KEYS):
        return _unobs("heartbeat_keys_mismatch")
    if data["schema_version"] != "1.0":
        return _unobs("heartbeat_invalid_schema_version")
    pid_v = data["pid"]
    if not isinstance(pid_v, int) or isinstance(pid_v, bool) or pid_v < 1:
        return _unobs("heartbeat_invalid_pid")
    host_v = data["host"]
    if not isinstance(host_v, str) or not host_v.strip():
        return _unobs("heartbeat_invalid_host")
    adp_v = data["adapter"]
    if not isinstance(adp_v, str) or not adp_v.strip():
        return _unobs("heartbeat_invalid_adapter")
    state_v = data["state"]
    if not isinstance(state_v, str) or state_v not in HEARTBEAT_STATES:
        return _unobs("heartbeat_invalid_state")
    started_dt = _parse_utc_timestamp(data["started_at_utc"])
    last_tick_dt = _parse_utc_timestamp(data["last_tick_utc"])
    if started_dt is None or last_tick_dt is None:
        return _unobs("heartbeat_invalid_timestamp")
    tick_v = data["tick_interval_sec"]
    if not isinstance(tick_v, (int, float)) or isinstance(tick_v, bool):
        return _unobs("heartbeat_invalid_tick_interval")
    tick_f = float(tick_v)
    if not math.isfinite(tick_f) or tick_f <= 0.0:
        return _unobs("heartbeat_invalid_tick_interval")
    pend_v = data["pending_inbox_count"]
    if not isinstance(pend_v, int) or isinstance(pend_v, bool) or pend_v < 0:
        return _unobs("heartbeat_invalid_pending_inbox_count")
    act_v = data["active_task_ids"]
    if not isinstance(act_v, list) or not all(isinstance(x, str) and bool(x.strip()) for x in act_v):
        return _unobs("heartbeat_invalid_active_task_ids")

    if state_v == "stopped":
        return {
            "liveness": "stopped",
            "reason": None,
            "pid_file_present": pid_present,
            "heartbeat": data,
        }

    now_dt = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    threshold_sec = max(3.0 * tick_f, 60.0)
    elapsed_sec = (now_dt - last_tick_dt).total_seconds()
    if elapsed_sec <= threshold_sec:
        return {
            "liveness": "running",
            "reason": None,
            "pid_file_present": pid_present,
            "heartbeat": data,
        }
    return {
        "liveness": "stale",
        "reason": f"heartbeat_stale:elapsed={elapsed_sec:.1f}s>threshold={threshold_sec:.1f}s",
        "pid_file_present": pid_present,
        "heartbeat": data,
    }


PMO_GIT_STATUS_FILENAME = "pmo-git-status.json"
PMO_GIT_MAX_SUBMODULES_DEFAULT = 24
PMO_GIT_CMD_TIMEOUT_SEC = 4.5
PMO_GIT_MAX_PREVIEW_LINES = 6
_PMO_GIT_EXCLUDED_SUBMODULE_RE = re.compile(
    r"(?:^|/)(?:eval-apps|meta-[a-z0-9_-]+-apps)(?:/|$)", re.IGNORECASE
)
_PMO_GIT_CONFLICT_LINE_RE = re.compile(r"^(?:UU|AA|DD|AU|UA|DU|UD)\s")
_PMO_GIT_SUBMODULE_HDR_RE = re.compile(r'^\s*\[submodule\s+"([^"]+)"\]\s*$')
_PMO_GIT_SUBMODULE_KV_RE = re.compile(r"^\s*(path|url)\s*=\s*(.+?)\s*$")
_PMO_GIT_FINGERPRINT_CACHE: Dict[Tuple[str, str], Tuple[int, int, str, Dict[str, Any]]] = {}


def _format_kst_timestamp(dt_utc: datetime) -> str:
    """Format a UTC datetime into KST (`YYYY-MM-DD HH:MM:SS KST`)."""
    kst_dt = dt_utc.astimezone(timezone(timedelta(hours=9)))
    return kst_dt.strftime("%Y-%m-%d %H:%M:%S KST")


def _safe_read_utf8_file(path: pathlib.Path) -> Optional[str]:
    try:
        if not path.is_file():
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _resolve_git_dir(repo_dir: pathlib.Path) -> Optional[pathlib.Path]:
    """Resolve actual `.git` directory for a repo or submodule (handles `gitdir:` pointer files)."""
    dot_git = repo_dir / ".git"
    try:
        if dot_git.is_dir():
            return dot_git
        if dot_git.is_file():
            raw = _safe_read_utf8_file(dot_git)
            if not raw:
                return None
            m = re.search(r"^\s*gitdir:\s*(.+?)\s*$", raw, re.IGNORECASE | re.MULTILINE)
            if not m:
                return None
            return (repo_dir / m.group(1).strip()).resolve()
    except OSError:
        return None
    return None


def _read_ref_from_git_dir(git_dir: pathlib.Path, ref_name: str) -> Optional[str]:
    loose_path = git_dir.joinpath(*ref_name.split("/"))
    loose_val = _safe_read_utf8_file(loose_path)
    if loose_val and loose_val.strip():
        return loose_val.strip()[:40]

    packed_val = _safe_read_utf8_file(git_dir / "packed-refs")
    if packed_val:
        for line in packed_val.splitlines():
            if not line or line.startswith("#") or line.startswith("^"):
                continue
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1] == ref_name:
                return parts[0][:40]
    return None


def _read_head_hash_from_git_dir(git_dir: Optional[pathlib.Path]) -> Optional[str]:
    """Resolve HEAD commit hash purely via direct `.git` file reads (zero subprocess)."""
    if git_dir is None:
        return None
    head_raw = _safe_read_utf8_file(git_dir / "HEAD")
    if not head_raw:
        return None
    trimmed = head_raw.strip()
    if not trimmed:
        return None
    m = re.match(r"^ref:\s*(\S+)$", trimmed, re.IGNORECASE)
    if not m:
        return trimmed[:40]
    ref_name = m.group(1)

    resolved_hash = _read_ref_from_git_dir(git_dir, ref_name)
    if resolved_hash:
        return f"{ref_name}@{resolved_hash}"

    commondir_raw = _safe_read_utf8_file(git_dir / "commondir")
    if commondir_raw and commondir_raw.strip():
        common_dir = (git_dir / commondir_raw.strip()).resolve()
        common_hash = _read_ref_from_git_dir(common_dir, ref_name)
        if common_hash:
            return f"{ref_name}@{common_hash}"

    return f"{ref_name}@unborn"


def _parse_gitmodules(repo_root: pathlib.Path) -> List[Dict[str, str]]:
    """Parse `.gitmodules` entries (`name`, `path`, `url`) directly from disk without spawning git."""
    raw = _safe_read_utf8_file(repo_root / ".gitmodules")
    if not raw:
        return []
    entries: List[Dict[str, str]] = []
    current: Optional[Dict[str, str]] = None
    for line in raw.splitlines():
        sec = _PMO_GIT_SUBMODULE_HDR_RE.match(line)
        if sec:
            if current and current.get("path"):
                entries.append(current)
            current = {"name": sec.group(1), "path": "", "url": ""}
            continue
        if current is None:
            continue
        kv = _PMO_GIT_SUBMODULE_KV_RE.match(line)
        if kv:
            current[kv.group(1)] = kv.group(2).strip()
    if current and current.get("path"):
        entries.append(current)
    return entries


def compute_git_commit_fingerprint(
    repo_root: pathlib.Path,
    *,
    max_submodules: int = PMO_GIT_MAX_SUBMODULES_DEFAULT,
) -> Dict[str, Any]:
    """Compute zero-subprocess commit fingerprint across super repo and `.gitmodules` submodules (HRN-REQ-043).

    Reads `.git/HEAD`, resolved loose/packed refs, and submodule HEADs directly from disk.
    Returns `{"ok", "fingerprint", "head_count", "heads"}` matching geonGraph Board's exact SHA-256 format.
    """
    try:
        resolved = pathlib.Path(repo_root).expanduser().resolve()
    except OSError:
        return {"ok": False, "fingerprint": None, "head_count": 0, "heads": {}}

    super_git_dir = _resolve_git_dir(resolved)
    if super_git_dir is None:
        return {"ok": False, "fingerprint": None, "head_count": 0, "heads": {}}

    heads: Dict[str, str] = {}
    super_head = _read_head_hash_from_git_dir(super_git_dir)
    if super_head:
        heads["."] = super_head

    for sub in _parse_gitmodules(resolved)[:max_submodules]:
        sub_rel = sub["path"].replace("\\", "/")
        sub_dir = resolved / sub_rel
        sub_git_dir = _resolve_git_dir(sub_dir)
        if sub_git_dir is None:
            cand = super_git_dir / "modules" / sub["name"]
            if cand.is_dir():
                sub_git_dir = cand
        h = _read_head_hash_from_git_dir(sub_git_dir)
        if h:
            heads[sub_rel] = h

    keys = sorted(heads.keys())
    payload = "\n".join(f"{k}={heads[k]}" for k in keys)
    fingerprint = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    return {
        "ok": True,
        "fingerprint": fingerprint,
        "head_count": len(keys),
        "heads": heads,
    }


def _run_git_readonly(
    repo_dir: pathlib.Path,
    args: List[str],
    *,
    timeout_sec: float = PMO_GIT_CMD_TIMEOUT_SEC,
    strip: bool = True,
) -> Tuple[bool, str, str]:
    """Execute a strictly read-only `git --no-optional-locks` command with timeout (zero network fetch)."""
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", *args],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            check=False,
        )
        out = proc.stdout.strip() if strip else proc.stdout.rstrip("\r\n")
        err = proc.stderr.strip()
        return proc.returncode == 0, out, err
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, "", str(exc)


def _inspect_single_git_repo(
    repo_dir: pathlib.Path,
    *,
    group: str,
    included_in_main: bool,
    name: str,
    url: str = "",
) -> Dict[str, Any]:
    """Inspect a single git repository in read-only mode (no network access)."""
    branch_ok, branch_out, _ = _run_git_readonly(repo_dir, ["rev-parse", "--abbrev-ref", "HEAD"])
    rev_ok, rev_out, _ = _run_git_readonly(repo_dir, ["rev-parse", "--short=8", "HEAD"])
    status_ok, status_out, _ = _run_git_readonly(repo_dir, ["status", "--porcelain"], strip=False)
    log_ok, log_out, _ = _run_git_readonly(repo_dir, ["log", "-1", "--format=%s%x1f%cI"])

    branch = branch_out if (branch_ok and branch_out) else "unknown"
    branch_rev = rev_out if (rev_ok and rev_out) else "—"
    is_detached = branch == "HEAD"

    origin_synced = False
    if not is_detached and branch != "unknown" and branch_rev != "—":
        orig_ok, orig_out, _ = _run_git_readonly(
            repo_dir, ["rev-parse", "--short=8", f"refs/remotes/origin/{branch}"]
        )
        if orig_ok and orig_out:
            origin_synced = orig_out == branch_rev

    main_rev = "—"
    main_synced = False
    m_ok, m_out, _ = _run_git_readonly(repo_dir, ["rev-parse", "--short=8", "refs/heads/main"])
    if not (m_ok and m_out):
        m_ok, m_out, _ = _run_git_readonly(repo_dir, ["rev-parse", "--short=8", "refs/remotes/origin/main"])
    if m_ok and m_out:
        main_rev = m_out
        main_synced = branch_rev != "—" and main_rev == branch_rev

    porcelain_lines = [ln for ln in status_out.splitlines() if ln.strip()] if (status_ok and status_out) else []
    has_conflict = any(_PMO_GIT_CONFLICT_LINE_RE.match(ln) for ln in porcelain_lines)
    if has_conflict:
        tree_state = "conflict"
    elif porcelain_lines:
        tree_state = "dirty"
    elif is_detached:
        tree_state = "detached"
    else:
        tree_state = "clean"

    commit_subject = ""
    commit_ts = ""
    if log_ok and log_out:
        parts = log_out.split("\x1f", 1)
        commit_subject = parts[0].strip()
        if len(parts) > 1:
            commit_ts = parts[1].strip()

    eff_url = url
    if not eff_url:
        u_ok, u_out, _ = _run_git_readonly(repo_dir, ["remote", "get-url", "origin"])
        if u_ok and u_out:
            eff_url = u_out

    note_parts: List[str] = []
    if tree_state == "dirty":
        note_parts.append(f"미커밋 {len(porcelain_lines)}건")
    elif tree_state == "conflict":
        note_parts.append(f"충돌 {len(porcelain_lines)}건")
    elif tree_state == "detached":
        note_parts.append("detached HEAD")
    if commit_subject:
        note_parts.append(commit_subject[:90])

    return {
        "group": group,
        "included_in_main": bool(included_in_main),
        "name": name,
        "url": eff_url,
        "branch": branch,
        "branch_rev": branch_rev,
        "origin_synced": bool(origin_synced),
        "main_rev": main_rev,
        "main_synced": bool(main_synced),
        "tree_state": tree_state,
        "dirty_count": len(porcelain_lines),
        "changed_preview": porcelain_lines[:PMO_GIT_MAX_PREVIEW_LINES],
        "commit_subject": commit_subject,
        "commit_ts": commit_ts,
        "note": " · ".join(note_parts) if note_parts else "clean",
    }


def collect_pmo_git_status(
    repo_root: pathlib.Path,
    refresh_trigger: str = "pmo_snapshot",
    *,
    max_submodules: int = PMO_GIT_MAX_SUBMODULES_DEFAULT,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Collect read-only Git status across `. (super)` and `.gitmodules` submodules (HRN-REQ-043).

    Uses `git --no-optional-locks` with timeout and zero network fetch.
    Returns the exact JSON schema consumed by the observation board.
    """
    resolved = pathlib.Path(repo_root).expanduser().resolve()
    super_git_dir = _resolve_git_dir(resolved)
    if super_git_dir is None:
        raise ValueError(f"not_a_git_repository:{resolved}")

    fp = compute_git_commit_fingerprint(resolved, max_submodules=max_submodules)
    repos: List[Dict[str, Any]] = [
        _inspect_single_git_repo(
            resolved,
            group="Super",
            included_in_main=True,
            name=". (super)",
            url="",
        )
    ]

    non_app_idx = 1
    app_idx = 1
    for sub in _parse_gitmodules(resolved)[:max_submodules]:
        norm_rel = sub["path"].replace("\\", "/")
        sub_dir = resolved / norm_rel
        if _resolve_git_dir(sub_dir) is None:
            continue
        is_app_excluded = bool(_PMO_GIT_EXCLUDED_SUBMODULE_RE.search(norm_rel))
        if is_app_excluded:
            group = f"앱 {app_idx} (제외)"
            app_idx += 1
        else:
            group = f"서브 {non_app_idx}"
            non_app_idx += 1
        repos.append(
            _inspect_single_git_repo(
                sub_dir,
                group=group,
                included_in_main=not is_app_excluded,
                name=norm_rel,
                url=sub.get("url", ""),
            )
        )

    total = len(repos)
    clean_count = sum(1 for r in repos if r["tree_state"] == "clean")
    dirty_count = sum(1 for r in repos if r["tree_state"] in {"dirty", "conflict"})
    origin_synced_count = sum(1 for r in repos if r["origin_synced"])
    active_branch = repos[0]["branch"] if repos else "unknown"

    now_dt = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    checked_at_utc = now_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    checked_at_kst = _format_kst_timestamp(now_dt)

    overall_summary = (
        f"총 {total}개 리포지토리 · clean {clean_count}/{total} · "
        f"미커밋/이상 {dirty_count}건 · origin 일치 {origin_synced_count}/{total}"
    )

    return {
        "schema_version": "1.0",
        "repo_root": str(resolved),
        "checked_at": checked_at_kst,
        "checked_at_utc": checked_at_utc,
        "commit_fingerprint": fp["fingerprint"],
        "head_count": int(fp["head_count"]),
        "refresh_trigger": str(refresh_trigger or "pmo_snapshot"),
        "active_branch": active_branch,
        "overall_summary": overall_summary,
        "repositories": repos,
    }


def write_pmo_git_status_atomic(config_dir: pathlib.Path, payload: Dict[str, Any]) -> pathlib.Path:
    """Atomically write `<config_dir>/pmo-git-status.json` with symlink defense, fsync, and os.replace."""
    cfg_abs = _anchor_heartbeat_dir(pathlib.Path(config_dir))
    _validate_non_symlink_dir_chain(cfg_abs, must_exist=False)
    cfg_abs.mkdir(parents=True, exist_ok=True)
    _validate_non_symlink_dir_chain(cfg_abs, must_exist=True)

    target = cfg_abs / PMO_GIT_STATUS_FILENAME
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        st = None
    if st is not None and (dlc._is_symlink_or_reparse_point(st) or not stat.S_ISREG(st.st_mode)):
        raise PmoSymlinkError("symlinked_git_status_path_forbidden")

    serialized = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    _atomic_write_text_strict(target, serialized)
    return target


def _resolve_git_config_dir(
    config_dir: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> pathlib.Path:
    """Resolve PMO git-status config directory (`--config-dir` > `HARNESS_CONFIG_DIR` > `~/.config/ai-harness`)."""
    if config_dir is not None and str(config_dir).strip():
        return pathlib.Path(str(config_dir).strip()).expanduser()
    env_map = os.environ if env is None else env
    cfg_env = str(env_map.get("HARNESS_CONFIG_DIR") or "").strip()
    if cfg_env:
        return pathlib.Path(cfg_env).expanduser()
    return pathlib.Path.home() / ".config" / "ai-harness"


def _read_existing_pmo_git_status(target: pathlib.Path, cfg_abs: pathlib.Path) -> Optional[Dict[str, Any]]:
    try:
        raw = dlc.read_regular_file_bytes_nonblocking(target, anchor_root=cfg_abs)
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def maybe_refresh_pmo_git_status_on_commit(
    repo_root: pathlib.Path,
    config_dir: pathlib.Path,
    force: bool = False,
) -> Dict[str, Any]:
    """Commit-triggered read-only Git status updater (zero git subprocess on cache hit, HRN-REQ-043).

    Refreshes `<config_dir>/pmo-git-status.json` ONLY when:
    - `force=True` (`refresh_trigger="pmo_manual"`), OR
    - `pmo-git-status.json` does not exist / is unreadable / belongs to another repo (`refresh_trigger="pmo_snapshot"`), OR
    - `compute_git_commit_fingerprint(repo_root)` changed since the persisted snapshot (`refresh_trigger="pmo_commit_detected"`).

    Never raises on missing/invalid repos or git errors (fail-safe for PMO daemon/tick cycles).
    """
    try:
        cfg_abs = _anchor_heartbeat_dir(pathlib.Path(config_dir))
        target = cfg_abs / PMO_GIT_STATUS_FILENAME
    except Exception as exc:
        return {
            "ok": False,
            "refreshed": False,
            "reason": f"invalid_config_dir:{exc}",
            "refresh_trigger": None,
            "repo_root": str(repo_root),
            "output_path": None,
            "commit_fingerprint": None,
            "head_count": 0,
        }

    try:
        resolved_repo = pathlib.Path(repo_root).expanduser().resolve()
    except OSError as exc:
        return {
            "ok": False,
            "refreshed": False,
            "reason": f"invalid_repo_root:{exc}",
            "refresh_trigger": None,
            "repo_root": str(repo_root),
            "output_path": str(target),
            "commit_fingerprint": None,
            "head_count": 0,
        }

    fp = compute_git_commit_fingerprint(resolved_repo)
    if not fp.get("ok") or not fp.get("fingerprint"):
        return {
            "ok": False,
            "refreshed": False,
            "reason": "not_a_git_repository",
            "refresh_trigger": None,
            "repo_root": str(resolved_repo),
            "output_path": str(target),
            "commit_fingerprint": None,
            "head_count": 0,
        }

    cur_fp = str(fp["fingerprint"])
    cache_key = (str(cfg_abs), str(resolved_repo))

    prev_doc: Optional[Dict[str, Any]] = None
    prev_fp_for_repo: Optional[str] = None
    try:
        st_target = os.lstat(target)
        if not dlc._is_symlink_or_reparse_point(st_target) and stat.S_ISREG(st_target.st_mode):
            cached_entry = _PMO_GIT_FINGERPRINT_CACHE.get(cache_key)
            if (
                not force
                and cached_entry is not None
                and cached_entry[0] == st_target.st_mtime_ns
                and cached_entry[1] == st_target.st_size
                and cached_entry[2] == cur_fp
            ):
                meta = cached_entry[3]
                return {
                    "ok": True,
                    "refreshed": False,
                    "reason": "commit_fingerprint_unchanged",
                    "refresh_trigger": meta.get("refresh_trigger"),
                    "repo_root": str(resolved_repo),
                    "output_path": str(target),
                    "commit_fingerprint": cur_fp,
                    "head_count": int(fp["head_count"]),
                    "repository_count": meta.get("repository_count", 0),
                    "active_branch": meta.get("active_branch"),
                    "checked_at": meta.get("checked_at"),
                    "checked_at_utc": meta.get("checked_at_utc"),
                    "overall_summary": meta.get("overall_summary"),
                }

            prev_doc = _read_existing_pmo_git_status(target, cfg_abs)
            if prev_doc and isinstance(prev_doc.get("commit_fingerprint"), str):
                prev_root_raw = str(prev_doc.get("repo_root") or "").strip()
                same_repo = False
                if prev_root_raw:
                    try:
                        same_repo = pathlib.Path(prev_root_raw).expanduser().resolve() == resolved_repo
                    except OSError:
                        same_repo = prev_root_raw == str(resolved_repo)
                if same_repo:
                    prev_fp_for_repo = prev_doc["commit_fingerprint"]
                    if not force and prev_fp_for_repo == cur_fp:
                        meta = {
                            "refresh_trigger": prev_doc.get("refresh_trigger"),
                            "repository_count": len(prev_doc.get("repositories") or []),
                            "active_branch": prev_doc.get("active_branch"),
                            "checked_at": prev_doc.get("checked_at"),
                            "checked_at_utc": prev_doc.get("checked_at_utc"),
                            "overall_summary": prev_doc.get("overall_summary"),
                        }
                        _PMO_GIT_FINGERPRINT_CACHE[cache_key] = (
                            st_target.st_mtime_ns,
                            st_target.st_size,
                            cur_fp,
                            meta,
                        )
                        return {
                            "ok": True,
                            "refreshed": False,
                            "reason": "commit_fingerprint_unchanged",
                            "refresh_trigger": meta["refresh_trigger"],
                            "repo_root": str(resolved_repo),
                            "output_path": str(target),
                            "commit_fingerprint": cur_fp,
                            "head_count": int(fp["head_count"]),
                            "repository_count": meta["repository_count"],
                            "active_branch": meta["active_branch"],
                            "checked_at": meta["checked_at"],
                            "checked_at_utc": meta["checked_at_utc"],
                            "overall_summary": meta["overall_summary"],
                        }
    except FileNotFoundError:
        prev_doc = None
    except Exception:
        prev_doc = None

    if force:
        trigger = "pmo_manual"
    elif prev_fp_for_repo is not None and prev_fp_for_repo != cur_fp:
        trigger = "pmo_commit_detected"
    else:
        trigger = "pmo_snapshot"

    try:
        payload = collect_pmo_git_status(resolved_repo, refresh_trigger=trigger)
        written_path = write_pmo_git_status_atomic(cfg_abs, payload)
        try:
            st_new = os.lstat(written_path)
            _PMO_GIT_FINGERPRINT_CACHE[cache_key] = (
                st_new.st_mtime_ns,
                st_new.st_size,
                str(payload["commit_fingerprint"]),
                {
                    "refresh_trigger": payload["refresh_trigger"],
                    "repository_count": len(payload["repositories"]),
                    "active_branch": payload["active_branch"],
                    "checked_at": payload["checked_at"],
                    "checked_at_utc": payload["checked_at_utc"],
                    "overall_summary": payload["overall_summary"],
                },
            )
        except OSError:
            pass
        return {
            "ok": True,
            "refreshed": True,
            "reason": trigger,
            "refresh_trigger": payload["refresh_trigger"],
            "repo_root": payload["repo_root"],
            "output_path": str(written_path),
            "commit_fingerprint": payload["commit_fingerprint"],
            "head_count": payload["head_count"],
            "repository_count": len(payload["repositories"]),
            "active_branch": payload["active_branch"],
            "checked_at": payload["checked_at"],
            "checked_at_utc": payload["checked_at_utc"],
            "overall_summary": payload["overall_summary"],
        }
    except Exception as exc:
        return {
            "ok": False,
            "refreshed": False,
            "reason": f"git_status_refresh_failed:{exc}",
            "refresh_trigger": trigger,
            "repo_root": str(resolved_repo),
            "output_path": str(target),
            "commit_fingerprint": cur_fp,
            "head_count": int(fp["head_count"]),
        }


def _run_daemon_loop(
    *,
    repo_root: pathlib.Path,
    task_root: Optional[pathlib.Path],
    adapter_id: Optional[str],
    isolation_driver: str,
    worker_cmd: Optional[str],
    once: bool,
    poll_interval: float,
    heartbeat_dir: Optional[str] = None,
    no_heartbeat: bool = False,
) -> int:
    """Run PMO daemon with atomic PID/heartbeat output and SIGTERM/SIGINT clean stop (§2.1–§2.4)."""
    if not isinstance(poll_interval, (int, float)) or isinstance(poll_interval, bool):
        raise ValueError("invalid_poll_interval")
    if not math.isfinite(float(poll_interval)) or float(poll_interval) <= 0.0:
        raise ValueError("invalid_poll_interval")

    hb_dir = _resolve_heartbeat_dir(
        heartbeat_dir=heartbeat_dir,
        no_heartbeat=no_heartbeat,
        once=once,
    )

    repo_r = pathlib.Path(repo_root).resolve()
    task_r = pathlib.Path(task_root).resolve() if task_root else repo_r
    eff_iso = _validate_dispatch_policy(repo_r, isolation_driver, adapter_id=adapter_id)
    eff_worker_cmd = _resolve_worker_cmd(worker_cmd)
    if not eff_worker_cmd:
        raise ValueError("missing_worker_command_for_daemon")
    resolved_adapter = al.resolve_adapter_id(repo_r, adapter_id=adapter_id)

    if hb_dir is not None:
        _ensure_non_symlink_heartbeat_paths(hb_dir, create=False)

    stop_event = threading.Event()
    prev_handlers: Dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        def _handle_stop(_signum: int, _frame: Any) -> None:
            stop_event.set()

        sigs = [signal.SIGINT]
        if hasattr(signal, "SIGTERM"):
            sigs.append(signal.SIGTERM)
        for sig in sigs:
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle_stop)

    started_at_utc = _utc_now()
    tasks_dir = task_r / ".agents" / ".tasks"
    recovered_on_boot = False
    clean_stop = False
    try:
        if hb_dir is not None:
            _write_heartbeat_files(
                hb_dir,
                state="running",
                started_at_utc=started_at_utc,
                tick_interval_sec=float(poll_interval),
                adapter_id_resolved=resolved_adapter,
                task_r=task_r,
                write_pid=True,
            )
            try:
                maybe_refresh_pmo_git_status_on_commit(task_r, hb_dir, force=False)
            except Exception:
                pass

        try:
            while True:
                if tasks_dir.is_dir():
                    for td in sorted(tasks_dir.iterdir(), key=lambda p: p.name):
                        if stop_event.is_set():
                            break
                        if td.is_dir() and (td / "status.yml").is_file():
                            eff_iso = _validate_dispatch_policy(repo_r, isolation_driver, adapter_id=adapter_id)
                            if not recovered_on_boot:
                                recover_task(
                                    task_r, repo_r, td.name,
                                    isolation_driver=eff_iso, adapter_id=adapter_id, worker_cmd=eff_worker_cmd,
                                )
                            process_inbox(task_r, repo_r, td.name)
                            dispatch_reserved(
                                task_r, repo_r, td.name,
                                isolation_driver=eff_iso, adapter_id=adapter_id, worker_cmd=eff_worker_cmd,
                            )
                recovered_on_boot = True
                if hb_dir is not None:
                    _write_heartbeat_files(
                        hb_dir,
                        state="running",
                        started_at_utc=started_at_utc,
                        tick_interval_sec=float(poll_interval),
                        adapter_id_resolved=resolved_adapter,
                        task_r=task_r,
                        write_pid=False,
                    )
                    try:
                        maybe_refresh_pmo_git_status_on_commit(task_r, hb_dir, force=False)
                    except Exception:
                        pass
                if once or stop_event.is_set():
                    clean_stop = True
                    break
                if stop_event.wait(timeout=float(poll_interval)):
                    clean_stop = True
                    break
        except KeyboardInterrupt:
            clean_stop = True

        if clean_stop:
            if hb_dir is not None:
                _write_heartbeat_files(
                    hb_dir,
                    state="stopped",
                    started_at_utc=started_at_utc,
                    tick_interval_sec=float(poll_interval),
                    adapter_id_resolved=resolved_adapter,
                    task_r=task_r,
                    write_pid=False,
                )
                _remove_own_pid_file(hb_dir)
            return 0
    finally:
        for sig, prev in prev_handlers.items():
            try:
                signal.signal(sig, prev)
            except Exception:
                pass
    return 1


def _build_cli_parser(use_structured_json: bool) -> argparse.ArgumentParser:
    parser_cls = _StructuredJsonArgumentParser if use_structured_json else argparse.ArgumentParser
    parser = parser_cls(description="AI Harness PMO CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init")
    p_init.add_argument("--task-root", required=True)
    p_init.add_argument("--task-id", required=True)
    p_init.add_argument("--lease-id", default="LEASE-20261206T000000Z-pm01")
    p_init.add_argument("--holder-client", default="antigravity")
    p_init.add_argument("--holder-session-id", default="session-001")

    for name in ("tick", "recover", "wait", "abort-run"):
        sp = sub.add_parser(name)
        sp.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT))
        sp.add_argument("--task-root", required=True)
        sp.add_argument("--task-id", required=True)
        if name == "tick":
            sp.add_argument("--isolation-driver", default="auto")
            sp.add_argument("--adapter", default=None)
            sp.add_argument("--worker-cmd", default=None)
        elif name == "recover":
            sp.add_argument("--isolation-driver", default="auto")
            sp.add_argument("--adapter", default=None)
            sp.add_argument("--worker-cmd", default=None)
        elif name == "wait":
            sp.add_argument("--session-id", required=True)
        elif name == "abort-run":
            sp.add_argument("--run-id", required=True)
            sp.add_argument("--reason", default="timeout")

    p_d = sub.add_parser("daemon")
    p_d.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT))
    p_d.add_argument("--task-root", default=None)
    p_d.add_argument("--adapter", default=None)
    p_d.add_argument("--isolation-driver", default="auto")
    p_d.add_argument("--worker-cmd", default=None)
    p_d.add_argument("--once", action="store_true")
    p_d.add_argument("--poll-interval", type=float, default=2.0)
    p_d.add_argument("--heartbeat-dir", default=None)
    p_d.add_argument("--no-heartbeat", action="store_true")

    p_sub = sub.add_parser("submit")
    p_sub.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT))
    p_sub.add_argument("--task-root", default=str(REPO_ROOT_DEFAULT))
    p_sub.add_argument("--task-id", required=True)
    p_sub.add_argument("--command-file", required=True)
    p_sub.add_argument("--isolation-driver", default="auto")
    p_sub.add_argument("--adapter", default=None)
    p_sub.add_argument("--worker-cmd", default=None)
    p_sub.add_argument("--no-tick", action="store_true")
    p_sub.add_argument("--dry-run", action="store_true")

    p_ho = sub.add_parser("handover")
    p_ho.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT))
    p_ho.add_argument("--task-root", default=str(REPO_ROOT_DEFAULT))
    p_ho.add_argument("--task-id", required=True)
    p_ho.add_argument("--client", default="antigravity")
    p_ho.add_argument("--session-id", default="session-001")
    p_ho.add_argument("--lease-id", default="")
    p_ho.add_argument("--no-tick", action="store_true")

    p_gs = sub.add_parser("git-sync")
    p_gs.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT))
    p_gs.add_argument("--config-dir", default=None)
    p_gs.add_argument("--force", action="store_true")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    eff_argv = list(sys.argv[1:] if argv is None else argv)
    use_structured = bool(eff_argv and eff_argv[0] in {"submit", "handover"})
    parser = _build_cli_parser(use_structured)

    if use_structured:
        try:
            args = parser.parse_args(eff_argv)
        except _StructuredCliArgError as exc:
            payload = _make_structured_payload(
                ok=False,
                command_outcome="validation_error",
                reason=str(exc),
            )
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return 2
    else:
        args = parser.parse_args(eff_argv)

    if args.cmd == "submit":
        rc, payload = submit_command(
            repo_root=pathlib.Path(args.repo_root),
            task_root=pathlib.Path(args.task_root),
            task_id=args.task_id,
            command_file=args.command_file,
            isolation_driver=args.isolation_driver,
            adapter_id=args.adapter,
            worker_cmd=args.worker_cmd,
            no_tick=bool(args.no_tick),
            dry_run=bool(args.dry_run),
        )
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return rc

    if args.cmd == "handover":
        rc, payload = handover_command(
            repo_root=pathlib.Path(args.repo_root),
            task_root=pathlib.Path(args.task_root),
            task_id=args.task_id,
            client=args.client,
            session_id=args.session_id,
            lease_id=args.lease_id,
            no_tick=bool(args.no_tick),
        )
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return rc

    if args.cmd == "init":
        p = init_task(
            pathlib.Path(args.task_root), args.task_id,
            lease_id=args.lease_id, holder_client=args.holder_client, holder_session_id=args.holder_session_id,
        )
        print(json.dumps({"ok": True, "status_path": str(p)}))
        return 0
    if args.cmd == "tick":
        task_r = pathlib.Path(os.path.realpath(args.task_root))
        repo_r = pathlib.Path(os.path.realpath(args.repo_root))
        eff_iso = _validate_dispatch_policy(repo_r, args.isolation_driver, adapter_id=args.adapter)
        eff_worker_cmd = _resolve_worker_cmd(args.worker_cmd)
        task_dir = _ensure_non_symlink_task_paths(task_r, args.task_id)
        with pmo_lock(task_dir):
            _ensure_non_symlink_task_paths(task_r, args.task_id)
            req_doc = cv.load_yaml_strict(task_dir / "task-request.yml")
            st_doc = cv.load_yaml_strict(task_dir / "status.yml")
            if eff_worker_cmd is None and _batch_requires_worker_cmd_dryrun(
                task_r, repo_r, args.task_id, req_doc, st_doc, include_inbox=True
            ):
                raise ValueError("missing_worker_command_for_dispatch")
            inbox_res, should_dispatch = _process_inbox_locked(task_r, repo_r, args.task_id)
        if should_dispatch:
            disp_res = dispatch_reserved(
                task_r, repo_r, args.task_id,
                isolation_driver=eff_iso, adapter_id=args.adapter, worker_cmd=eff_worker_cmd,
            )
        else:
            disp_res = []
        try:
            maybe_refresh_pmo_git_status_on_commit(task_r, _resolve_git_config_dir(), force=False)
        except Exception:
            pass
        print(json.dumps({"ok": True, "inbox": inbox_res, "dispatched": disp_res}, indent=2))
        return 0
    if args.cmd == "git-sync":
        cfg_dir = _resolve_git_config_dir(args.config_dir)
        res = maybe_refresh_pmo_git_status_on_commit(
            pathlib.Path(args.repo_root),
            cfg_dir,
            force=bool(args.force),
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if args.cmd == "recover":
        act = recover_task(
            pathlib.Path(args.task_root), pathlib.Path(args.repo_root), args.task_id,
            isolation_driver=args.isolation_driver, adapter_id=args.adapter, worker_cmd=args.worker_cmd,
        )
        print(json.dumps({"ok": True, "actions": act}, indent=2))
        return 0
    if args.cmd == "wait":
        evs = wait_events(pathlib.Path(args.task_root), args.task_id, args.session_id)
        print(json.dumps({"ok": True, "events": evs}, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "abort-run":
        out = abort_run(pathlib.Path(args.task_root), pathlib.Path(args.repo_root), args.task_id, args.run_id, args.reason)
        print(json.dumps(out, indent=2))
        return 0
    if args.cmd == "daemon":
        return _run_daemon_loop(
            repo_root=pathlib.Path(args.repo_root),
            task_root=pathlib.Path(args.task_root) if args.task_root else None,
            adapter_id=args.adapter,
            isolation_driver=args.isolation_driver,
            worker_cmd=args.worker_cmd,
            once=bool(args.once),
            poll_interval=float(args.poll_interval),
            heartbeat_dir=args.heartbeat_dir,
            no_heartbeat=bool(args.no_heartbeat),
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())
