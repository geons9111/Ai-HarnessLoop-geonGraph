#!/usr/bin/env python3
"""2.7 board_watch.py — Skill Leader Board Aggregator & 5-Way Anomaly Classifier.

Separates Leader declared_plan from PMO observed_actuals and distinguishes 5 event types
using README.md v4.1 §6.5 Enum values:
1. plan_delayed       - current time exceeds declared planned_end without completion
2. report_missing     - assignment reached verifying/finished state without handoff/report evidence
3. process_exited     - active dispatched run missing live PID & no result.yml
4. no_progress        - 3 consecutive watch windows with zero progress (no new artifacts/logs)
5. unobservable       - active build lacks live process/heartbeat visibility or cannot be inspected
  * IMPORTANT: Long-running builds (e.g. Yocto) with a recent `long_running_build_heartbeat`
    or fresh build log progress file MUST NOT be misclassified as `no_progress` or `unobservable`.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import contract_validator as cv  # noqa: E402
import pmo  # noqa: E402


def _is_pid_alive(pid_file: pathlib.Path) -> Optional[bool]:
    """Return True if .runner.pid process is alive, False if exited, None if unreadable."""
    try:
        raw = pid_file.read_text(encoding="utf-8").strip()
        pid = int(raw)
        if pid <= 0:
            return False
    except Exception:
        return None
    if os.name == "nt":
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                return False
            try:
                code = ctypes.c_ulong()
                ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
                return bool(ok and code.value == STILL_ACTIVE)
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


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts or not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _has_active_build_heartbeat(
    task_root: pathlib.Path,
    obs_item: Dict[str, Any],
    now: datetime,
    heartbeat_ttl_minutes: int = 30,
) -> bool:
    """Return True if long_running_build_heartbeat points to a recent evidence file or recent timestamp."""
    hb = obs_item.get("long_running_build_heartbeat")
    if not hb:
        return False
    if isinstance(hb, dict):
        ts = _parse_iso(hb.get("updated_at") or hb.get("timestamp"))
        if ts and (now - ts).total_seconds() <= heartbeat_ttl_minutes * 60:
            return True
        log_ref = hb.get("log_path") or hb.get("path")
        if log_ref:
            lp = task_root / str(log_ref)
            if lp.is_file():
                mtime = datetime.fromtimestamp(lp.stat().st_mtime, tz=timezone.utc)
                if (now - mtime).total_seconds() <= heartbeat_ttl_minutes * 60:
                    return True
    elif isinstance(hb, str):
        # Could be ISO timestamp OR relative log path
        ts = _parse_iso(hb)
        if ts and (now - ts).total_seconds() <= heartbeat_ttl_minutes * 60:
            return True
        lp = task_root / hb
        if lp.is_file():
            mtime = datetime.fromtimestamp(lp.stat().st_mtime, tz=timezone.utc)
            if (now - mtime).total_seconds() <= heartbeat_ttl_minutes * 60:
                return True
    return False


def watch_task_boards(
    task_root: pathlib.Path,
    task_id: str,
    *,
    now: Optional[datetime] = None,
    observed_procs: Optional[Dict[str, bool]] = None,
    advance_window_if_running: bool = True,
    heartbeat_ttl_minutes: int = 30,
) -> List[Dict[str, Any]]:
    """Scan all Leader boards for task_id and emit classified WatchEventType entries."""
    now = now or datetime.now(timezone.utc)
    task_root = task_root.resolve()
    task_dir = task_root / ".agents" / ".tasks" / task_id
    observed_procs = observed_procs or {}
    emitted: List[Dict[str, Any]] = []

    with pmo.pmo_lock(task_dir):
        st_doc = cv.load_yaml_strict(task_dir / "status.yml")
        req_ver = int(st_doc["request_version"])
        changed_status = False

        for st_asg in st_doc.get("assignments", []):
            aid = st_asg["assignment_id"]
            bpath = task_dir / "assignments" / aid / "board.yml"
            if not bpath.is_file():
                continue
            bdoc = cv.load_yaml_strict(bpath)
            decl_by_step = {
                item["step_id"]: item
                for item in (bdoc.get("declared_plan") or {}).get("items", [])
                if isinstance(item, dict) and item.get("step_id")
            }
            obs_by_step = {
                item["step_id"]: item
                for item in (bdoc.get("observed_actuals") or {}).get("items", [])
                if isinstance(item, dict) and item.get("step_id")
            }

            any_active_progress = False
            saw_unobservable = False

            for sid, d_item in sorted(decl_by_step.items()):
                o_item = obs_by_step.get(sid) or {}
                obs_status = o_item.get("observed_status")
                rid = o_item.get("latest_run_id")

                # Active heartbeat (long Yocto build) counts as observable progress
                has_hb = _has_active_build_heartbeat(task_root, o_item, now, heartbeat_ttl_minutes=heartbeat_ttl_minutes)
                if has_hb:
                    any_active_progress = True

                # 1. plan_delayed
                pend = _parse_iso(d_item.get("planned_end"))
                if pend and now > pend and obs_status not in {"passed"}:
                    ev = pmo.append_event_locked(
                        task_dir, task_id=task_id, event_type="plan_delayed", severity="warn",
                        summary=f"{aid}:{sid} exceeded planned_end ({d_item.get('planned_end')}); observed={obs_status}",
                        request_version=req_ver, assignment_id=aid, run_id=rid,
                        evidence_ref=f".agents/.tasks/{task_id}/assignments/{aid}/board.yml",
                    )
                    emitted.append(ev)

                # 2. report_missing (Leader declared submitted OR step ran, but handoff/result missing)
                if d_item.get("declared_status") == "submitted":
                    if not rid or not (task_dir / "runs" / str(rid) / "handoff.yml").is_file() or not (task_dir / "runs" / str(rid) / "result.yml").is_file():
                        ev = pmo.append_event_locked(
                            task_dir, task_id=task_id, event_type="report_missing", severity="warn",
                            summary=f"{aid}:{sid} declared submitted but handoff/result missing",
                            request_version=req_ver, assignment_id=aid, run_id=rid,
                            evidence_ref=f".agents/.tasks/{task_id}/assignments/{aid}/board.yml",
                        )
                        emitted.append(ev)

                # 3. process_exited / 5. unobservable for running steps
                if obs_status == "running" and rid:
                    res_exists = (task_dir / "runs" / str(rid) / "result.yml").is_file()
                    pid_file = task_dir / "runs" / str(rid) / ".runner.pid"
                    if rid in observed_procs:
                        alive = observed_procs[rid]
                    elif pid_file.is_file():
                        # Inspect real OS process liveness via .runner.pid (AGY-REV-S5-04)
                        pid_alive = _is_pid_alive(pid_file)
                        alive = pid_alive if pid_alive is not None else (True if has_hb else None)
                    else:
                        alive = None  # Cannot inspect!

                    # Count fresh handoff/artifact updates or fresh live run start as active progress
                    if alive is True:
                        run_dir = task_dir / "runs" / str(rid)
                        for f in run_dir.glob("handoff.yml"):
                            mtime = datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc)
                            if (now - mtime).total_seconds() <= heartbeat_ttl_minutes * 60:
                                any_active_progress = True

                    if alive is False and not res_exists:
                        ev = pmo.append_event_locked(
                            task_dir, task_id=task_id, event_type="process_exited", severity="error",
                            summary=f"{aid}:{sid} ({rid}) process exited unexpectedly without result.yml",
                            request_version=req_ver, assignment_id=aid, run_id=rid,
                            evidence_ref=f".agents/.tasks/{task_id}/runs/{rid}/.runner.pid",
                        )
                        emitted.append(ev)
                    elif alive is None and not has_hb:
                        saw_unobservable = True
                        ev = pmo.append_event_locked(
                            task_dir, task_id=task_id, event_type="unobservable", severity="warn",
                            summary=f"{aid}:{sid} ({rid}) has no live PID or build heartbeat (unobservable)",
                            request_version=req_ver, assignment_id=aid, run_id=rid,
                            evidence_ref=f".agents/.tasks/{task_id}/assignments/{aid}/board.yml",
                        )
                        emitted.append(ev)

                if obs_status == "unobservable" and not saw_unobservable and not has_hb:
                    saw_unobservable = True
                    ev = pmo.append_event_locked(
                        task_dir, task_id=task_id, event_type="unobservable", severity="warn",
                        summary=f"{aid}:{sid} ({rid}) status is unobservable",
                        request_version=req_ver, assignment_id=aid, run_id=rid,
                        evidence_ref=f".agents/.tasks/{task_id}/assignments/{aid}/board.yml",
                    )
                    emitted.append(ev)

            # 4. no_progress (3 consecutive watch windows with zero progress & not long-running Yocto build)
            if advance_window_if_running and st_asg.get("status") in {"assigned", "planning", "running"}:
                if any_active_progress:
                    if st_asg.get("no_progress_streak", 0) != 0:
                        st_asg["no_progress_streak"] = 0
                        changed_status = True
                elif not saw_unobservable:
                    st_asg["no_progress_streak"] = int(st_asg.get("no_progress_streak", 0)) + 1
                    changed_status = True
                    if st_asg["no_progress_streak"] >= 3:
                        ev = pmo.append_event_locked(
                            task_dir, task_id=task_id, event_type="no_progress", severity="warn",
                            summary=f"{aid} reached {st_asg['no_progress_streak']} consecutive watch windows with no progress",
                            request_version=req_ver, assignment_id=aid,
                            evidence_ref=f".agents/.tasks/{task_id}/assignments/{aid}/board.yml",
                        )
                        emitted.append(ev)

        if changed_status:
            pmo._save_status_locked(task_dir, st_doc)
    return emitted


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="GCU3 AI Harness Board Watch (2.7)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_s = sub.add_parser("scan")
    p_s.add_argument("--task-root", required=True)
    p_s.add_argument("--task-id", required=True)
    p_a = sub.add_parser("scan-all")
    p_a.add_argument("--repo-root", required=True)

    args = parser.parse_args(argv)
    if args.cmd == "scan":
        evs = watch_task_boards(pathlib.Path(args.task_root), args.task_id)
        print(json.dumps({"ok": True, "events_emitted": len(evs), "events": evs}, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "scan-all":
        rr = pathlib.Path(args.repo_root).resolve()
        tasks_dir = rr / ".agents" / ".tasks"
        total: List[Dict[str, Any]] = []
        if tasks_dir.is_dir():
            for td in sorted(tasks_dir.iterdir()):
                if td.is_dir() and (td / "status.yml").is_file():
                    total.extend(watch_task_boards(rr, td.name))
        print(json.dumps({"ok": True, "events_emitted": len(total)}, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
