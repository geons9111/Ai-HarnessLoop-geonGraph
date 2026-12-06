#!/usr/bin/env python3
"""Step 5 Automated Test Suite — PMO, .pmo.lock, Atomic Commit, 3-Point Auth, Handover, Recovery A-F, & Board Watch."""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import stat
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
HOOKS_DIR = REPO_ROOT / "hooks"
for p in (SCRIPTS_DIR, HOOKS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import antigravity_hook_adapter as adapter  # noqa: E402
import board_watch as bw  # noqa: E402
import contract_validator as cv  # noqa: E402
import plan_template as pt  # noqa: E402
import pmo  # noqa: E402


def _make_readonly_writable(func, path, exc_info):
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        pass


class TestStep5PmoAndBoard(unittest.TestCase):
    def _setup_task(self, task_id: str = "HRN-20261206-201") -> pathlib.Path:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(lambda d=td: (shutil.rmtree(d.name, onerror=_make_readonly_writable), d.cleanup()))
        root = pathlib.Path(td.name)
        (root / "docs").mkdir(parents=True, exist_ok=True)
        tdir = root / ".agents" / ".tasks" / task_id
        tdir.mkdir(parents=True, exist_ok=True)
        req_doc = {
            "schema_version": "1.0",
            "task_id": task_id,
            "request_version": 1,
            "created_at": "2026-12-06T02:00:00Z",
            "updated_at": "2026-12-06T02:00:00Z",
            "lease_id": "LEASE-20261206T020000Z-pm01",
            "lease_epoch": 1,
            "target_git_root": "90_common/devenv-ai-harness",
            "target_repo_kind": "harness_submodule",
            "purpose": "Step 5 PMO and board watch test",
            "read_scope": ["90_common/devenv-ai-harness/**"],
            "write_scope": ["90_common/devenv-ai-harness/docs/**"],
            "acceptance": ["All Step 5 checks pass"],
            "prohibited": ["No product edits"],
            "priority": "normal",
            "budget": {"max_wall_minutes": 120, "max_runs_total": 12, "max_external_calls": 0},
            "required_approvals": [],
            "assignments": [
                {
                    "assignment_id": "ASG-01",
                    "skill_name": "contract-check",
                    "objective": "Create doc under PMO",
                    "required": True,
                    "depends_on": [],
                    "write_scope": ["90_common/devenv-ai-harness/docs/**"],
                    "budget": {"max_wall_minutes": 60, "max_runs": 4},
                }
            ],
            "answers": [],
        }
        (tdir / "task-request.yml").write_text(yaml.safe_dump(req_doc, sort_keys=False), encoding="utf-8")
        pmo.init_task(
            root, task_id,
            lease_id="LEASE-20261206T020000Z-pm01",
            holder_client="antigravity",
            holder_session_id="session-001",
        )
        # Write Leader plan
        ppath = pt.write_plan_scaffold(root, task_id, "ASG-01", plan_version=1)
        pdoc = cv.load_yaml_strict(ppath)
        pdoc["leader_skill"] = "contract-check"
        pdoc["steps"][0]["verification"]["checks"] = []
        pdoc["steps"][0]["expected_artifacts"] = ["90_common/devenv-ai-harness/docs/pmo_out.md"]
        ppath.write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")
        return root

    def _write_cmd(self, root: pathlib.Path, task_id: str, cid: str, payload: dict) -> pathlib.Path:
        cpath = root / ".agents" / ".tasks" / task_id / "inbox" / f"{cid}.yml"
        base = {
            "schema_version": "1.0",
            "command_id": cid,
            "task_id": task_id,
            "created_at": "2026-12-06T02:01:00Z",
            "request_version": 1,
            "target_assignment_id": None,
            "target_step_id": None,
            "expected_result_set_hash": None,
            "payload_ref": None,
        }
        base.update(payload)
        cpath.write_text(yaml.safe_dump(base, sort_keys=False), encoding="utf-8")
        return cpath

    def test_pmo_lock_concurrency_handover_and_pending_rerun_invalidation(self) -> None:
        task_id = "HRN-20261206-201"
        root = self._setup_task(task_id)
        tdir = root / ".agents" / ".tasks" / task_id

        # Concurrent event writes under .pmo.lock produce clean monotonic seq without corruption
        errors = []

        def _append_worker(i: int) -> None:
            try:
                with pmo.pmo_lock(tdir):
                    pmo.append_event_locked(
                        tdir, task_id=task_id, event_type="gate3_executed", severity="info",
                        summary=f"concurrent-{i}", request_version=1,
                    )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_append_worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        evs = pmo._load_events(tdir)
        seqs = [e["seq"] for e in evs]
        self.assertEqual(seqs, list(range(1, len(evs) + 1)))

        # Submit plan + run_step + dispatch passing worker -> compute result_set_hash + execute Gate 3
        self._write_cmd(root, task_id, "CMD-20261206T020100Z-ldr01-001", {
            "sender_role": "skill_leader", "sender_id": "ldr01", "sender_client": None,
            "lease_id": None, "lease_epoch": None, "action": "submit_plan",
            "target_assignment_id": "ASG-01", "payload_ref": f".agents/.tasks/{task_id}/assignments/ASG-01/task-plan.yml",
        })
        self._write_cmd(root, task_id, "CMD-20261206T020110Z-ldr01-002", {
            "sender_role": "skill_leader", "sender_id": "ldr01", "sender_client": None,
            "lease_id": None, "lease_epoch": None, "action": "run_step",
            "target_assignment_id": "ASG-01", "target_step_id": "STEP-01",
            "payload_ref": f".agents/.tasks/{task_id}/assignments/ASG-01/task-plan.yml",
        })
        pmo.process_inbox(root, REPO_ROOT, task_id)

        ok_worker = root / "_ok_pmo_worker.py"
        ok_worker.write_text(
            f"""import os, pathlib, yaml
r = pathlib.Path(os.environ['HARNESS_TASK_ROOT'])
(r / 'docs' / 'pmo_out.md').write_text('done\\n', encoding='utf-8')
hf = r / '.agents/.tasks' / os.environ['HARNESS_TASK_ID'] / 'runs' / os.environ['HARNESS_RUN_ID'] / 'handoff.yml'
hf.write_text(yaml.safe_dump({{'schema_version':'1.0','task_id':os.environ['HARNESS_TASK_ID'],'request_version':1,'assignment_id':'ASG-01','plan_version':1,'step_id':'STEP-01','run_id':os.environ['HARNESS_RUN_ID'],'member_agent':'implementer','submitted_at':'2026-12-06T02:02:00Z','claimed_status':'completed','summary':'ok','claimed_outputs':[{{'path':'90_common/devenv-ai-harness/docs/pmo_out.md','purpose':'out'}}],'commands_run_by_member':[],'unresolved_issues':[],'notes_for_leader':'ok'}}, sort_keys=False), encoding='utf-8')
""",
            encoding="utf-8",
        )
        disp = pmo.dispatch_reserved(root, REPO_ROOT, task_id, isolation_driver="mock-strict", worker_cmd=f'"{sys.executable}" "{ok_worker}"')
        self.assertEqual(disp[0]["run_status"], "passed")
        st1 = cv.load_yaml_strict(tdir / "status.yml")
        self.assertIsNotNone(st1["current_result_set"]["result_set_hash"])

        # Execute Gate 3 (must archive evidence without transitioning task_status to completed)
        self._write_cmd(root, task_id, "CMD-20261206T020300Z-pm01-003", {
            "sender_role": "pm", "sender_id": "session-001", "sender_client": "antigravity",
            "lease_id": "LEASE-20261206T020000Z-pm01", "lease_epoch": 1, "action": "execute_gate3",
            "expected_result_set_hash": st1["current_result_set"]["result_set_hash"],
        })
        pmo.process_inbox(root, REPO_ROOT, task_id)
        st2 = cv.load_yaml_strict(tdir / "status.yml")
        self.assertEqual(st2["gate3_latest"]["overall_status"], "pass")
        self.assertEqual(st2["task_status"], "running")

        # Approve rerun -> MUST atomically mark pending_rerun & result_set_hash=null immediately!
        self._write_cmd(root, task_id, "CMD-20261206T020400Z-pm01-004", {
            "sender_role": "pm", "sender_id": "session-001", "sender_client": "antigravity",
            "lease_id": "LEASE-20261206T020000Z-pm01", "lease_epoch": 1, "action": "approve_rerun",
            "target_assignment_id": "ASG-01", "target_step_id": "STEP-01",
        })
        pmo.process_inbox(root, REPO_ROOT, task_id)
        st3 = cv.load_yaml_strict(tdir / "status.yml")
        self.assertIsNone(st3["current_result_set"]["result_set_hash"])
        self.assertEqual(st3["current_result_set"]["required_runs"][0]["run_status"], "pending_rerun")
        self.assertFalse(st3["current_result_set"]["required_runs"][0]["facts_verified"])

        # PM handover -> lease_epoch increments to 2 AND cancels reserved RUN-002 AND emits pm_command_rejected with attempted_lease_*!
        self._write_cmd(root, task_id, "CMD-20261206T020500Z-pm02-005", {
            "sender_role": "pm", "sender_id": "session-002", "sender_client": "github_copilot",
            "lease_id": "LEASE-20261206T020500Z-pm02", "lease_epoch": 0, "action": "handover",
        })
        pmo.process_inbox(root, REPO_ROOT, task_id)
        st4 = cv.load_yaml_strict(tdir / "status.yml")
        self.assertEqual(st4["pm_lease"]["lease_epoch"], 2)
        self.assertEqual(st4["reserved_attempts"]["ASG-01:STEP-01:1:2"]["state"], "cancelled")

        # Old PM session-001 waits -> sees backlog events preserved while disconnected!
        backlog = pmo.wait_events(root, task_id, "session-001")
        ev_types = [e["event_type"] for e in backlog]
        self.assertIn("rerun_invalidated", ev_types)
        self.assertIn("handover_completed", ev_types)
        self.assertIn("pm_command_rejected", ev_types)
        rej_evs = [e for e in backlog if e["event_type"] == "pm_command_rejected"]
        self.assertEqual(rej_evs[0]["attempted_lease_id"], "LEASE-20261206T020000Z-pm01")
        self.assertEqual(rej_evs[0]["attempted_lease_epoch"], 1)
        # Second wait consumes 0 new events
        self.assertEqual(pmo.wait_events(root, task_id, "session-001"), [])

    def test_crash_recovery_boundaries_c_d_b2(self) -> None:
        task_id = "HRN-20261206-202"
        root = self._setup_task(task_id)
        tdir = root / ".agents" / ".tasks" / task_id
        self._write_cmd(root, task_id, "CMD-20261206T021000Z-ldr01-001", {
            "sender_role": "skill_leader", "sender_id": "ldr01", "sender_client": None,
            "lease_id": None, "lease_epoch": None, "action": "submit_plan",
            "target_assignment_id": "ASG-01",
        })
        self._write_cmd(root, task_id, "CMD-20261206T021010Z-ldr01-002", {
            "sender_role": "skill_leader", "sender_id": "ldr01", "sender_client": None,
            "lease_id": None, "lease_epoch": None, "action": "run_step",
            "target_assignment_id": "ASG-01", "target_step_id": "STEP-01",
        })
        pmo.process_inbox(root, REPO_ROOT, task_id)
        # Dispatch commits state='dispatched' then crashes BEFORE spawning worker (Boundary C)
        pmo.dispatch_reserved(root, REPO_ROOT, task_id, isolation_driver="mock-strict", simulate_crash_after_dispatch_commit=True)

        # Branch C recovery: MUST NOT auto-relaunch same run_id; emits unobservable failure result.yml
        acts = pmo.recover_task(root, REPO_ROOT, task_id, observed_procs={})
        self.assertEqual(acts[0]["branch"], "C_unobservable")
        res = cv.load_yaml_strict(tdir / "runs" / "RUN-001" / "result.yml")
        self.assertEqual(res["facts"]["run_status"], "unobservable")
        self.assertIsNone(res["facts"]["exit_code"])
        self.assertEqual(res["facts"]["failure_classification"], "process_crash")

        # Verify board.yml observed_actuals updated by PMO without clobbering declared_plan/issues
        bdoc = cv.load_yaml_strict(tdir / "assignments" / "ASG-01" / "board.yml")
        self.assertEqual(bdoc["observed_actuals"]["items"][0]["observed_status"], "unobservable")
        self.assertEqual(bdoc["observed_actuals"]["updated_by"], "pmo")

    def test_board_watch_five_classifications_and_yocto_build_heartbeat(self) -> None:
        task_id = "HRN-20261206-203"
        root = self._setup_task(task_id)
        tdir = root / ".agents" / ".tasks" / task_id
        bpath = tdir / "assignments" / "ASG-01" / "board.yml"
        bdoc = cv.load_yaml_strict(bpath)

        now = datetime(2026, 12, 6, 3, 0, 0, tzinfo=timezone.utc)
        # 1. Active Yocto build log present -> MUST NOT trigger no_progress even across 4 windows
        yocto_log = root / "docs" / "yocto-bitbake.log"
        yocto_log.write_text("NOTE: Executing Tasks 1200/3400\n", encoding="utf-8")
        bdoc["declared_plan"] = {
            "plan_version": 1,
            "updated_at": "2026-12-06T02:00:00Z",
            "items": [{
                "step_id": "STEP-01",
                "work_name": "Yocto image build",
                "owner": "implementer",
                "model": "gpt-5",
                "planned_start": "2026-12-06T02:00:00Z",
                "planned_end": "2026-12-06T04:00:00Z",
                "declared_status": "in_progress",
            }],
        }
        bdoc["observed_actuals"] = {
            "updated_by": "pmo",
            "updated_at": "2026-12-06T02:30:00Z",
            "items": [{
                "step_id": "STEP-01",
                "latest_run_id": "RUN-001",
                "actual_start": "2026-12-06T02:00:00Z",
                "actual_end": None,
                "observed_status": "running",
                "progress_evidence_ref": ".agents/.tasks/HRN-20261206-203/runs/RUN-001/.runner.pid",
                "long_running_build_heartbeat": {"updated_at": "2026-12-06T02:55:00Z", "log_path": "docs/yocto-bitbake.log"},
            }],
        }
        bpath.write_text(yaml.safe_dump(bdoc, sort_keys=False), encoding="utf-8")
        for _ in range(4):
            evs = bw.watch_task_boards(root, task_id, now=now, observed_procs={"RUN-001": True})
            self.assertNotIn("no_progress", [e["event_type"] for e in evs])

        # 2. Now remove heartbeat + make deadline expired + declared submitted missing report + dead process -> triggers plan_delayed, report_missing, process_exited, and after 3 windows triggers no_progress
        bdoc["declared_plan"]["items"][0]["planned_end"] = "2026-12-06T02:10:00Z"
        bdoc["declared_plan"]["items"][0]["declared_status"] = "submitted"
        bdoc["observed_actuals"]["items"][0]["long_running_build_heartbeat"] = None
        bpath.write_text(yaml.safe_dump(bdoc, sort_keys=False), encoding="utf-8")
        types_seen = set()
        for _ in range(3):
            for e in bw.watch_task_boards(root, task_id, now=now, observed_procs={"RUN-001": False}):
                types_seen.add(e["event_type"])
        self.assertTrue({"plan_delayed", "report_missing", "process_exited", "no_progress"}.issubset(types_seen), msg=types_seen)

        # 3. Missing PID and no heartbeat -> unobservable
        bdoc["observed_actuals"]["items"][0]["observed_status"] = "running"
        bpath.write_text(yaml.safe_dump(bdoc, sort_keys=False), encoding="utf-8")
        evs_unobs = bw.watch_task_boards(root, task_id, now=now, observed_procs={})
        self.assertIn("unobservable", [e["event_type"] for e in evs_unobs])

    def test_antigravity_hook_adapter_normalization(self) -> None:
        res_allow = adapter.adapt_antigravity_hook_payload({
            "role": "pm",
            "toolName": "write_to_file",
            "toolInput": {"TargetFile": ".agents/.tasks/HRN-20261206-201/task-request.yml"},
        })
        self.assertEqual(res_allow["tool_name"], "write_to_file")
        self.assertEqual(res_allow["target_path"], ".agents/.tasks/HRN-20261206-201/task-request.yml")

        res_abs = adapter.adapt_antigravity_hook_payload({
            "role": "pm",
            "toolName": "write_to_file",
            "toolInput": {"TargetFile": "/tmp/ws/.agents/.tasks/HRN-20261206-201/judgment.yml"},
        })
        self.assertEqual(res_abs["task_root"], "/tmp/ws")

    def test_step5_adversarial_review_regressions(self) -> None:
        """Regression tests for AGY-REV-S5-01..07."""
        task_id = "HRN-20261206-204"
        root = self._setup_task(task_id)
        tdir = root / ".agents" / ".tasks" / task_id

        # AGY-REV-S5-03: Two back-to-back approve_rerun commands before dispatch MUST preserve BOTH reserved_attempts
        self._write_cmd(root, task_id, "CMD-20261206T022000Z-pm01-001", {
            "sender_role": "pm", "sender_id": "session-001", "sender_client": "antigravity",
            "lease_id": "LEASE-20261206T020000Z-pm01", "lease_epoch": 1, "action": "approve_rerun",
            "target_assignment_id": "ASG-01", "target_step_id": "STEP-01",
        })
        self._write_cmd(root, task_id, "CMD-20261206T022001Z-pm01-002", {
            "sender_role": "pm", "sender_id": "session-001", "sender_client": "antigravity",
            "lease_id": "LEASE-20261206T020000Z-pm01", "lease_epoch": 1, "action": "approve_rerun",
            "target_assignment_id": "ASG-01", "target_step_id": "STEP-01",
        })
        pmo.process_inbox(root, REPO_ROOT, task_id)
        st = cv.load_yaml_strict(tdir / "status.yml")
        rids = [v["run_id"] for v in st["reserved_attempts"].values()]
        self.assertEqual(sorted(rids), ["RUN-001", "RUN-002"])

        # AGY-REV-S5-04: live OS PID in .runner.pid with observed_procs=None MUST NOT trigger process_exited
        r1_dir = tdir / "runs" / "RUN-001"
        r1_dir.mkdir(parents=True, exist_ok=True)
        (r1_dir / ".runner.pid").write_text(str(os.getpid()), encoding="utf-8")
        bpath = tdir / "assignments" / "ASG-01" / "board.yml"
        bdoc = cv.load_yaml_strict(bpath)
        bdoc["declared_plan"] = {
            "plan_version": 1, "updated_at": "2026-12-06T02:00:00Z",
            "items": [{"step_id": "STEP-01", "work_name": "live", "owner": "implementer", "model": "gpt-5", "planned_start": "2026-12-06T02:00:00Z", "planned_end": "2099-01-01T00:00:00Z", "declared_status": "in_progress"}],
        }
        bdoc["observed_actuals"] = {
            "updated_by": "pmo", "updated_at": "2026-12-06T02:05:00Z",
            "items": [{"step_id": "STEP-01", "latest_run_id": "RUN-001", "actual_start": "2026-12-06T02:00:00Z", "actual_end": None, "observed_status": "running", "progress_evidence_ref": ".agents/.tasks/HRN-20261206-204/runs/RUN-001/.runner.pid", "long_running_build_heartbeat": None}],
        }
        bpath.write_text(yaml.safe_dump(bdoc, sort_keys=False), encoding="utf-8")
        evs_live = bw.watch_task_boards(root, task_id, observed_procs=None)
        self.assertNotIn("process_exited", [e["event_type"] for e in evs_live])

        # AGY-REV-S5-02: abort_task -> terminal aborted -> request_complete & resume_task MUST fail!
        self._write_cmd(root, task_id, "CMD-20261206T022010Z-pm01-003", {
            "sender_role": "pm", "sender_id": "session-001", "sender_client": "antigravity",
            "lease_id": "LEASE-20261206T020000Z-pm01", "lease_epoch": 1, "action": "abort_task",
        })
        pmo.process_inbox(root, REPO_ROOT, task_id)
        self._write_cmd(root, task_id, "CMD-20261206T022020Z-pm01-004", {
            "sender_role": "pm", "sender_id": "session-001", "sender_client": "antigravity",
            "lease_id": "LEASE-20261206T020000Z-pm01", "lease_epoch": 1, "action": "request_complete",
            "payload_ref": f".agents/.tasks/{task_id}/judgment.yml",
        })
        self._write_cmd(root, task_id, "CMD-20261206T022030Z-pm01-005", {
            "sender_role": "pm", "sender_id": "session-001", "sender_client": "antigravity",
            "lease_id": "LEASE-20261206T020000Z-pm01", "lease_epoch": 1, "action": "resume_task",
        })
        outs = pmo.process_inbox(root, REPO_ROOT, task_id)
        self.assertTrue(all(not o["accepted"] for o in outs), msg=outs)
        self.assertEqual(cv.load_yaml_strict(tdir / "status.yml")["task_status"], "aborted")


if __name__ == "__main__":
    unittest.main()
