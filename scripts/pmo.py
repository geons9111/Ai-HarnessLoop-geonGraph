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
import hashlib
import json
import os
import pathlib
import shutil
import sys
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple

import yaml

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import adapter_loader as al  # noqa: E402
import boundary_runner as br  # noqa: E402
import contract_validator as cv  # noqa: E402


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


def _is_pid_alive_int(pid: int) -> Optional[bool]:
    """Return True if alive, False if dead, or None if indeterminate (never treat unknown as dead)."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            h = k32.OpenProcess(0x1000, False, int(pid))
            if not h:
                err = ctypes.get_last_error()
                if err == 5:  # ERROR_ACCESS_DENIED: process exists
                    return True
                if err == 87:  # ERROR_INVALID_PARAMETER: process does not exist
                    return False
                return None
            try:
                code = ctypes.c_ulong()
                ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
                if not ok:
                    return None
                return code.value == 259  # STILL_ACTIVE
            finally:
                k32.CloseHandle(h)
        except Exception:
            return None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None


@contextlib.contextmanager
def _reclaim_guard_lock(task_dir: pathlib.Path, reclaim_stale_sec: float = 30.0) -> Iterator[bool]:
    """Serialize stale-lock reclaimers with a dedicated exclusive reclaim mutex."""
    reclaim_path = task_dir / ".pmo.reclaim.lock"
    acquired = False
    for attempt in range(2):
        try:
            fd = os.open(str(reclaim_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            try:
                os.write(fd, f"pid={os.getpid()} ts={_utc_now()}\n".encode("utf-8"))
            finally:
                os.close(fd)
            acquired = True
            break
        except FileExistsError:
            if attempt == 0:
                try:
                    raw = reclaim_path.read_text(encoding="utf-8", errors="ignore").strip()
                    rec_pid: Optional[int] = None
                    for tok in raw.split():
                        if tok.startswith("pid="):
                            try:
                                rec_pid = int(tok.split("=", 1)[1])
                            except ValueError:
                                pass
                    rec_alive = _is_pid_alive_int(rec_pid) if rec_pid is not None else None
                    age = time.time() - reclaim_path.stat().st_mtime
                    if rec_alive is False or (rec_alive is None and age >= reclaim_stale_sec):
                        reclaim_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
            break
        except OSError:
            break
    try:
        yield acquired
    finally:
        if acquired:
            for _ in range(10):
                try:
                    reclaim_path.unlink(missing_ok=True)
                    break
                except PermissionError:
                    time.sleep(0.005)
                except OSError:
                    break


def _try_reclaim_stale_lock(lock_path: pathlib.Path, stale_after_sec: float) -> bool:
    """Reclaim .pmo.lock ONLY under reclaim guard mutex after verifying identical token/holder state."""
    with _reclaim_guard_lock(lock_path.parent) as guard_ok:
        if not guard_ok:
            return False
        try:
            st_before = os.stat(lock_path)
            raw = lock_path.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            return False

        pid_val: Optional[int] = None
        ts_dt: Optional[datetime] = None
        for tok in raw.split():
            if tok.startswith("pid="):
                try:
                    pid_val = int(tok.split("=", 1)[1])
                except ValueError:
                    pass
            elif tok.startswith("ts="):
                try:
                    ts_dt = datetime.fromisoformat(tok.split("=", 1)[1].replace("Z", "+00:00"))
                except ValueError:
                    pass

        should_reclaim = False
        age = max(0.0, time.time() - st_before.st_mtime)
        if pid_val is not None:
            alive = _is_pid_alive_int(pid_val)
            if alive is True:
                return False
            if alive is False:
                should_reclaim = True
            elif ts_dt is not None:
                if (datetime.now(timezone.utc) - ts_dt).total_seconds() >= stale_after_sec:
                    should_reclaim = True
            elif age >= stale_after_sec:
                should_reclaim = True
        else:
            if age >= stale_after_sec or (not raw and age >= 1.0):
                should_reclaim = True

        if not should_reclaim:
            return False

        # Re-verify object identity & content immediately before moving
        try:
            st_check = os.stat(lock_path)
            raw_check = lock_path.read_text(encoding="utf-8", errors="ignore").strip()
            if raw_check != raw:
                return False
            if st_before.st_ino and st_check.st_ino and st_check.st_ino != st_before.st_ino:
                return False
        except OSError:
            return False

        stale_tmp = lock_path.parent / f".pmo.lock.stale.{os.getpid()}.{uuid.uuid4().hex[:8]}"
        try:
            os.replace(lock_path, stale_tmp)
            for _ in range(10):
                try:
                    stale_tmp.unlink(missing_ok=True)
                    break
                except PermissionError:
                    time.sleep(0.005)
                except OSError:
                    break
            return True
        except OSError:
            return False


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


def _unlink_owned_lock(lock_path: pathlib.Path, lock_token: str) -> None:
    """Release .pmo.lock ONLY if it still contains this holder's lock_token."""
    expected_marker = f"token={lock_token}"
    for _ in range(10):
        try:
            if not lock_path.exists():
                break
            cur = lock_path.read_text(encoding="utf-8", errors="ignore")
            if expected_marker not in cur.split():
                break
            lock_path.unlink(missing_ok=True)
            break
        except PermissionError:
            time.sleep(0.005)
        except OSError:
            break


@contextlib.contextmanager
def pmo_lock(task_dir: pathlib.Path, timeout_sec: float = 10.0, stale_after_sec: float = 300.0) -> Iterator[pathlib.Path]:
    """Cross-platform exclusive lock on .agents/.tasks/<task_id>/.pmo.lock with token-verified release."""
    task_dir.mkdir(parents=True, exist_ok=True)
    lock_path = task_dir / ".pmo.lock"
    start = time.monotonic()
    deadline = start + timeout_sec
    last_stale_check = start
    stale_check_interval = min(0.1, max(0.02, timeout_sec * 0.25))
    lock_token = uuid.uuid4().hex
    fd: Optional[int] = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, f"pid={os.getpid()} token={lock_token} ts={_utc_now()}\n".encode("utf-8"))
            os.close(fd)
            fd = None
            break
        except FileExistsError:
            now = time.monotonic()
            if now - last_stale_check >= stale_check_interval:
                last_stale_check = now
                if _try_reclaim_stale_lock(lock_path, stale_after_sec):
                    continue
            if now >= deadline:
                raise TimeoutError(f"Timed out acquiring {lock_path}")
            time.sleep(0.015)
        except PermissionError:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out acquiring {lock_path}")
            time.sleep(0.015)
        except Exception:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise
    held_since = time.monotonic()
    try:
        yield lock_path
    finally:
        if (time.monotonic() - held_since) >= stale_after_sec * 0.5:
            with _reclaim_guard_lock(task_dir):
                _unlink_owned_lock(lock_path, lock_token)
        else:
            _unlink_owned_lock(lock_path, lock_token)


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


def process_inbox(task_root: pathlib.Path, repo_root: pathlib.Path, task_id: str) -> List[Dict[str, Any]]:
    """Single-consumer inbox processor holding .pmo.lock; commits state + events atomically."""
    task_root = task_root.resolve()
    repo_root = repo_root.resolve()
    task_dir = task_root / ".agents" / ".tasks" / task_id
    inbox_dir = task_dir / "inbox"
    proc_dir = inbox_dir / "processed"
    rej_dir = inbox_dir / "rejected"
    proc_dir.mkdir(parents=True, exist_ok=True)
    rej_dir.mkdir(parents=True, exist_ok=True)

    outcomes: List[Dict[str, Any]] = []
    cmd_files = sorted(p for p in inbox_dir.glob("*.yml") if p.is_file())
    if not cmd_files:
        return outcomes

    check_schema = json.loads((repo_root / "templates" / "check.schema.json").read_text(encoding="utf-8"))

    with pmo_lock(task_dir):
        req_doc = cv.load_yaml_strict(task_dir / "task-request.yml")
        st_doc = cv.load_yaml_strict(task_dir / "status.yml")

        for cpath in cmd_files:
            cmd = cv.load_yaml_strict(cpath)
            cid = str(cmd.get("command_id") or "")
            action = str(cmd.get("action") or "")
            srole = str(cmd.get("sender_role") or "")
            aid = cmd.get("target_assignment_id")
            sid = cmd.get("target_step_id")
            cmd_rel = f".agents/.tasks/{task_id}/inbox/{cpath.name}"

            if cid in st_doc.get("processed_command_ids", []):
                shutil.move(str(cpath), str(proc_dir / cpath.name))
                outcomes.append({"command_id": cid, "accepted": False, "reason": "duplicate_command_ignored"})
                continue

            if cmd.get("task_id") != task_id:
                append_event_locked(
                    task_dir, task_id=task_id, event_type="pm_command_rejected", severity="warn",
                    summary=f"Command {cid} task_id mismatch", request_version=st_doc["request_version"],
                    evidence_ref=cmd_rel,
                )
                shutil.move(str(cpath), str(rej_dir / cpath.name))
                outcomes.append({"command_id": cid, "accepted": False, "reason": "task_id_mismatch"})
                continue

            def _reject(reason: str, ev_type: str = "pm_command_rejected") -> None:
                append_event_locked(
                    task_dir, task_id=task_id, event_type=ev_type, severity="warn",
                    summary=f"{action} rejected ({cid}): {reason}",
                    request_version=int(st_doc["request_version"]),
                    assignment_id=aid,
                    lease_id=st_doc.get("pm_lease", {}).get("lease_id"),
                    lease_epoch=st_doc.get("pm_lease", {}).get("lease_epoch"),
                    attempted_lease_id=cmd.get("lease_id"),
                    attempted_lease_epoch=cmd.get("lease_epoch"),
                    evidence_ref=cmd_rel,
                )
                shutil.move(str(cpath), str(rej_dir / cpath.name))
                outcomes.append({"command_id": cid, "action": action, "accepted": False, "reason": reason})

            # Action x sender_role matrix (README §5.2)
            if action == "handover":
                if srole != "pm" or cmd.get("sender_client") not in cv.PM_CLIENTS or not cmd.get("sender_id") or not cmd.get("lease_id"):
                    _reject("invalid_handover_credentials")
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
                # Cancel any pending unlaunched PM-authorized reserved attempts immediately + emit rejection event (AGY-REV-S5-01)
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
                _save_status_locked(task_dir, st_doc)
                append_event_locked(
                    task_dir, task_id=task_id, event_type="handover_completed", severity="info",
                    summary=f"PM handover to {new_cli} {new_sid} (epoch={new_ep})",
                    request_version=int(st_doc["request_version"]),
                    lease_id=new_lid, lease_epoch=new_ep, evidence_ref=cmd_rel,
                )
                shutil.move(str(cpath), str(proc_dir / cpath.name))
                outcomes.append({"command_id": cid, "action": action, "accepted": True, "lease_epoch": new_ep})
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
                elif srole != "skill_leader":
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
                _save_status_locked(task_dir, st_doc)
                shutil.move(str(cpath), str(proc_dir / cpath.name))
                outcomes.append({"command_id": cid, "action": action, "accepted": True})

            elif action == "submit_plan":
                if not aid:
                    _reject("missing_target_assignment_id")
                    continue
                pfile = task_dir / "assignments" / aid / "task-plan.yml"
                if not pfile.is_file():
                    _reject(f"missing_plan:{pfile}")
                    continue
                pdoc = cv.load_yaml_strict(pfile)
                perrs = cv.validate_task_plan(pdoc)
                if perrs:
                    _reject(f"invalid_task_plan:{';'.join(perrs)}")
                    continue
                st_asg = next((a for a in st_doc.get("assignments", []) if a.get("assignment_id") == aid), None)
                if st_asg is None:
                    _reject(f"unknown_assignment:{aid}")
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
                _save_status_locked(task_dir, st_doc)
                shutil.move(str(cpath), str(proc_dir / cpath.name))
                outcomes.append({"command_id": cid, "action": action, "accepted": True})

            elif action in {"run_step", "approve_rerun"}:
                if st_doc.get("task_status") in {"aborted", "completed"}:
                    _reject(f"task_in_terminal_state:{st_doc.get('task_status')}")
                    continue
                if not aid or not sid:
                    _reject("missing_target_assignment_or_step")
                    continue
                pdoc = cv.load_yaml_strict(task_dir / "assignments" / aid / "task-plan.yml")
                st_asg = next((a for a in st_doc.get("assignments", []) if a.get("assignment_id") == aid), None)
                if st_asg is None:
                    _reject(f"unknown_assignment:{aid}")
                    continue
                new_rid = _allocate_next_run_id(task_dir, st_doc)
                # Monotonic reservation attempt sequence so un-dispatched/cancelled slots are NEVER overwritten (AGY-REV-S5-03)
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

                # If approve_rerun, invalidate current_result_set atomically in the SAME commit (SOL-C01)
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
                _save_status_locked(task_dir, st_doc)
                sync_board_observed_locked(task_dir, st_doc, aid)
                if action == "approve_rerun":
                    append_event_locked(
                        task_dir, task_id=task_id, event_type="rerun_invalidated", severity="info",
                        summary=f"Rerun approved for {aid}:{sid} ({new_rid}); prior result_set_hash invalidated",
                        request_version=int(st_doc["request_version"]), assignment_id=aid, run_id=new_rid,
                        evidence_ref=cmd_rel,
                    )
                shutil.move(str(cpath), str(proc_dir / cpath.name))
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
                g3_ok, g3_msg, g3_doc = _execute_gate3_internal(repo_root, task_root, task_dir, req_doc, st_doc)
                st_doc.setdefault("processed_command_ids", []).append(cid)
                _save_status_locked(task_dir, st_doc)
                append_event_locked(
                    task_dir, task_id=task_id, event_type="gate3_executed",
                    severity="info" if g3_ok else "warn",
                    summary=f"Gate3 executed ({g3_doc['evidence_id']}): overall_status={g3_doc['overall_status']} (not completed yet)",
                    request_version=int(st_doc["request_version"]),
                    evidence_ref=f".agents/.tasks/{task_id}/evidence/gate3-{g3_doc['evidence_id']}.json",
                )
                shutil.move(str(cpath), str(proc_dir / cpath.name))
                outcomes.append({"command_id": cid, "action": action, "accepted": True, "gate3_ok": g3_ok, "evidence_id": g3_doc["evidence_id"]})

            elif action == "request_complete":
                if st_doc.get("task_status") != "running":
                    _reject(f"cannot_complete_from_status:{st_doc.get('task_status')}")
                    continue
                # Verify BEFORE moving file so verify_complete_transition sees cmd_rel at exact path!
                ok_comp, c_reason = cv.verify_complete_transition(
                    task_root, task_id, cmd_rel, ["scope_and_lint"], check_schema
                )
                if not ok_comp:
                    _reject(c_reason)
                    continue
                st_doc["task_status"] = "completed"
                for a in st_doc.get("assignments", []):
                    if a.get("status") != "aborted":
                        a["status"] = "completed"
                st_doc.setdefault("processed_command_ids", []).append(cid)
                _save_status_locked(task_dir, st_doc)
                append_event_locked(
                    task_dir, task_id=task_id, event_type="task_completed", severity="info",
                    summary=f"Task {task_id} completed after all 6 mechanical conditions verified",
                    request_version=int(st_doc["request_version"]),
                    lease_id=st_doc["pm_lease"]["lease_id"], lease_epoch=st_doc["pm_lease"]["lease_epoch"],
                    evidence_ref=cmd_rel,
                )
                shutil.move(str(cpath), str(proc_dir / cpath.name))
                outcomes.append({"command_id": cid, "action": action, "accepted": True, "task_status": "completed"})

            elif action == "pause_task":
                st_doc["task_status"] = "waiting_human"
                st_doc["pause_reason"] = str(cmd.get("pause_reason") or "pm_paused")
                st_doc.setdefault("processed_command_ids", []).append(cid)
                _save_status_locked(task_dir, st_doc)
                append_event_locked(
                    task_dir, task_id=task_id, event_type="task_paused", severity="info",
                    summary=f"Task paused by PM ({cid})", request_version=int(st_doc["request_version"]),
                    evidence_ref=cmd_rel,
                )
                shutil.move(str(cpath), str(proc_dir / cpath.name))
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
                _save_status_locked(task_dir, st_doc)
                shutil.move(str(cpath), str(proc_dir / cpath.name))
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
                _save_status_locked(task_dir, st_doc)
                append_event_locked(
                    task_dir, task_id=task_id, event_type="task_aborted", severity="warn",
                    summary=f"Task aborted by PM ({cid})", request_version=int(st_doc["request_version"]),
                    evidence_ref=cmd_rel,
                )
                shutil.move(str(cpath), str(proc_dir / cpath.name))
                outcomes.append({"command_id": cid, "action": action, "accepted": True})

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
    worker_cmd: Optional[str] = None,
    simulate_crash_after_dispatch_commit: bool = False,
) -> List[Dict[str, Any]]:
    """Verify Point (c) inside .pmo.lock and launch valid reserved runs outside lock."""
    task_root = task_root.resolve()
    repo_root = repo_root.resolve()
    task_dir = task_root / ".agents" / ".tasks" / task_id
    results: List[Dict[str, Any]] = []

    to_launch: List[Tuple[str, str, str, str, int]] = []
    with pmo_lock(task_dir):
        req_doc = cv.load_yaml_strict(task_dir / "task-request.yml")
        st_doc = cv.load_yaml_strict(task_dir / "status.yml")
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

    effective_driver = _resolve_isolation_driver(repo_root, isolation_driver)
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
            worker_cmd=worker_cmd,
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
        dispatch_reserved(task_root, repo_root, task_id, isolation_driver=isolation_driver)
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


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="GCU3 AI Harness PMO CLI")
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
            sp.add_argument("--worker-cmd", default=None)
        elif name == "recover":
            sp.add_argument("--isolation-driver", default="auto")
        elif name == "wait":
            sp.add_argument("--session-id", required=True)
        elif name == "abort-run":
            sp.add_argument("--run-id", required=True)
            sp.add_argument("--reason", default="timeout")

    p_d = sub.add_parser("daemon")
    p_d.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT))
    p_d.add_argument("--poll-interval", type=float, default=2.0)

    args = parser.parse_args(argv)
    if args.cmd == "init":
        p = init_task(
            pathlib.Path(args.task_root), args.task_id,
            lease_id=args.lease_id, holder_client=args.holder_client, holder_session_id=args.holder_session_id,
        )
        print(json.dumps({"ok": True, "status_path": str(p)}))
        return 0
    if args.cmd == "tick":
        inbox_res = process_inbox(pathlib.Path(args.task_root), pathlib.Path(args.repo_root), args.task_id)
        disp_res = dispatch_reserved(pathlib.Path(args.task_root), pathlib.Path(args.repo_root), args.task_id, isolation_driver=args.isolation_driver, worker_cmd=args.worker_cmd)
        print(json.dumps({"ok": True, "inbox": inbox_res, "dispatched": disp_res}, indent=2))
        return 0
    if args.cmd == "recover":
        act = recover_task(pathlib.Path(args.task_root), pathlib.Path(args.repo_root), args.task_id, isolation_driver=args.isolation_driver)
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
        repo_r = pathlib.Path(args.repo_root).resolve()
        tasks_dir = repo_r / ".agents" / ".tasks"
        recovered_on_boot = False
        try:
            while True:
                if tasks_dir.is_dir():
                    for td in sorted(tasks_dir.iterdir()):
                        if td.is_dir() and (td / "status.yml").is_file():
                            eff_iso = _resolve_isolation_driver(repo_r, "auto")
                            if not recovered_on_boot:
                                recover_task(repo_r, repo_r, td.name, isolation_driver=eff_iso)
                            process_inbox(repo_r, repo_r, td.name)
                            dispatch_reserved(repo_r, repo_r, td.name, isolation_driver=eff_iso)
                recovered_on_boot = True
                time.sleep(args.poll_interval)
        except KeyboardInterrupt:
            return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
