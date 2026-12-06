#!/usr/bin/env python3
"""Regression tests for all code & policy findings from Sol's static reviews & re-reviews."""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import adapter_loader as al  # noqa: E402
import boundary_runner as br  # noqa: E402
import contract_validator as cv  # noqa: E402
import egress_guard as eg  # noqa: E402
import harness  # noqa: E402
import jev_eval as jev  # noqa: E402
import l3_improve as l3  # noqa: E402
import pmo  # noqa: E402
import render_board_dashboard as rbd  # noqa: E402
import stop_gate as sg  # noqa: E402
import tool_acquire as ta  # noqa: E402


def _make_readonly_writable(func, path, exc_info):
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        pass


class TestSolStaticReviewFixes(unittest.TestCase):
    def _tmp_dir(self) -> pathlib.Path:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(lambda d=td: (shutil.rmtree(d.name, onerror=_make_readonly_writable), d.cleanup()))
        return pathlib.Path(td.name)

    def test_2_4_bwrap_single_file_bind_does_not_widen_to_parent_dir(self) -> None:
        root = self._tmp_dir()
        task_root = root / "task"
        task_root.mkdir(parents=True)
        run_dir = task_root / ".agents" / ".tasks" / "HRN-20261206-901" / "runs" / "RUN-001"
        run_dir.mkdir(parents=True)
        ctx_path = run_dir / "run-context.json"
        ctx_path.write_text("{}", encoding="utf-8")

        new_file_scope = "90_common/devenv-ai-harness/docs/new_only.md"
        target_file = task_root / "docs" / "new_only.md"
        self.assertFalse(target_file.exists())

        cmd, precreated, created_dirs = br._build_bwrap_bind_args(task_root, run_dir, ctx_path, [new_file_scope])
        self.assertIn(target_file, precreated)
        self.assertIn(target_file.parent, created_dirs)
        self.assertTrue(target_file.is_file())

        bind_pairs = [(cmd[i + 1], cmd[i + 2]) for i, tok in enumerate(cmd) if tok == "--bind"]
        bound_targets = [dst for _, dst in bind_pairs]
        self.assertIn(str(target_file), bound_targets)
        self.assertNotIn(str(target_file.parent), bound_targets)

        # Extensionless exact file paths (existing and new) MUST bind as files, never widen or mkdir as dirs
        existing_no_ext = task_root / "Makefile"
        existing_no_ext.write_text("all:\n\techo hi\n", encoding="utf-8")
        new_no_ext_scope = "90_common/devenv-ai-harness/build/ArtifactBin"
        cmd2, pre2, dirs2 = br._build_bwrap_bind_args(
            task_root, run_dir, ctx_path, ["Makefile", new_no_ext_scope]
        )
        self.assertTrue(existing_no_ext.is_file())
        self.assertTrue((task_root / "build" / "ArtifactBin").is_file())
        self.assertEqual(pre2, [task_root / "build" / "ArtifactBin"])
        self.assertEqual(dirs2, [task_root / "build"])
        bound2 = [cmd2[i + 2] for i, tok in enumerate(cmd2) if tok == "--bind"]
        self.assertIn(str(existing_no_ext), bound2)
        self.assertIn(str(task_root / "build" / "ArtifactBin"), bound2)
        self.assertNotIn(str(task_root), bound2)
        self.assertNotIn(str(task_root / "build"), bound2)

        # Cleanup preserves intentional 0-byte artifact (updated mtime) while removing untouched placeholder
        intentional_empty = task_root / "build" / "EMPTY_OK"
        untouched_ph = task_root / "build" / "UNTOUCHED"
        intentional_empty.touch()
        untouched_ph.touch()
        os.utime(untouched_ph, ns=(br.PLACEHOLDER_MTIME_NS, br.PLACEHOLDER_MTIME_NS))
        errs = br._cleanup_precreated_paths([intentional_empty, untouched_ph], [], worker_launched=True)
        self.assertEqual(errs, [])
        self.assertTrue(intentional_empty.is_file())
        self.assertFalse(untouched_ph.exists())

        # Setup fixture for pre-launch rejection and cleanup tests
        setup_task_root = root / "pos_setup"
        shutil.copytree(REPO_ROOT / "tests" / "fixtures" / "pos_01_complete", setup_task_root)
        tid = "HRN-20261206-001"
        plan_p = setup_task_root / ".agents" / ".tasks" / tid / "assignments" / "ASG-01" / "task-plan.yml"
        pdoc = cv.load_yaml_strict(plan_p)
        req_p = setup_task_root / ".agents" / ".tasks" / tid / "task-request.yml"
        rdoc = cv.load_yaml_strict(req_p)

        # Non-recursive /* scope CANNOT be enforced without widening in bwrap -> reject pre-launch (0 spawns)
        pdoc["steps"][0]["write_scope"] = ["90_common/devenv-ai-harness/docs/*"]
        pdoc["steps"][0]["expected_artifacts"] = ["90_common/devenv-ai-harness/docs/a.md"]
        plan_p.write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")
        rdoc["write_scope"] = ["90_common/devenv-ai-harness/docs/**"]
        rdoc["assignments"][0]["write_scope"] = list(rdoc["write_scope"])
        req_p.write_text(yaml.safe_dump(rdoc, sort_keys=False), encoding="utf-8")
        with mock.patch.object(br, "_establish_isolation_mode", return_value=(True, "worktree_ro_bind", "mocked bwrap")):
            rc_star, out_star = br.run_bounded_step(
                repo_root=REPO_ROOT, task_root=setup_task_root, task_id=tid, assignment_id="ASG-01",
                step_id="STEP-01", run_id="RUN-903", isolation_driver="bwrap", worker_cmd="echo should_not_run",
            )
        self.assertEqual(rc_star, 3)
        self.assertEqual(out_star["worker_invocations"], 0)
        self.assertIn("unsupported_non_recursive_bwrap_scope", out_star["rejection_reason"])

        # Exact path pointing to an existing directory MUST NOT widen to RW directory bind -> reject pre-launch
        (setup_task_root / "existing_dir").mkdir(exist_ok=True)
        pdoc["steps"][0]["write_scope"] = ["90_common/devenv-ai-harness/existing_dir"]
        pdoc["steps"][0]["expected_artifacts"] = ["90_common/devenv-ai-harness/existing_dir"]
        plan_p.write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")
        rdoc["write_scope"] = ["90_common/devenv-ai-harness/existing_dir/**"]
        rdoc["assignments"][0]["write_scope"] = list(rdoc["write_scope"])
        req_p.write_text(yaml.safe_dump(rdoc, sort_keys=False), encoding="utf-8")
        with mock.patch.object(br, "_establish_isolation_mode", return_value=(True, "worktree_ro_bind", "mocked bwrap")):
            rc_ed, out_ed = br.run_bounded_step(
                repo_root=REPO_ROOT, task_root=setup_task_root, task_id=tid, assignment_id="ASG-01",
                step_id="STEP-01", run_id="RUN-904", isolation_driver="bwrap", worker_cmd="echo should_not_run",
            )
        self.assertEqual(rc_ed, 3)
        self.assertEqual(out_ed["worker_invocations"], 0)
        self.assertIn("exact_scope_conflicts_with_existing_directory", out_ed["rejection_reason"])

        # Mid-setup failure cleanup & cleanup error recording in run_bounded_step
        (setup_task_root / "conflict_file").write_text("not a dir", encoding="utf-8")
        pdoc["steps"][0]["write_scope"] = ["90_common/devenv-ai-harness/pre_ok/item", "90_common/devenv-ai-harness/conflict_file/**"]
        pdoc["steps"][0]["expected_artifacts"] = ["90_common/devenv-ai-harness/pre_ok/item"]
        plan_p.write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")
        rdoc["write_scope"] = ["90_common/devenv-ai-harness/pre_ok/**", "90_common/devenv-ai-harness/conflict_file/**", "90_common/devenv-ai-harness/cleanup_dir/**"]
        rdoc["assignments"][0]["write_scope"] = list(rdoc["write_scope"])
        req_p.write_text(yaml.safe_dump(rdoc, sort_keys=False), encoding="utf-8")

        with mock.patch.object(br, "_establish_isolation_mode", return_value=(True, "worktree_ro_bind", "mocked bwrap")):
            rc_abort, out_abort = br.run_bounded_step(
                repo_root=REPO_ROOT,
                task_root=setup_task_root,
                task_id=tid,
                assignment_id="ASG-01",
                step_id="STEP-01",
                run_id="RUN-901",
                isolation_driver="bwrap",
                worker_cmd="echo should_not_run",
            )
        self.assertEqual(rc_abort, 3)
        self.assertEqual(out_abort["worker_invocations"], 0)
        self.assertIn("bwrap_bind_setup_failed", out_abort["rejection_reason"])
        self.assertFalse((setup_task_root / "pre_ok" / "item").exists())
        self.assertFalse((setup_task_root / "pre_ok").exists())

        # Cleanup OSError during post-worker cleanup MUST be recorded in scope_and_lint findings
        pdoc["steps"][0]["write_scope"] = ["90_common/devenv-ai-harness/cleanup_dir/item"]
        pdoc["steps"][0]["expected_artifacts"] = ["90_common/devenv-ai-harness/cleanup_dir/item"]
        plan_p.write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")
        with (
            mock.patch.object(br, "_establish_isolation_mode", return_value=(True, "worktree_ro_bind", "mocked bwrap")),
            mock.patch.object(br.subprocess, "run", return_value=subprocess.CompletedProcess(["bwrap"], 0, "", "")),
            mock.patch.object(br, "_cleanup_precreated_paths", return_value=["bwrap_cleanup_failed:simulated_err"]),
        ):
            _, out_clean_err = br.run_bounded_step(
                repo_root=REPO_ROOT,
                task_root=setup_task_root,
                task_id=tid,
                assignment_id="ASG-01",
                step_id="STEP-01",
                run_id="RUN-902",
                isolation_driver="bwrap",
                worker_cmd="echo ok",
            )
        res_doc = cv.load_yaml_strict(pathlib.Path(out_clean_err["result_path"]))
        self.assertTrue(res_doc["facts"]["scope_violation_detected"])
        chk_doc = json.loads((setup_task_root / res_doc["facts"]["check_refs"][0]["path"]).read_text(encoding="utf-8"))
        self.assertTrue(any("bwrap_cleanup_failed:simulated_err" in f["message"] for f in chk_doc["findings"]))

    def test_2_1_stale_pmo_lock_dead_vs_live_pid_and_isolation_driver(self) -> None:
        root = self._tmp_dir()
        tdir = root / ".agents" / ".tasks" / "HRN-20261206-902"
        tdir.mkdir(parents=True)
        lock_p = tdir / ".pmo.lock"

        # 1. Crash remnant text (dead PID without OS lock) does NOT block immediate OS lock acquisition
        lock_p.write_text("L pid=99999999 ts=2020-01-01T00:00:00Z\n", encoding="utf-8")
        with pmo.pmo_lock(tdir, timeout_sec=0.5):
            content = lock_p.read_text(encoding="utf-8")
            self.assertIn(f"pid={os.getpid()}", content)
        self.assertTrue(lock_p.exists())

        # 2. Live OS lock held by another OS process MUST block & time out (cannot be stolen)
        ready_flag = root / "child_locked.flag"
        holder_script = root / "lock_holder.py"
        holder_script.write_text(
            "import pathlib, sys, time\n"
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
            "import pmo\n"
            "tdir = pathlib.Path(sys.argv[1])\n"
            "flag = pathlib.Path(sys.argv[2])\n"
            "with pmo.pmo_lock(tdir, timeout_sec=5.0):\n"
            "    flag.write_text('locked', encoding='utf-8')\n"
            "    time.sleep(0.55)\n",
            encoding="utf-8",
        )
        holder = subprocess.Popen([sys.executable, str(holder_script), str(tdir), str(ready_flag)])
        try:
            wait_deadline = time.monotonic() + 5.0
            while not ready_flag.exists() and time.monotonic() < wait_deadline:
                time.sleep(0.01)
            self.assertTrue(ready_flag.exists())
            with self.assertRaises(TimeoutError):
                with pmo.pmo_lock(tdir, timeout_sec=0.06):
                    pass
        finally:
            if holder.poll() is None:
                holder.wait(timeout=10)

        # 3. _resolve_isolation_driver enforces adapter runtime policy strictly
        self.assertEqual(pmo._resolve_isolation_driver(REPO_ROOT, "auto", adapter_id="gcu3"), "bwrap")
        self.assertEqual(pmo._resolve_isolation_driver(REPO_ROOT, "auto", adapter_id="linux-vm"), "bwrap")
        self.assertEqual(pmo._resolve_isolation_driver(REPO_ROOT, "auto", adapter_id="windows"), "mock-strict")
        with self.assertRaises(ValueError):
            pmo._resolve_isolation_driver(REPO_ROOT, "mock-strict", adapter_id="gcu3")
        with self.assertRaises(FileNotFoundError):
            pmo._resolve_isolation_driver(REPO_ROOT, "auto", adapter_id="missing_adapter_xyz")

        # 4. dispatch_reserved rejects invalid policy BEFORE mutating status.yml or runs_total/runs_used
        pos_root = root / "pos_disp"
        shutil.copytree(REPO_ROOT / "tests" / "fixtures" / "pos_01_complete", pos_root)
        st_p = pos_root / ".agents" / ".tasks" / "HRN-20261206-001" / "status.yml"
        st_before_bytes = st_p.read_bytes()
        with self.assertRaises(ValueError):
            pmo.dispatch_reserved(pos_root, REPO_ROOT, "HRN-20261206-001", isolation_driver="mock-strict", adapter_id="gcu3")
        self.assertEqual(st_p.read_bytes(), st_before_bytes)
        with self.assertRaises(FileNotFoundError):
            pmo.dispatch_reserved(pos_root, REPO_ROOT, "HRN-20261206-001", isolation_driver="auto", adapter_id="missing_adapter_xyz")
        self.assertEqual(st_p.read_bytes(), st_before_bytes)

        # 5. Concurrent multi-process OS lock preserves mutual exclusion (max_active == 1)
        events_file = root / "concurrent_cs.log"
        worker_script = root / "concurrent_worker.py"
        worker_script.write_text(
            "import pathlib, sys, time\n"
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
            "import pmo\n"
            "tdir = pathlib.Path(sys.argv[1])\n"
            "logp = pathlib.Path(sys.argv[2])\n"
            "wid = sys.argv[3]\n"
            "with pmo.pmo_lock(tdir, timeout_sec=10.0):\n"
            "    with open(logp, 'a', encoding='utf-8') as fh:\n"
            "        fh.write(f'ENTER {wid}\\n')\n"
            "    time.sleep(0.05)\n"
            "    with open(logp, 'a', encoding='utf-8') as fh:\n"
            "        fh.write(f'EXIT {wid}\\n')\n",
            encoding="utf-8",
        )
        procs = [
            subprocess.Popen([sys.executable, str(worker_script), str(tdir), str(events_file), f"w{idx}"])
            for idx in range(5)
        ]
        for p in procs:
            try:
                self.assertEqual(p.wait(timeout=20), 0)
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait()
        lines = events_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 10)
        active = 0
        max_active = 0
        for line in lines:
            kind, wid = line.split()
            active += 1 if kind == "ENTER" else -1
            max_active = max(max_active, active)
            self.assertGreaterEqual(active, 0)
        self.assertEqual(max_active, 1)

    def test_5_6_harness_direct_executable_uses_verified_exec_path(self) -> None:
        root = self._tmp_dir()
        fake_repo = root / "repo"
        (fake_repo / "templates").mkdir(parents=True)
        (fake_repo / "adapters" / "default").mkdir(parents=True)
        shutil.copy2(REPO_ROOT / "adapters" / "default" / "adapter.yml", fake_repo / "adapters" / "default" / "adapter.yml")
        shutil.copy2(REPO_ROOT / "templates" / "tool-input.schema.json", fake_repo / "templates" / "tool-input.schema.json")
        shutil.copy2(REPO_ROOT / "templates" / "check.schema.json", fake_repo / "templates" / "check.schema.json")
        bin_rel = "bin/direct_checker"
        bin_abs = fake_repo / bin_rel
        bin_abs.parent.mkdir(parents=True)
        payload = b"#!/bin/sh\necho ok\n"
        bin_abs.write_bytes(payload)
        sha = cv.file_raw_sha256(bin_abs)

        manifest = {
            "schema_version": "1.0",
            "tool_id": "direct_checker",
            "display_name": "Direct Checker",
            "version": "1.0.0",
            "index_ref": "docs/tool-index.md#direct_checker",
            "source": {"origin_kind": "local_internal", "url": None, "license": "internal", "vendor_path": f"90_common/devenv-ai-harness/{bin_rel}", "sha256": sha},
            "approval": {
                "status": "registered",
                "sandbox_execution_approval": {"approved": True, "approved_by": "u", "approved_at": "2026-12-06T00:00:00Z"},
                "operational_registration_approval": {
                    "approved": True, "approved_by": "pm", "approved_at": "2026-12-06T00:01:00Z",
                    "vendor_path": f"90_common/devenv-ai-harness/{bin_rel}", "vendor_version": "1.0.0", "vendor_sha256": sha,
                },
            },
            "invocation": {
                "executable": f"90_common/devenv-ai-harness/{bin_rel}",
                "args": [],
                "target_script_arg_index": None,
                "permissions": {"network_access": False, "filesystem_write": False, "side_effects": "none"},
                "allowed_roles": ["skill_leader"],
                "input_schema_ref": "templates/tool-input.schema.json",
                "output_schema_ref": "templates/check.schema.json",
                "arg_mapping": {"selftest": {"when_true_append_args": ["--selftest"], "when_false_append_args": []}},
            },
        }
        ok, msg, argv, _ = harness.pre_launch_check(
            fake_repo, manifest, role="skill_leader", version_pin="1.0.0", raw_input={"selftest": True}, adapter_id="default"
        )
        self.assertTrue(ok, msg)
        self.assertEqual(pathlib.Path(argv[0]).resolve(), bin_abs.resolve())

        seen_cmd = []
        valid_out = {
            "schema_version": "1.0",
            "check_id": "SELFTEST-DIRECT-1",
            "check_name": "direct_checker",
            "tool_id": "direct_checker",
            "tool_version": "1.0.0",
            "task_id": "HRN-00000000-000",
            "request_version": 1,
            "assignment_id": "ASG-00",
            "step_id": "STEP-00",
            "run_id": "RUN-000",
            "target_git_root": ".",
            "executed_at": "2026-12-06T00:00:00Z",
            "status": "pass",
            "required": False,
            "summary": "ok",
            "metrics": {"duration_ms": 1, "checked_files": 0, "errors": 0, "warnings": 0},
            "findings": [],
        }

        def _fake_spawner(cmd):
            seen_cmd.extend(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(valid_out), "")

        rc_run, out_run = harness.run_tool(
            fake_repo,
            "direct_checker",
            role="skill_leader",
            version_pin="1.0.0",
            raw_input={"selftest": True},
            manifest_override=manifest,
            spawner=_fake_spawner,
            adapter_id="default",
        )
        self.assertEqual(rc_run, 0, out_run)
        self.assertEqual(pathlib.Path(seen_cmd[0]).resolve(), bin_abs.resolve())

    def test_5_7_stop_gate_requires_jev_when_declared_required(self) -> None:
        root = self._tmp_dir()
        pos1 = root / "pos1"
        shutil.copytree(REPO_ROOT / "tests" / "fixtures" / "pos_01_complete", pos1)
        req_p = pos1 / ".agents" / ".tasks" / "HRN-20261206-001" / "task-request.yml"
        req_doc = cv.load_yaml_strict(req_p)
        req_doc["jev_required"] = True
        req_p.write_text(yaml.safe_dump(req_doc, sort_keys=False), encoding="utf-8")

        ok, _, ev = sg.execute_gate3(repo_root=REPO_ROOT, task_root=pos1, task_id="HRN-20261206-001")
        self.assertFalse(ok)
        self.assertEqual(ev["checks"]["jev_gate"], "fail")
        self.assertTrue(any(f["code"] == "MISSING_REQUIRED_JEV_RECORD" for f in ev["findings"]))

        # Auto-discovered run-local JEV with wrong attribution (with jev_records: []) MUST fail & NOT count!
        jev_dir = pos1 / ".agents" / ".tasks" / "HRN-20261206-001" / "runs" / "RUN-001" / "jev"
        jev_dir.mkdir(parents=True, exist_ok=True)
        bad_jev_rel = ".agents/.tasks/HRN-20261206-001/runs/RUN-001/jev/TRIAL-01.jev.yml"
        fix_raw = json.loads((REPO_ROOT / "tests" / "fixtures" / "jev_step4_contract_fixtures.json").read_text(encoding="utf-8"))
        sample_jev = dict(fix_raw["fixtures"]["normal_ok"])
        sample_jev.pop("external_calls_made", None)
        sample_jev.update({
            "task_id": "HRN-20261206-999",  # wrong task attribution
            "request_version": 1,
            "assignment_id": "ASG-01",
            "run_id": "RUN-001",
            "evaluated_at": "2026-12-06T00:00:00Z",
        })
        (pos1 / bad_jev_rel).write_text(yaml.safe_dump(sample_jev, sort_keys=False), encoding="utf-8")
        ok_auto, _, ev_auto = sg.execute_gate3(repo_root=REPO_ROOT, task_root=pos1, task_id="HRN-20261206-001")
        self.assertFalse(ok_auto)
        self.assertEqual(ev_auto["checks"]["jev_gate"], "fail")
        self.assertTrue(any(f["code"] == "JEV_ATTRIBUTION_MISMATCH" for f in ev_auto["findings"]), ev_auto["findings"])
        self.assertTrue(any(f["code"] == "MISSING_REQUIRED_JEV_RECORD" for f in ev_auto["findings"]), ev_auto["findings"])

        # Explicit reference pointing outside task/runs MUST fail with JEV_PATH_OUTSIDE_TASK_RUNS
        jdg_p = pos1 / ".agents" / ".tasks" / "HRN-20261206-001" / "judgment.yml"
        j_outside = pos1 / "outside.jev.yml"
        j_outside.write_text(yaml.safe_dump({"schema_version": "1.0"}), encoding="utf-8")
        jdg_doc = cv.load_yaml_strict(jdg_p)
        jdg_doc["jev_records"] = ["outside.jev.yml"]
        jdg_p.write_text(yaml.safe_dump(jdg_doc, sort_keys=False), encoding="utf-8")
        ok_out, _, ev_out = sg.execute_gate3(repo_root=REPO_ROOT, task_root=pos1, task_id="HRN-20261206-001")
        self.assertFalse(ok_out)
        self.assertTrue(any(f["code"] == "JEV_PATH_OUTSIDE_TASK_RUNS" for f in ev_out["findings"]))

    def test_adapter_loader_strict_validation_rejects_bad_types_and_enums(self) -> None:
        root = self._tmp_dir()
        bad_rt_dir = root / "adapters" / "bad_rt"
        bad_rt_dir.mkdir(parents=True)
        (bad_rt_dir / "adapter.yml").write_text(
            yaml.safe_dump({"schema_version": "1.0", "adapter_id": "bad_rt", "harness_rel": ".", "runtime": "not-a-dict"}),
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            al.load_adapter(root, adapter_id="bad_rt")

        bad_enum_dir = root / "adapters" / "bad_enum"
        bad_enum_dir.mkdir(parents=True)
        (bad_enum_dir / "adapter.yml").write_text(
            yaml.safe_dump({
                "schema_version": "1.0",
                "adapter_id": "bad_enum",
                "harness_rel": ".",
                "runtime": {"confinement_mode": "disabled_magic"},
            }),
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            al.load_adapter(root, adapter_id="bad_enum")

    def test_11_l3_improve_requires_explicit_callbacks_and_marks_rollback_failed(self) -> None:
        root = self._tmp_dir()
        lessons_p = root / "lessons.yml"
        l3.open_l3_improvement(
            lessons_p, lesson_id="LES-901", origin_task_id="HRN-20261206-901", origin_run_id="RUN-001",
            failure_evidence_ref=".agents/.tasks/HRN-20261206-901/runs/RUN-001/result.yml",
            result_doc={"facts": {"run_status": "failed", "failure_classification": "invalid_output", "scope_violation_detected": False}},
            improvement_hrn_task_id="HRN-20261206-999",
            previous_verified_version="1.0.0", candidate_version="1.0.1", summary="strict l3",
        )
        with self.assertRaises(ValueError):
            l3.process_l3_decision(lessons_p, lesson_id="LES-901", pm_decision="adopt", isolation_passed=True, new_run_id="RUN-002")

        # rollback_fn=None MUST record rollback_failed, never rolled_back
        out_no_rb = l3.process_l3_decision(
            lessons_p, lesson_id="LES-901", pm_decision="adopt", isolation_passed=True,
            new_run_id="RUN-002", apply_fn=lambda v: True, rerun_fn=lambda rid: False, rollback_fn=None,
        )
        self.assertEqual(out_no_rb["lesson"]["status"], "rollback_failed")
        self.assertEqual(out_no_rb["lesson"]["rollback_error"], "rollback_fn_not_provided")

    def test_11_tool_acquire_rejects_boolean_wrong_sha_and_tampered_persisted_evidence(self) -> None:
        root = self._tmp_dir()
        fake_repo = root / "repo"
        (fake_repo / "templates").mkdir(parents=True)
        (fake_repo / "tools" / "manifests").mkdir(parents=True)
        ledger = root / "ledger.yml"
        payload = b"#!/usr/bin/env python3\nprint('ok')\n"
        good_sha = "sha256:" + hashlib.sha256(payload).hexdigest()
        ta.record_candidate(
            ledger, tool_id="strict_tool", version="1.0.0",
            source_url="https://example.org/strict.py", license_name="MIT", expected_sha256=good_sha,
        )
        cid = "CAND-strict_tool-1.0.0"

        def _write_ev(sb_dir: pathlib.Path, doc: dict) -> dict:
            ev_p = sb_dir / "bad_report.json"
            ev_p.write_text(json.dumps(doc), encoding="utf-8")
            out = dict(doc)
            out["evidence_path"] = str(ev_p)
            return out

        bad_trials = (
            lambda p: True,
            lambda p: {"ok": True, "isolation_driver": "bwrap", "candidate_sha256": good_sha, "network_isolated": True, "product_code_provided": False, "credentials_provided": False},  # missing evidence_path
            lambda p: _write_ev(p.parent, {"ok": True, "isolation_driver": "bwrap", "candidate_sha256": "sha256:" + ("0" * 64), "network_isolated": True, "product_code_provided": False, "credentials_provided": False, "runner_id": "r1", "executed_at": "2026-12-06T00:00:00Z"}),
            lambda p: _write_ev(p.parent, {"ok": True, "isolation_driver": "ast_only", "candidate_sha256": good_sha, "network_isolated": True, "product_code_provided": False, "credentials_provided": False, "runner_id": "r1", "executed_at": "2026-12-06T00:00:00Z"}),
        )
        for fn in bad_trials:
            ok_sb, reason, cand = ta.verify_candidate_in_sandbox(
                ledger, candidate_id=cid, trial_approval={"approved": True, "approved_by": "user"},
                sandbox_dir=root / "sb", fetch_fn=lambda u: payload, trial_fn=fn,
            )
            self.assertFalse(ok_sb)
            self.assertEqual(reason, "invalid_or_unverified_isolation_evidence")
            self.assertFalse(cand["sandbox_evidence"]["isolation_verified"])

        # Valid Stage 1 persisted evidence -> tamper on-disk report -> Stage 2 MUST reject!
        def _good_trial(p: pathlib.Path) -> dict:
            return _write_ev(p.parent, {
                "ok": True, "isolation_driver": "bwrap", "candidate_sha256": good_sha,
                "network_isolated": True, "product_code_provided": False, "credentials_provided": False,
                "runner_id": "trusted-runner-1", "executed_at": "2026-12-06T00:00:00Z",
            })

        ok_sb, _, cand_ok = ta.verify_candidate_in_sandbox(
            ledger, candidate_id=cid, trial_approval={"approved": True, "approved_by": "user"},
            sandbox_dir=root / "sb", fetch_fn=lambda u: payload, trial_fn=_good_trial,
        )
        self.assertTrue(ok_sb)
        ev_file = pathlib.Path(cand_ok["sandbox_evidence"]["evidence_path"])
        ev_file.write_text(json.dumps({"ok": False, "tampered": True}), encoding="utf-8")
        ok_prom, msg_prom, _ = ta.promote_candidate_to_registered(
            ledger, repo_root=fake_repo, candidate_id=cid,
            pm_approval={"approved": True, "approved_by": "pm"}, regression_evidence_ref="tests/ref.py",
        )
        self.assertFalse(ok_prom)
        self.assertEqual(msg_prom, "stage1_isolation_evidence_tampered")

    def test_jev_egress_blocks_bare_apikey_and_mocked_typesafe_transport(self) -> None:
        root = self._tmp_dir()
        blk = eg.inspect_outbound_payload({"raw": "apikey_1234567890abcdef1234567890"})
        self.assertFalse(blk["allowed"])
        self.assertEqual(blk["status"], "blocked_sensitive")

        policy_p = root / "policy.yml"
        pol = cv.load_yaml_strict(REPO_ROOT / "config" / "model-policy.yml")
        pol["tiers"][0]["company_approved"] = True
        pol["tiers"][0]["configured"] = True
        policy_p.write_text(yaml.safe_dump(pol, sort_keys=False), encoding="utf-8")

        class _FakeChoiceAns:
            choice = "accept"
            confidence = 0.91
            probabilities = {"accept": 0.91, "retry": 0.06, "escalate": 0.03}

        class _FakeResp:
            model = "jev-1.13.0"
            answers = {"judgment": _FakeChoiceAns()}

        class _FakeClient:
            def __init__(self, *, api_key: str, timeout: float = 30.0):
                self.api_key = api_key

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def system_one(self, *, model: str, state: str, questions: dict):
                return _FakeResp()

        fake_mod = types.SimpleNamespace(TypeSafeClient=_FakeClient, Choice=lambda **kw: kw)
        with mock.patch.dict(sys.modules, {"typesafe_sdk": fake_mod}):
            transport = jev.create_typesafe_jev_transport(api_key="dummy-key-never-logged", model="jev-latest")
            jdoc, out_p, calls = jev.evaluate_judgment(
                repo_root=REPO_ROOT,
                task_root=root,
                task_id="HRN-20261206-909",
                request_version=1,
                assignment_id="ASG-01",
                run_id="RUN-001",
                trial_id="TRIAL-01",
                question_type="result_classification",
                candidate_values=["accept", "retry", "escalate"],
                fact_input_refs=[],
                payload_for_model={"checks": "all_pass"},
                policy_path=policy_p,
                transport_fn=transport,
            )
        self.assertEqual(calls, 1)
        self.assertEqual(jdoc["method"], "jev")
        self.assertEqual(jdoc["route_status"], "ok")
        self.assertEqual(jdoc["selected_value"], "accept")
        self.assertEqual(jdoc["model_version"], "jev-1.13.0")
        self.assertAlmostEqual(jdoc["probability"]["top1_confidence"], 0.91, places=5)
        self.assertAlmostEqual(jdoc["probability"]["margin_top2"], 0.85, places=5)
        self.assertTrue(out_p.is_file())
        self.assertNotIn("dummy-key-never-logged", out_p.read_text(encoding="utf-8"))



    def test_boundary_runner_rejects_empty_worker_cmd_pre_launch(self) -> None:
        root = self._tmp_dir()
        shutil.copytree(REPO_ROOT / "tests" / "fixtures" / "pos_01_complete", root / "t")
        task_root = root / "t"
        tid = "HRN-20261206-001"
        for idx, bad_cmd in enumerate((None, "   "), start=1):
            rid = f"RUN-91{idx}"
            rc, info = br.run_bounded_step(
                repo_root=REPO_ROOT,
                task_root=task_root,
                task_id=tid,
                assignment_id="ASG-01",
                step_id="STEP-01",
                run_id=rid,
                isolation_driver="mock-strict",
                worker_cmd=bad_cmd,
            )
            self.assertEqual(rc, 3)
            self.assertEqual(info["worker_invocations"], 0)
            self.assertEqual(info["run_status"], "boundary_rejected")
            self.assertEqual(info["rejection_reason"], "missing_worker_command")
            res_doc = cv.load_yaml_strict(task_root / ".agents" / ".tasks" / tid / "runs" / rid / "result.yml")
            self.assertFalse(res_doc["pre_execution_boundary"]["boundary_established"])
            self.assertFalse(res_doc["facts"]["facts_verified"])

    def test_pmo_dispatch_and_daemon_require_worker_cmd_without_mutating_state(self) -> None:
        root = self._tmp_dir()
        shutil.copytree(REPO_ROOT / "tests" / "fixtures" / "pos_01_complete", root / "t")
        task_root = root / "t"
        tid = "HRN-20261206-001"
        task_dir = task_root / ".agents" / ".tasks" / tid
        st_p = task_dir / "status.yml"
        st_doc = cv.load_yaml_strict(st_p)
        st_doc["reserved_attempts"]["ASG-01:STEP-01:1:2"] = {
            "run_id": "RUN-002",
            "state": "reserved",
            "command_id": "CMD-20261206T000955Z-ldr01-002",
            "request_version": 1,
            "authorized_by_role": "skill_leader",
            "lease_id": None,
            "lease_epoch": None,
            "sender_id": None,
            "sender_client": None,
            "leader_skill": "design-leader",
            "assignment_id": "ASG-01",
            "plan_version": 1,
            "run_token": f"{tid}:RUN-002",
            "reserved_at": "2026-12-06T00:09:56Z",
            "dispatched_at": None,
            "worker_ref": None,
        }
        st_p.write_text(yaml.safe_dump(st_doc, sort_keys=False), encoding="utf-8")
        raw_before = st_p.read_bytes()

        env_clean = {k: v for k, v in os.environ.items() if k != "HARNESS_WORKER_CMD"}
        with mock.patch.dict(os.environ, env_clean, clear=True):
            with self.assertRaisesRegex(ValueError, "missing_worker_command_for_dispatch"):
                pmo.dispatch_reserved(task_root, REPO_ROOT, tid, isolation_driver="mock-strict", worker_cmd=None)
            self.assertEqual(st_p.read_bytes(), raw_before)

            with self.assertRaisesRegex(ValueError, "missing_worker_command_for_daemon"):
                pmo.main([
                    "daemon", "--repo-root", str(REPO_ROOT), "--task-root", str(task_root),
                    "--isolation-driver", "mock-strict", "--once",
                ])
            self.assertEqual(st_p.read_bytes(), raw_before)

        # Clear fixture's pending complete_task inbox command so RUN-002 isn't cancelled on recovery
        for f in (task_dir / "inbox").glob("*.yml"):
            f.unlink()

        worker_py = root / "ok_worker.py"
        worker_py.write_text(
            "import os, pathlib, yaml\n"
            "tr = pathlib.Path(os.environ['HARNESS_TASK_ROOT'])\n"
            "(tr / 'docs').mkdir(parents=True, exist_ok=True)\n"
            "(tr / 'docs' / 'pmo_out.md').write_text('done\\n', encoding='utf-8')\n"
            "rd = pathlib.Path(os.environ['HARNESS_RUN_CONTEXT_FILE']).parent\n"
            "(rd / 'handoff.yml').write_text(yaml.safe_dump({"
            "'schema_version': '1.0', 'task_id': os.environ['HARNESS_TASK_ID'], "
            "'request_version': 1, 'assignment_id': os.environ['HARNESS_ASSIGNMENT_ID'], "
            "'plan_version': 1, 'step_id': os.environ['HARNESS_STEP_ID'], "
            "'run_id': os.environ['HARNESS_RUN_ID'], 'member_agent': 'implementer', "
            "'submitted_at': '2026-12-06T02:02:00Z', 'claimed_status': 'completed', "
            "'summary': 'ok', 'claimed_outputs': [{'path': '90_common/devenv-ai-harness/docs/pmo_out.md', 'purpose': 'out'}], "
            "'commands_run_by_member': [], 'unresolved_issues': [], 'notes_for_leader': 'ok'"
            "}, sort_keys=False), encoding='utf-8')\n",
            encoding="utf-8",
        )
        rc_daemon = pmo.main([
            "daemon", "--repo-root", str(REPO_ROOT), "--task-root", str(task_root),
            "--isolation-driver", "mock-strict",
            "--worker-cmd", f'"{sys.executable}" "{worker_py}"',
            "--once",
        ])
        self.assertEqual(rc_daemon, 0)
        res_doc = cv.load_yaml_strict(task_dir / "runs" / "RUN-002" / "result.yml")
        self.assertEqual(res_doc["facts"]["run_status"], "passed", res_doc)
        self.assertTrue(res_doc["pre_execution_boundary"]["boundary_established"])

    def test_pmo_tick_rejects_policy_before_process_inbox(self) -> None:
        root = self._tmp_dir()
        shutil.copytree(REPO_ROOT / "tests" / "fixtures" / "pos_01_complete", root / "t")
        task_root = root / "t"
        tid = "HRN-20261206-001"
        task_dir = task_root / ".agents" / ".tasks" / tid
        inbox_dir = task_dir / "inbox"
        inbox_dir.mkdir(exist_ok=True)
        cmd_path = inbox_dir / "CMD-20261206T010000Z-pm01-999.yml"
        cmd_path.write_text(
            yaml.safe_dump({
                "schema_version": "1.0",
                "command_id": "CMD-20261206T010000Z-pm01-999",
                "task_id": tid,
                "created_at": "2026-12-06T01:00:00Z",
                "sender_role": "pm",
                "sender_id": "session-001",
                "sender_client": "antigravity",
                "lease_id": "LEASE-20261206T000000Z-pm01",
                "lease_epoch": 1,
                "action": "handover",
                "request_version": 1,
                "target_assignment_id": None,
                "target_step_id": None,
                "expected_result_set_hash": None,
                "payload_ref": None,
            }, sort_keys=False),
            encoding="utf-8",
        )
        st_bytes_before = (task_dir / "status.yml").read_bytes()
        with self.assertRaisesRegex(ValueError, "bwrap_required"):
            pmo.main([
                "tick", "--repo-root", str(REPO_ROOT), "--task-root", str(task_root),
                "--task-id", tid, "--adapter", "gcu3", "--isolation-driver", "mock-strict",
            ])
        self.assertEqual((task_dir / "status.yml").read_bytes(), st_bytes_before)
        self.assertTrue(cmd_path.is_file())

    def test_stop_gate_rejects_symlinked_runs_root(self) -> None:
        root = self._tmp_dir()
        shutil.copytree(REPO_ROOT / "tests" / "fixtures" / "pos_01_complete", root / "t")
        task_root = root / "t"
        tid = "HRN-20261206-001"
        task_dir = task_root / ".agents" / ".tasks" / tid
        outside_runs = root / "outside_runs"
        shutil.move(str(task_dir / "runs"), str(outside_runs))
        try:
            os.symlink(str(outside_runs), str(task_dir / "runs"), target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlink creation unavailable on this OS/privilege level: {exc}")

        ok_g, _, ev = sg.execute_gate3(repo_root=REPO_ROOT, task_root=task_root, task_id=tid)
        self.assertFalse(ok_g)
        self.assertEqual(ev["overall_status"], "fail")
        self.assertEqual(ev["checks"]["jev_gate"], "fail")
        codes = {f.get("code") for f in ev.get("findings", [])}
        self.assertIn("JEV_PATH_OUTSIDE_TASK_RUNS", codes)

    def test_render_board_dashboard_generates_valid_html(self) -> None:
        root = self._tmp_dir()
        out_html = root / "board.html"
        rc = rbd.main([
            "--task-root", str(REPO_ROOT / "tests" / "fixtures" / "pos_01_complete"),
            "--task-id", "HRN-20261206-001",
            "--output", str(out_html),
        ])
        self.assertEqual(rc, 0)
        txt = out_html.read_text(encoding="utf-8")
        for needle in (
            "HRN-20261206-001",
            "ASG-01",
            "absolute_rules_ref",
            "declared_plan",
            "observed_actuals",
            "plan_delayed",
            "var(--background)",
            "https://www.gstatic.com/antigravity/web/dev/tailwindcss.min.js",
        ):
            self.assertIn(needle, txt)
        self.assertNotIn(":root {", txt)


if __name__ == "__main__":
    unittest.main()
