#!/usr/bin/env python3
"""Unit and subprocess integration tests for PMO daemon heartbeat and submit --dry-run.

Covers all 8 test cases specified in docs/board-integration-design.md §5.1:
- test_hb_01_daemon_boot_tick_and_sigterm_clean_stop (HRN-REQ-046 / TC-HRN-046-P1)
- test_hb_02_sigint_clean_stop_and_harness_config_dir_env (HRN-REQ-046 / TC-HRN-046-P1)
- test_hb_03_stale_stopped_unobservable_never_trust_lingering_pid (HRN-REQ-046 / TC-HRN-046-N1)
- test_hb_04_once_mode_isolation_and_option_validation (HRN-REQ-046)
- test_hb_05_pending_inbox_and_active_task_metrics (HRN-REQ-046)
- test_sub_01_dry_run_zero_disk_mutation_and_8key_json (HRN-REQ-041 / TC-HRN-041-P1)
- test_sub_02_dry_run_duplicate_conflict_and_validation_errors (HRN-REQ-041 / TC-HRN-041-N2)
- test_sub_03_single_writer_protected_state_rejection (HRN-REQ-041 / TC-HRN-041-N1)
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import pmo  # noqa: E402

HEARTBEAT_10_KEYS = set(pmo.HEARTBEAT_KEYS)
STRUCTURED_8_KEYS = {
    "ok",
    "command_outcome",
    "command_id",
    "published_path",
    "reason",
    "warnings",
    "lease_epoch",
    "dispatched",
}


def _write_yaml(path: pathlib.Path, doc: Dict[str, Any]) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(doc, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
        newline="\n",
    )
    return path


def _make_task_request(task_id: str) -> Dict[str, Any]:
    return {
        "schema_version": "1.0",
        "task_id": task_id,
        "request_version": 1,
        "created_at": "2026-12-07T00:00:00Z",
        "updated_at": "2026-12-07T00:00:00Z",
        "lease_id": "LEASE-20261207T000000Z-pm01",
        "lease_epoch": 1,
        "purpose": "Generic heartbeat and dry-run verification task",
        "target_repo_kind": "harness_submodule",
        "target_git_root": "90_common/devenv-ai-harness",
        "read_scope": ["docs/**"],
        "write_scope": ["docs/**"],
        "acceptance": ["All automated checks pass"],
        "prohibited": ["No out-of-scope edits"],
        "priority": "normal",
        "required_approvals": [],
        "budget": {"max_wall_minutes": 30, "max_runs_total": 8, "max_external_calls": 4},
        "assignments": [
            {
                "assignment_id": "ASG-01",
                "skill_name": "skill-a",
                "objective": "Execute generic verification step",
                "required": True,
                "depends_on": [],
                "write_scope": ["docs/**"],
                "budget": {"max_wall_minutes": 30, "max_runs": 4},
            }
        ],
        "answers": [],
    }


def _make_minimal_status(task_id: str, task_status: str = "running") -> Dict[str, Any]:
    return {
        "schema_version": "1.0",
        "task_id": task_id,
        "request_version": 1,
        "updated_at": "2026-12-07T00:00:00Z",
        "task_status": task_status,
        "pause_reason": None,
        "resume_precondition": None,
        "pm_lease": {
            "lease_id": "LEASE-20261207T000000Z-pm01",
            "lease_epoch": 1,
            "holder_client": "antigravity",
            "holder_session_id": "session-001",
            "issued_at": "2026-12-07T00:00:00Z",
        },
        "pm_cursors": {"session-001": 0},
        "usage": {"wall_minutes_elapsed": 0, "runs_total": 0, "external_calls_used": 0},
        "assignments": [
            {
                "assignment_id": "ASG-01",
                "status": "assigned",
                "plan_version": 1,
                "runs_used": 0,
                "max_runs": 4,
                "active_run_id": None,
                "latest_run_id": None,
                "no_progress_streak": 0,
            }
        ],
        "current_result_set": {
            "request_version": 1,
            "result_set_hash": None,
            "required_runs": [],
        },
        "gate3_latest": None,
        "processed_command_ids": [],
        "reserved_attempts": {},
    }


def _setup_initialized_task(
    task_root: pathlib.Path,
    task_id: str,
    *,
    task_status: str = "running",
    without_lock_or_inbox: bool = False,
) -> pathlib.Path:
    tdir = task_root / ".agents" / ".tasks" / task_id
    _write_yaml(tdir / "task-request.yml", _make_task_request(task_id))
    if without_lock_or_inbox:
        _write_yaml(tdir / "status.yml", _make_minimal_status(task_id, task_status=task_status))
        return tdir
    pmo.init_task(
        task_root,
        task_id,
        lease_id="LEASE-20261207T000000Z-pm01",
        holder_client="antigravity",
        holder_session_id="session-001",
    )
    if task_status != "running":
        st_path = tdir / "status.yml"
        st_doc = yaml.safe_load(st_path.read_text(encoding="utf-8"))
        st_doc["task_status"] = task_status
        _write_yaml(st_path, st_doc)
    return tdir


def _make_pm_command(
    task_id: str,
    command_id: str,
    action: str = "pause_task",
    *,
    lease_id: str = "LEASE-20261207T000000Z-pm01",
    lease_epoch: int = 1,
    sender_id: str = "session-001",
    sender_client: str = "antigravity",
    payload_ref: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    prefix = f".agents/.tasks/{task_id}"
    if payload_ref is None:
        if action == "request_complete":
            payload_ref = f"{prefix}/judgment.yml"
        elif action in {"submit_request", "pause_task", "resume_task", "abort_task"}:
            payload_ref = f"{prefix}/task-request.yml"
    doc: Dict[str, Any] = {
        "schema_version": "1.0",
        "command_id": command_id,
        "task_id": task_id,
        "created_at": "2026-12-07T00:01:00Z",
        "sender_role": "pm",
        "sender_id": sender_id,
        "sender_client": sender_client,
        "lease_id": lease_id,
        "lease_epoch": lease_epoch,
        "action": action,
        "request_version": 1,
        "target_assignment_id": None,
        "target_step_id": None,
        "expected_result_set_hash": None,
        "payload_ref": payload_ref,
    }
    if extra:
        doc.update(extra)
    return doc


def _snapshot_tree(root: pathlib.Path) -> Dict[str, Tuple[str, Optional[bytes], int]]:
    snap: Dict[str, Tuple[str, Optional[bytes], int]] = {}
    for cur, dirs, files in os.walk(root):
        dirs.sort()
        files.sort()
        cur_p = pathlib.Path(cur)
        rel_cur = cur_p.relative_to(root).as_posix()
        st_d = os.lstat(cur_p)
        snap[f"D:{rel_cur}"] = ("dir", None, st_d.st_mtime_ns)
        for fn in files:
            fp = cur_p / fn
            rel_f = fp.relative_to(root).as_posix()
            st_f = os.lstat(fp)
            snap[f"F:{rel_f}"] = ("file", fp.read_bytes(), st_f.st_mtime_ns)
    return snap


def _wait_for_heartbeat(
    hb_dir: pathlib.Path,
    *,
    expected_state: str = "running",
    timeout_sec: float = 8.0,
) -> Dict[str, Any]:
    hb_path = hb_dir / "pmo-heartbeat.json"
    pid_path = hb_dir / "pmo.pid"
    deadline = time.monotonic() + timeout_sec
    last_err: Optional[str] = None
    while time.monotonic() < deadline:
        if hb_path.is_file() and pid_path.is_file():
            try:
                data = json.loads(hb_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("state") == expected_state:
                    return data
            except Exception as exc:
                last_err = str(exc)
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for heartbeat state={expected_state!r} in {hb_dir} (last_err={last_err})")


def _sample_heartbeat_dict(
    *,
    state: str = "running",
    tick_interval_sec: float = 30.0,
    started_at_utc: str = "2026-12-07T00:00:00Z",
    last_tick_utc: str = "2026-12-07T00:05:00Z",
    pid: Optional[int] = None,
) -> Dict[str, Any]:
    return {
        "schema_version": "1.0",
        "pid": os.getpid() if pid is None else pid,
        "host": "test-host",
        "adapter": "default",
        "state": state,
        "started_at_utc": started_at_utc,
        "last_tick_utc": last_tick_utc,
        "tick_interval_sec": tick_interval_sec,
        "pending_inbox_count": 0,
        "active_task_ids": [],
    }


class TestPmoHeartbeatAndDryRun(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = pathlib.Path(self._td.name)

    def _run_pmo_cli(
        self,
        args: List[str],
        *,
        env: Optional[Dict[str, str]] = None,
    ) -> subprocess.CompletedProcess:
        cmd = [sys.executable, str(SCRIPTS_DIR / "pmo.py")] + args
        return subprocess.run(cmd, capture_output=True, text=True, check=False, env=env)

    # ------------------------------------------------------------------
    # 1. HRN-REQ-046 (TC-HRN-046-P1): daemon boot, tick, SIGTERM stop
    # ------------------------------------------------------------------
    def test_hb_01_daemon_boot_tick_and_sigterm_clean_stop(self) -> None:
        task_root = self.tmp / "ws_hb01"
        hb_dir = self.tmp / "hb_01"
        task_root.mkdir(parents=True)

        env = os.environ.copy()
        env.pop("HARNESS_CONFIG_DIR", None)
        proc = subprocess.Popen(
            [
                sys.executable,
                str(SCRIPTS_DIR / "pmo.py"),
                "daemon",
                "--repo-root",
                str(REPO_ROOT),
                "--task-root",
                str(task_root),
                "--heartbeat-dir",
                str(hb_dir),
                "--poll-interval",
                "0.2",
                "--isolation-driver",
                "mock-strict",
                "--worker-cmd",
                "true",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            running_hb = _wait_for_heartbeat(hb_dir, expected_state="running")
            self.assertEqual(set(running_hb.keys()), HEARTBEAT_10_KEYS)
            self.assertEqual(running_hb["schema_version"], "1.0")
            self.assertEqual(running_hb["pid"], proc.pid)
            self.assertTrue(isinstance(running_hb["host"], str) and running_hb["host"].strip())
            self.assertEqual(running_hb["adapter"], "default")
            self.assertEqual(running_hb["state"], "running")
            self.assertEqual(running_hb["tick_interval_sec"], 0.2)
            self.assertEqual(running_hb["pending_inbox_count"], 0)
            self.assertEqual(running_hb["active_task_ids"], [])
            self.assertEqual((hb_dir / "pmo.pid").read_text(encoding="utf-8"), f"{proc.pid}\n")

            ev_running = pmo.evaluate_pmo_heartbeat(hb_dir)
            self.assertEqual(ev_running["liveness"], "running")
            self.assertTrue(ev_running["pid_file_present"])
            self.assertIsNone(ev_running["reason"])

            proc.send_signal(signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=10.0)
            self.assertEqual(proc.returncode, 0, msg=f"stdout={stdout}\nstderr={stderr}")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)

        self.assertFalse((hb_dir / "pmo.pid").exists(), "pmo.pid must be removed on clean SIGTERM stop")
        stopped_hb = json.loads((hb_dir / "pmo-heartbeat.json").read_text(encoding="utf-8"))
        self.assertEqual(set(stopped_hb.keys()), HEARTBEAT_10_KEYS)
        self.assertEqual(stopped_hb["state"], "stopped")
        self.assertEqual(stopped_hb["started_at_utc"], running_hb["started_at_utc"])
        self.assertEqual(stopped_hb["pid"], proc.pid)
        self.assertEqual([p.name for p in hb_dir.glob("*.tmp.*")], [])

        ev_stopped = pmo.evaluate_pmo_heartbeat(hb_dir)
        self.assertEqual(ev_stopped["liveness"], "stopped")
        self.assertFalse(ev_stopped["pid_file_present"])

    # ------------------------------------------------------------------
    # 2. HRN-REQ-046 (TC-HRN-046-P1): SIGINT stop + HARNESS_CONFIG_DIR
    # ------------------------------------------------------------------
    def test_hb_02_sigint_clean_stop_and_harness_config_dir_env(self) -> None:
        task_root = self.tmp / "ws_hb02"
        hb_env_dir = self.tmp / "hb_env_02"
        task_root.mkdir(parents=True)

        env = os.environ.copy()
        env["HARNESS_CONFIG_DIR"] = str(hb_env_dir)
        proc = subprocess.Popen(
            [
                sys.executable,
                str(SCRIPTS_DIR / "pmo.py"),
                "daemon",
                "--repo-root",
                str(REPO_ROOT),
                "--task-root",
                str(task_root),
                "--poll-interval",
                "0.2",
                "--isolation-driver",
                "mock-strict",
                "--worker-cmd",
                "true",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            running_hb = _wait_for_heartbeat(hb_env_dir, expected_state="running")
            self.assertEqual(running_hb["pid"], proc.pid)
            self.assertEqual((hb_env_dir / "pmo.pid").read_text(encoding="utf-8"), f"{proc.pid}\n")

            proc.send_signal(signal.SIGINT)
            stdout, stderr = proc.communicate(timeout=10.0)
            self.assertEqual(proc.returncode, 0, msg=f"stdout={stdout}\nstderr={stderr}")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)

        self.assertFalse((hb_env_dir / "pmo.pid").exists(), "pmo.pid must be removed on clean SIGINT stop")
        stopped_hb = json.loads((hb_env_dir / "pmo-heartbeat.json").read_text(encoding="utf-8"))
        self.assertEqual(stopped_hb["state"], "stopped")
        self.assertEqual(stopped_hb["started_at_utc"], running_hb["started_at_utc"])
        self.assertEqual(pmo.evaluate_pmo_heartbeat(hb_env_dir)["liveness"], "stopped")

        # Verify own-PID guard: _remove_own_pid_file must NOT remove another PID's file
        other_pid_path = hb_env_dir / "pmo.pid"
        other_pid_path.write_text(f"{os.getpid() + 99999}\n", encoding="utf-8", newline="\n")
        pmo._remove_own_pid_file(hb_env_dir)
        self.assertTrue(other_pid_path.is_file(), "pmo.pid belonging to another PID must not be unlinked")

    # ------------------------------------------------------------------
    # 3. HRN-REQ-046 (TC-HRN-046-N1): stale / stopped / unobservable
    # ------------------------------------------------------------------
    def test_hb_03_stale_stopped_unobservable_never_trust_lingering_pid(self) -> None:
        # Missing directory -> unobservable
        missing_dir = self.tmp / "does_not_exist"
        ev_missing = pmo.evaluate_pmo_heartbeat(missing_dir)
        self.assertEqual(ev_missing["liveness"], "unobservable")
        self.assertFalse(ev_missing["pid_file_present"])

        hb_dir = self.tmp / "hb_03"
        hb_dir.mkdir(parents=True)
        # Always keep a live PID in pmo.pid to prove pmo.pid NEVER overrides heartbeat liveness
        (hb_dir / "pmo.pid").write_text(f"{os.getpid()}\n", encoding="utf-8", newline="\n")

        # Missing heartbeat JSON with live pmo.pid -> unobservable
        ev_no_json = pmo.evaluate_pmo_heartbeat(hb_dir)
        self.assertEqual(ev_no_json["liveness"], "unobservable")
        self.assertTrue(ev_no_json["pid_file_present"])

        base_dt = datetime(2026, 12, 7, 0, 5, 0, tzinfo=timezone.utc)

        # Running within threshold (tick=30 -> threshold 90s)
        hb_30 = _sample_heartbeat_dict(state="running", tick_interval_sec=30.0, last_tick_utc="2026-12-07T00:05:00Z")
        (hb_dir / "pmo-heartbeat.json").write_text(json.dumps(hb_30), encoding="utf-8")
        ev_at_bound = pmo.evaluate_pmo_heartbeat(hb_dir, now_utc=base_dt + timedelta(seconds=90.0))
        self.assertEqual(ev_at_bound["liveness"], "running")
        self.assertTrue(ev_at_bound["pid_file_present"])

        # Stale past max(3*30, 60) = 90s even though live PID exists in pmo.pid
        ev_stale_30 = pmo.evaluate_pmo_heartbeat(hb_dir, now_utc=base_dt + timedelta(seconds=90.1))
        self.assertEqual(ev_stale_30["liveness"], "stale")
        self.assertTrue(ev_stale_30["pid_file_present"])

        # Floor threshold check: tick=2 -> max(6, 60) = 60s
        hb_2 = _sample_heartbeat_dict(state="running", tick_interval_sec=2.0, last_tick_utc="2026-12-07T00:05:00Z")
        (hb_dir / "pmo-heartbeat.json").write_text(json.dumps(hb_2), encoding="utf-8")
        self.assertEqual(pmo.evaluate_pmo_heartbeat(hb_dir, now_utc=base_dt + timedelta(seconds=60.0))["liveness"], "running")
        ev_stale_2 = pmo.evaluate_pmo_heartbeat(hb_dir, now_utc=base_dt + timedelta(seconds=60.1))
        self.assertEqual(ev_stale_2["liveness"], "stale")
        self.assertTrue(ev_stale_2["pid_file_present"])

        # Stopped with lingering live pmo.pid -> still stopped
        hb_stopped = _sample_heartbeat_dict(state="stopped", tick_interval_sec=10.0, last_tick_utc="2026-12-07T00:05:00Z")
        (hb_dir / "pmo-heartbeat.json").write_text(json.dumps(hb_stopped), encoding="utf-8")
        ev_stopped = pmo.evaluate_pmo_heartbeat(hb_dir, now_utc=base_dt)
        self.assertEqual(ev_stopped["liveness"], "stopped")
        self.assertTrue(ev_stopped["pid_file_present"])

        # Malformed / schema-violating JSON payloads -> all unobservable (never running)
        bad_payloads: List[str] = [
            "{not valid json",
            '{"schema_version":"1.0","schema_version":"1.0","pid":1,"host":"h","adapter":"a","state":"running","started_at_utc":"2026-12-07T00:00:00Z","last_tick_utc":"2026-12-07T00:05:00Z","tick_interval_sec":5.0,"pending_inbox_count":0,"active_task_ids":[]}',
            json.dumps({**_sample_heartbeat_dict(), "extra_key": 1}),
            json.dumps({k: v for k, v in _sample_heartbeat_dict().items() if k != "adapter"}),
            json.dumps({**_sample_heartbeat_dict(), "schema_version": "2.0"}),
            json.dumps({**_sample_heartbeat_dict(), "state": "crashed"}),
            json.dumps({**_sample_heartbeat_dict(), "pid": True}),
            json.dumps({**_sample_heartbeat_dict(), "tick_interval_sec": True}),
            json.dumps({**_sample_heartbeat_dict(), "tick_interval_sec": 0}),
            json.dumps({**_sample_heartbeat_dict(), "tick_interval_sec": -5.0}),
            json.dumps({**_sample_heartbeat_dict(), "pending_inbox_count": False}),
            json.dumps({**_sample_heartbeat_dict(), "last_tick_utc": "2026-12-07 00:05:00"}),
        ]
        for idx, raw_text in enumerate(bad_payloads):
            (hb_dir / "pmo-heartbeat.json").write_text(raw_text, encoding="utf-8")
            ev = pmo.evaluate_pmo_heartbeat(hb_dir, now_utc=base_dt)
            self.assertEqual(ev["liveness"], "unobservable", msg=f"bad payload #{idx} must be unobservable: {ev}")
            self.assertTrue(ev["pid_file_present"])

        # Symlinked pmo-heartbeat.json -> unobservable
        if hasattr(os, "symlink"):
            real_target = self.tmp / "real_hb.json"
            real_target.write_text(json.dumps(_sample_heartbeat_dict()), encoding="utf-8")
            (hb_dir / "pmo-heartbeat.json").unlink()
            os.symlink(real_target, hb_dir / "pmo-heartbeat.json")
            ev_sym_file = pmo.evaluate_pmo_heartbeat(hb_dir, now_utc=base_dt)
            self.assertEqual(ev_sym_file["liveness"], "unobservable")
            self.assertTrue(ev_sym_file["pid_file_present"])

            # Symlinked heartbeat_dir -> unobservable (and must not traverse symlink for pid_file_present)
            real_dir = self.tmp / "real_hb_dir"
            real_dir.mkdir()
            (real_dir / "pmo.pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
            (real_dir / "pmo-heartbeat.json").write_text(json.dumps(_sample_heartbeat_dict()), encoding="utf-8")
            sym_dir = self.tmp / "sym_hb_dir"
            os.symlink(real_dir, sym_dir)
            ev_sym_dir = pmo.evaluate_pmo_heartbeat(sym_dir, now_utc=base_dt)
            self.assertEqual(ev_sym_dir["liveness"], "unobservable")
            self.assertFalse(ev_sym_dir["pid_file_present"])

    # ------------------------------------------------------------------
    # 4. HRN-REQ-046: --once isolation, option validation, symlink guard
    # ------------------------------------------------------------------
    def test_hb_04_once_mode_isolation_and_option_validation(self) -> None:
        task_root = self.tmp / "ws_hb04"
        task_root.mkdir(parents=True)

        # Conflicting options
        with self.assertRaisesRegex(ValueError, "conflicting_heartbeat_options"):
            pmo._run_daemon_loop(
                repo_root=REPO_ROOT,
                task_root=task_root,
                adapter_id=None,
                isolation_driver="mock-strict",
                worker_cmd="true",
                once=True,
                poll_interval=1.0,
                heartbeat_dir=str(self.tmp / "hb_conflict"),
                no_heartbeat=True,
            )

        # Empty / whitespace heartbeat_dir
        for bad_dir in ("", "   "):
            with self.assertRaisesRegex(ValueError, "empty_heartbeat_dir"):
                pmo._run_daemon_loop(
                    repo_root=REPO_ROOT,
                    task_root=task_root,
                    adapter_id=None,
                    isolation_driver="mock-strict",
                    worker_cmd="true",
                    once=True,
                    poll_interval=1.0,
                    heartbeat_dir=bad_dir,
                    no_heartbeat=False,
                )

        # Invalid poll_interval (<=0, NaN, Inf)
        for bad_poll in (0.0, -1.0, float("nan"), float("inf"), float("-inf")):
            with self.assertRaisesRegex(ValueError, "invalid_poll_interval"):
                pmo._run_daemon_loop(
                    repo_root=REPO_ROOT,
                    task_root=task_root,
                    adapter_id=None,
                    isolation_driver="mock-strict",
                    worker_cmd="true",
                    once=True,
                    poll_interval=bad_poll,
                    heartbeat_dir=str(self.tmp / "hb_bad_poll"),
                    no_heartbeat=False,
                )

        # Missing worker_cmd must fail BEFORE creating heartbeat files
        hb_missing_worker = self.tmp / "hb_no_worker"
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HARNESS_WORKER_CMD", None)
            with self.assertRaisesRegex(ValueError, "missing_worker_command_for_daemon"):
                pmo._run_daemon_loop(
                    repo_root=REPO_ROOT,
                    task_root=task_root,
                    adapter_id=None,
                    isolation_driver="mock-strict",
                    worker_cmd=None,
                    once=True,
                    poll_interval=1.0,
                    heartbeat_dir=str(hb_missing_worker),
                    no_heartbeat=False,
                )
        self.assertFalse(hb_missing_worker.exists(), "Pre-launch validation failure must not create heartbeat_dir")

        # --once without explicit dir or HARNESS_CONFIG_DIR must NOT touch ~/.config/ai-harness
        fake_home = self.tmp / "fake_home"
        fake_home.mkdir()
        with mock.patch.object(pathlib.Path, "home", return_value=fake_home), mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HARNESS_CONFIG_DIR", None)
            rc_iso = pmo._run_daemon_loop(
                repo_root=REPO_ROOT,
                task_root=task_root,
                adapter_id=None,
                isolation_driver="mock-strict",
                worker_cmd="true",
                once=True,
                poll_interval=1.0,
                heartbeat_dir=None,
                no_heartbeat=False,
            )
            self.assertEqual(rc_iso, 0)
        self.assertFalse((fake_home / ".config").exists(), "--once must not write to default home config dir")

        # --once with explicit --heartbeat-dir completes with state=="stopped" and removes pmo.pid
        hb_once = self.tmp / "hb_once_ok"
        rc_once = pmo._run_daemon_loop(
            repo_root=REPO_ROOT,
            task_root=task_root,
            adapter_id=None,
            isolation_driver="mock-strict",
            worker_cmd="true",
            once=True,
            poll_interval=1.0,
            heartbeat_dir=str(hb_once),
            no_heartbeat=False,
        )
        self.assertEqual(rc_once, 0)
        self.assertFalse((hb_once / "pmo.pid").exists())
        ev_once = pmo.evaluate_pmo_heartbeat(hb_once)
        self.assertEqual(ev_once["liveness"], "stopped")
        self.assertEqual(ev_once["heartbeat"]["state"], "stopped")

        # Non-main-thread invocation must NOT raise ValueError from signal.signal
        hb_thread = self.tmp / "hb_thread"
        thread_result: Dict[str, Any] = {}

        def _worker() -> None:
            try:
                thread_result["rc"] = pmo._run_daemon_loop(
                    repo_root=REPO_ROOT,
                    task_root=task_root,
                    adapter_id=None,
                    isolation_driver="mock-strict",
                    worker_cmd="true",
                    once=True,
                    poll_interval=1.0,
                    heartbeat_dir=str(hb_thread),
                    no_heartbeat=False,
                )
            except Exception as exc:
                thread_result["exc"] = exc

        th = threading.Thread(target=_worker)
        th.start()
        th.join(timeout=10.0)
        self.assertNotIn("exc", thread_result, msg=f"Thread failed: {thread_result.get('exc')}")
        self.assertEqual(thread_result.get("rc"), 0)

        # Symlink defenses (symlinked dir, symlinked pid, symlinked heartbeat json)
        if hasattr(os, "symlink"):
            target_dir = self.tmp / "sym_target_dir"
            target_dir.mkdir()
            sym_hb_dir = self.tmp / "sym_hb_link"
            os.symlink(target_dir, sym_hb_dir)
            with self.assertRaisesRegex(pmo.PmoSymlinkError, "symlinked_heartbeat_path_forbidden"):
                pmo._run_daemon_loop(
                    repo_root=REPO_ROOT,
                    task_root=task_root,
                    adapter_id=None,
                    isolation_driver="mock-strict",
                    worker_cmd="true",
                    once=True,
                    poll_interval=1.0,
                    heartbeat_dir=str(sym_hb_dir),
                    no_heartbeat=False,
                )
            self.assertEqual(list(target_dir.iterdir()), [])

            hb_sym_file_dir = self.tmp / "hb_sym_files"
            hb_sym_file_dir.mkdir()
            decoy = self.tmp / "decoy.txt"
            decoy.write_text("KEEP", encoding="utf-8")
            os.symlink(decoy, hb_sym_file_dir / "pmo-heartbeat.json")
            with self.assertRaisesRegex(pmo.PmoSymlinkError, "symlinked_heartbeat_path_forbidden"):
                pmo._run_daemon_loop(
                    repo_root=REPO_ROOT,
                    task_root=task_root,
                    adapter_id=None,
                    isolation_driver="mock-strict",
                    worker_cmd="true",
                    once=True,
                    poll_interval=1.0,
                    heartbeat_dir=str(hb_sym_file_dir),
                    no_heartbeat=False,
                )
            self.assertEqual(decoy.read_text(encoding="utf-8"), "KEEP")

        # Atomic write failure must clean up orphan temp files
        hb_enospc = self.tmp / "hb_enospc"
        hb_enospc.mkdir()
        with mock.patch("os.replace", side_effect=OSError("simulated ENOSPC")):
            with self.assertRaises(OSError):
                pmo._atomic_write_text_strict(hb_enospc / "pmo-heartbeat.json", "{}\n")
        self.assertEqual(list(hb_enospc.iterdir()), [], "No orphan temp file may remain after atomic write failure")

    # ------------------------------------------------------------------
    # 5. HRN-REQ-046: pending_inbox_count & active_task_ids aggregation
    # ------------------------------------------------------------------
    def test_hb_05_pending_inbox_and_active_task_metrics(self) -> None:
        task_root = self.tmp / "ws_hb05"
        t_run = _setup_initialized_task(task_root, "HRN-20261207-501", task_status="running")
        t_wait = _setup_initialized_task(task_root, "HRN-20261207-502", task_status="waiting_human")
        t_comp = _setup_initialized_task(task_root, "HRN-20261207-503", task_status="completed")
        t_abrt = _setup_initialized_task(task_root, "HRN-20261207-504", task_status="aborted")

        # Corrupt task status.yml must be skipped without crashing metrics
        t_corrupt = task_root / ".agents" / ".tasks" / "HRN-20261207-505"
        (t_corrupt / "inbox").mkdir(parents=True)
        (t_corrupt / "status.yml").write_text(":::corrupt_yaml[\n", encoding="utf-8")
        (t_corrupt / "inbox" / "ignored_corrupt.yml").write_text("x: 1\n", encoding="utf-8")

        # Place valid command in t_run/inbox/, plus processed/, rejected/, non-yml, and symlink
        cmd_pause = _make_pm_command("HRN-20261207-501", "CMD-20261207T000501Z-001", action="pause_task")
        _write_yaml(t_run / "inbox" / "001_pause.yml", cmd_pause)
        (t_run / "inbox" / "processed").mkdir(exist_ok=True)
        (t_run / "inbox" / "rejected").mkdir(exist_ok=True)
        (t_run / "inbox" / "processed" / "old.yml").write_text("a: 1\n", encoding="utf-8")
        (t_run / "inbox" / "rejected" / "bad.yml").write_text("b: 1\n", encoding="utf-8")
        (t_run / "inbox" / "README.txt").write_text("note\n", encoding="utf-8")
        sym_inbox = t_run / "inbox" / "sym.yml"
        if hasattr(os, "symlink"):
            ext_yml = self.tmp / "ext_cmd.yml"
            ext_yml.write_text("c: 1\n", encoding="utf-8")
            os.symlink(ext_yml, sym_inbox)

        # Place 1 unconsumed yml in waiting_human task inbox
        cmd_wait = _make_pm_command("HRN-20261207-502", "CMD-20261207T000502Z-001", action="resume_task")
        _write_yaml(t_wait / "inbox" / "001_resume.yml", cmd_wait)

        # Ensure completed & aborted tasks have empty inboxes
        self.assertTrue((t_comp / "inbox").is_dir())
        self.assertTrue((t_abrt / "inbox").is_dir())

        pending_before, active_before = pmo._collect_daemon_heartbeat_metrics(task_root)
        self.assertEqual(pending_before, 2)
        self.assertEqual(active_before, ["HRN-20261207-501", "HRN-20261207-502"])

        # Remove synthetic corrupt/symlink fixtures so daemon tick consumes valid inbox items
        shutil.rmtree(t_corrupt)
        if sym_inbox.is_symlink():
            sym_inbox.unlink()

        # Run daemon --once: inbox commands are consumed and heartbeat reflects updated metrics
        hb_dir = self.tmp / "hb_05"
        rc = pmo._run_daemon_loop(
            repo_root=REPO_ROOT,
            task_root=task_root,
            adapter_id=None,
            isolation_driver="mock-strict",
            worker_cmd="true",
            once=True,
            poll_interval=1.0,
            heartbeat_dir=str(hb_dir),
            no_heartbeat=False,
        )
        self.assertEqual(rc, 0)
        hb_doc = json.loads((hb_dir / "pmo-heartbeat.json").read_text(encoding="utf-8"))
        self.assertEqual(hb_doc["state"], "stopped")
        self.assertEqual(hb_doc["pending_inbox_count"], 0)
        self.assertEqual(hb_doc["active_task_ids"], ["HRN-20261207-501", "HRN-20261207-502"])

    # ------------------------------------------------------------------
    # 6. HRN-REQ-041 (TC-HRN-041-P1): --dry-run zero disk mutation
    # ------------------------------------------------------------------
    def test_sub_01_dry_run_zero_disk_mutation_and_8key_json(self) -> None:
        task_root = self.tmp / "ws_sub01"
        task_id = "HRN-20261207-601"
        tdir = _setup_initialized_task(task_root, task_id, task_status="running", without_lock_or_inbox=True)

        self.assertFalse((tdir / ".pmo.lock").exists())
        self.assertFalse((tdir / "inbox").exists())
        before_snap = _snapshot_tree(tdir)

        cmd_ok = _write_yaml(
            self.tmp / "cmd_valid_pause.yml",
            _make_pm_command(task_id, "CMD-20261207T000601Z-001", action="pause_task"),
        )
        cmd_stale = _write_yaml(
            self.tmp / "cmd_stale_lease.yml",
            _make_pm_command(task_id, "CMD-20261207T000601Z-002", action="pause_task", lease_epoch=99),
        )
        cmd_complete_missing_artifacts = _write_yaml(
            self.tmp / "cmd_complete_missing.yml",
            _make_pm_command(
                task_id,
                "CMD-20261207T000601Z-003",
                action="request_complete",
                extra={"expected_result_set_hash": "sha256:" + "0" * 64},
            ),
        )

        # Valid --dry-run (no --worker-cmd needed)
        p_ok = self._run_pmo_cli([
            "submit",
            "--repo-root", str(REPO_ROOT),
            "--task-root", str(task_root),
            "--task-id", task_id,
            "--command-file", str(cmd_ok),
            "--isolation-driver", "mock-strict",
            "--dry-run",
        ])
        self.assertEqual(p_ok.returncode, 0, msg=p_ok.stdout + p_ok.stderr)
        out_ok = json.loads(p_ok.stdout)
        self.assertEqual(set(out_ok.keys()), STRUCTURED_8_KEYS)
        self.assertTrue(out_ok["ok"])
        self.assertEqual(out_ok["command_outcome"], "dry_run_ok")
        self.assertEqual(out_ok["command_id"], "CMD-20261207T000601Z-001")
        self.assertIsNone(out_ok["published_path"])
        self.assertIsNone(out_ok["reason"])
        self.assertEqual(out_ok["lease_epoch"], 1)
        self.assertEqual(out_ok["dispatched"], [])

        # --dry-run + --no-tick combined -> dry_run takes precedence (zero disk mutation)
        p_both = self._run_pmo_cli([
            "submit",
            "--repo-root", str(REPO_ROOT),
            "--task-root", str(task_root),
            "--task-id", task_id,
            "--command-file", str(cmd_ok),
            "--isolation-driver", "mock-strict",
            "--no-tick",
            "--dry-run",
        ])
        self.assertEqual(p_both.returncode, 0, msg=p_both.stdout + p_both.stderr)
        self.assertEqual(json.loads(p_both.stdout)["command_outcome"], "dry_run_ok")

        # Stale lease --dry-run -> rc=1, rejected
        p_stale = self._run_pmo_cli([
            "submit",
            "--repo-root", str(REPO_ROOT),
            "--task-root", str(task_root),
            "--task-id", task_id,
            "--command-file", str(cmd_stale),
            "--isolation-driver", "mock-strict",
            "--dry-run",
        ])
        self.assertEqual(p_stale.returncode, 1, msg=p_stale.stdout + p_stale.stderr)
        out_stale = json.loads(p_stale.stdout)
        self.assertEqual(set(out_stale.keys()), STRUCTURED_8_KEYS)
        self.assertFalse(out_stale["ok"])
        self.assertEqual(out_stale["command_outcome"], "rejected")
        self.assertIsNone(out_stale["published_path"])
        self.assertIn("stale_or_invalid_pm_lease", str(out_stale["reason"]))

        # request_complete with missing judgment/report -> normalized rc=1 rejected (NOT runtime_error)
        p_comp = self._run_pmo_cli([
            "submit",
            "--repo-root", str(REPO_ROOT),
            "--task-root", str(task_root),
            "--task-id", task_id,
            "--command-file", str(cmd_complete_missing_artifacts),
            "--isolation-driver", "mock-strict",
            "--dry-run",
        ])
        self.assertEqual(p_comp.returncode, 1, msg=p_comp.stdout + p_comp.stderr)
        out_comp = json.loads(p_comp.stdout)
        self.assertEqual(set(out_comp.keys()), STRUCTURED_8_KEYS)
        self.assertEqual(out_comp["command_outcome"], "rejected")
        self.assertIsNone(out_comp["published_path"])

        # Verify ZERO disk mutation across the entire task tree
        self.assertFalse((tdir / ".pmo.lock").exists())
        self.assertFalse((tdir / "inbox").exists())
        self.assertEqual(_snapshot_tree(tdir), before_snap)

    # ------------------------------------------------------------------
    # 7. HRN-REQ-041 (TC-HRN-041-N2): duplicate conflicts & validation
    # ------------------------------------------------------------------
    def test_sub_02_dry_run_duplicate_conflict_and_validation_errors(self) -> None:
        task_root = self.tmp / "ws_sub02"
        task_id = "HRN-20261207-701"
        tdir = _setup_initialized_task(task_root, task_id, task_status="running")

        # Seed existing command in inbox/ and processed_command_ids
        existing_cmd = _make_pm_command(task_id, "CMD-20261207T000701Z-dup", action="pause_task")
        _write_yaml(tdir / "inbox" / "dup_name.yml", existing_cmd)
        st_path = tdir / "status.yml"
        st_doc = yaml.safe_load(st_path.read_text(encoding="utf-8"))
        st_doc["processed_command_ids"] = ["CMD-20261207T000701Z-done"]
        _write_yaml(st_path, st_doc)
        before_snap = _snapshot_tree(tdir)

        # Duplicate command_id in inbox -> rc=3
        cmd_dup_id = _write_yaml(
            self.tmp / "other_name.yml",
            _make_pm_command(task_id, "CMD-20261207T000701Z-dup", action="pause_task"),
        )
        p_dup1 = self._run_pmo_cli([
            "submit", "--repo-root", str(REPO_ROOT), "--task-root", str(task_root),
            "--task-id", task_id, "--command-file", str(cmd_dup_id),
            "--isolation-driver", "mock-strict", "--dry-run",
        ])
        self.assertEqual(p_dup1.returncode, 3, msg=p_dup1.stdout + p_dup1.stderr)
        self.assertEqual(json.loads(p_dup1.stdout)["command_outcome"], "conflict_refused")

        # Duplicate command_id in processed_command_ids -> rc=3
        cmd_dup_done = _write_yaml(
            self.tmp / "another_name.yml",
            _make_pm_command(task_id, "CMD-20261207T000701Z-done", action="pause_task"),
        )
        p_dup2 = self._run_pmo_cli([
            "submit", "--repo-root", str(REPO_ROOT), "--task-root", str(task_root),
            "--task-id", task_id, "--command-file", str(cmd_dup_done),
            "--isolation-driver", "mock-strict", "--dry-run",
        ])
        self.assertEqual(p_dup2.returncode, 3, msg=p_dup2.stdout + p_dup2.stderr)
        self.assertEqual(json.loads(p_dup2.stdout)["command_outcome"], "conflict_refused")

        # Same filename collision in inbox/ -> rc=3
        cmd_dup_file = _write_yaml(
            self.tmp / "dup_name.yml",
            _make_pm_command(task_id, "CMD-20261207T000701Z-new", action="pause_task"),
        )
        p_dup3 = self._run_pmo_cli([
            "submit", "--repo-root", str(REPO_ROOT), "--task-root", str(task_root),
            "--task-id", task_id, "--command-file", str(cmd_dup_file),
            "--isolation-driver", "mock-strict", "--dry-run",
        ])
        self.assertEqual(p_dup3.returncode, 3, msg=p_dup3.stdout + p_dup3.stderr)
        self.assertEqual(json.loads(p_dup3.stdout)["command_outcome"], "conflict_refused")

        # Invalid YAML -> rc=2
        bad_yaml = self.tmp / "bad.yml"
        bad_yaml.write_text(":::invalid[\n", encoding="utf-8")
        p_bad = self._run_pmo_cli([
            "submit", "--repo-root", str(REPO_ROOT), "--task-root", str(task_root),
            "--task-id", task_id, "--command-file", str(bad_yaml),
            "--isolation-driver", "mock-strict", "--dry-run",
        ])
        self.assertEqual(p_bad.returncode, 2, msg=p_bad.stdout + p_bad.stderr)
        self.assertEqual(json.loads(p_bad.stdout)["command_outcome"], "validation_error")

        # Uninitialized task -> rc=2
        cmd_uninit = _write_yaml(
            self.tmp / "uninit_cmd.yml",
            _make_pm_command("HRN-20261207-799", "CMD-20261207T000799Z-001", action="pause_task"),
        )
        p_uninit = self._run_pmo_cli([
            "submit", "--repo-root", str(REPO_ROOT), "--task-root", str(task_root),
            "--task-id", "HRN-20261207-799", "--command-file", str(cmd_uninit),
            "--isolation-driver", "mock-strict", "--dry-run",
        ])
        self.assertEqual(p_uninit.returncode, 2, msg=p_uninit.stdout + p_uninit.stderr)
        self.assertEqual(json.loads(p_uninit.stdout)["command_outcome"], "validation_error")

        # handover action passed to submit --dry-run -> rc=2
        cmd_ho = _write_yaml(
            self.tmp / "ho_cmd.yml",
            _make_pm_command(task_id, "CMD-20261207T000701Z-ho", action="handover"),
        )
        p_ho = self._run_pmo_cli([
            "submit", "--repo-root", str(REPO_ROOT), "--task-root", str(task_root),
            "--task-id", task_id, "--command-file", str(cmd_ho),
            "--isolation-driver", "mock-strict", "--dry-run",
        ])
        self.assertEqual(p_ho.returncode, 2, msg=p_ho.stdout + p_ho.stderr)
        self.assertEqual(json.loads(p_ho.stdout)["command_outcome"], "validation_error")

        # Zero disk mutation for all rejected dry-runs
        self.assertEqual(_snapshot_tree(tdir), before_snap)

    # ------------------------------------------------------------------
    # 8. HRN-REQ-041 (TC-HRN-041-N1): single-writer protected state
    # ------------------------------------------------------------------
    def test_sub_03_single_writer_protected_state_rejection(self) -> None:
        task_root = self.tmp / "ws_sub03"
        task_id = "HRN-20261207-801"
        tdir = _setup_initialized_task(task_root, task_id, task_status="running")
        status_file = tdir / "status.yml"
        board_file = tdir / "assignments" / "ASG-01" / "board.yml"
        self.assertTrue(status_file.is_file())
        self.assertTrue(board_file.is_file())

        status_bytes_before = status_file.read_bytes()
        board_bytes_before = board_file.read_bytes()
        before_snap = _snapshot_tree(tdir)

        for protected_path in (status_file, board_file):
            for extra_flags in (["--dry-run"], ["--no-tick"], []):
                proc = self._run_pmo_cli([
                    "submit",
                    "--repo-root", str(REPO_ROOT),
                    "--task-root", str(task_root),
                    "--task-id", task_id,
                    "--command-file", str(protected_path),
                    "--isolation-driver", "mock-strict",
                    *extra_flags,
                ])
                self.assertEqual(
                    proc.returncode,
                    2,
                    msg=f"Protected file {protected_path.name} with {extra_flags} must fail with rc=2: {proc.stdout}{proc.stderr}",
                )
                payload = json.loads(proc.stdout)
                self.assertEqual(set(payload.keys()), STRUCTURED_8_KEYS)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["command_outcome"], "validation_error")

        self.assertEqual(status_file.read_bytes(), status_bytes_before)
        self.assertEqual(board_file.read_bytes(), board_bytes_before)
        self.assertEqual(_snapshot_tree(tdir), before_snap)


if __name__ == "__main__":
    unittest.main()
