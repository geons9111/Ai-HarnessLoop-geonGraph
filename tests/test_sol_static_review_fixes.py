#!/usr/bin/env python3
"""Regression tests for all code & policy findings from Sol's file-by-file static review."""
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

        # Mid-setup failure cleanup & cleanup error recording in run_bounded_step
        setup_task_root = root / "pos_setup"
        shutil.copytree(REPO_ROOT / "tests" / "fixtures" / "pos_01_complete", setup_task_root)
        # Existing file conflicts with directory scope 'conflict_file/**' after valid 'pre_ok/item'
        (setup_task_root / "conflict_file").write_text("not a dir", encoding="utf-8")
        tid = "HRN-20261206-001"
        plan_p = setup_task_root / ".agents" / ".tasks" / tid / "assignments" / "ASG-01" / "task-plan.yml"
        pdoc = cv.load_yaml_strict(plan_p)
        pdoc["steps"][0]["write_scope"] = ["90_common/devenv-ai-harness/pre_ok/item", "90_common/devenv-ai-harness/conflict_file/**"]
        pdoc["steps"][0]["expected_artifacts"] = ["90_common/devenv-ai-harness/pre_ok/item"]
        plan_p.write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")
        req_p = setup_task_root / ".agents" / ".tasks" / tid / "task-request.yml"
        rdoc = cv.load_yaml_strict(req_p)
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

        # Cleanup OSError during post-worker cleanup MUST be recorded in violations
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

        # 1. Dead PID lock MUST be reclaimed cleanly
        lock_p.write_text("pid=99999999 ts=2020-01-01T00:00:00Z\n", encoding="utf-8")
        with pmo.pmo_lock(tdir, timeout_sec=0.5):
            content = lock_p.read_text(encoding="utf-8")
            self.assertIn(f"pid={os.getpid()}", content)
        self.assertFalse(lock_p.exists())

        # 2. Live PID lock MUST NOT be reclaimed
        lock_p.write_text(f"pid={os.getpid()} ts=2026-12-06T00:00:00Z\n", encoding="utf-8")
        with self.assertRaises(TimeoutError):
            with pmo.pmo_lock(tdir, timeout_sec=0.05):
                pass
        lock_p.unlink()

        # 3. _resolve_isolation_driver enforces adapter runtime policy strictly
        self.assertEqual(pmo._resolve_isolation_driver(REPO_ROOT, "auto", adapter_id="gcu3"), "bwrap")
        self.assertEqual(pmo._resolve_isolation_driver(REPO_ROOT, "auto", adapter_id="linux-vm"), "bwrap")
        self.assertEqual(pmo._resolve_isolation_driver(REPO_ROOT, "auto", adapter_id="windows"), "mock-strict")
        with self.assertRaises(ValueError):
            pmo._resolve_isolation_driver(REPO_ROOT, "mock-strict", adapter_id="gcu3")
        with self.assertRaises(FileNotFoundError):
            pmo._resolve_isolation_driver(REPO_ROOT, "auto", adapter_id="missing_adapter_xyz")

        # 4. Concurrent multi-process stale lock reclaim preserves mutual exclusion (max_concurrent == 1)
        lock_p.write_text("pid=99999999 token=deadtoken ts=2020-01-01T00:00:00Z\n", encoding="utf-8")
        events_file = root / "concurrent_cs.log"
        worker_script = root / "concurrent_worker.py"
        worker_script.write_text(
            "import pathlib, sys, time\n"
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
            "import pmo\n"
            "tdir = pathlib.Path(sys.argv[1])\n"
            "logp = pathlib.Path(sys.argv[2])\n"
            "wid = sys.argv[3]\n"
            "with pmo.pmo_lock(tdir, timeout_sec=10.0, stale_after_sec=300.0):\n"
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

        # Referenced JEV path outside task/runs MUST be rejected with JEV_PATH_OUTSIDE_TASK_RUNS
        jdg_p = pos1 / ".agents" / ".tasks" / "HRN-20261206-001" / "judgment.yml"
        j_outside = pos1 / "outside.jev.yml"
        j_outside.write_text(yaml.safe_dump({"schema_version": "1.0"}), encoding="utf-8")
        jdg_doc = cv.load_yaml_strict(jdg_p)
        jdg_doc["jev_records"] = ["outside.jev.yml"]
        jdg_p.write_text(yaml.safe_dump(jdg_doc, sort_keys=False), encoding="utf-8")
        ok_out, _, ev_out = sg.execute_gate3(repo_root=REPO_ROOT, task_root=pos1, task_id="HRN-20261206-001")
        self.assertFalse(ok_out)
        self.assertTrue(any(f["code"] == "JEV_PATH_OUTSIDE_TASK_RUNS" for f in ev_out["findings"]))

        # JEV record in task/runs with wrong task_id / run_id attribution MUST fail with JEV_ATTRIBUTION_MISMATCH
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
        jdg_doc["jev_records"] = [bad_jev_rel]
        jdg_p.write_text(yaml.safe_dump(jdg_doc, sort_keys=False), encoding="utf-8")
        ok_attr, _, ev_attr = sg.execute_gate3(repo_root=REPO_ROOT, task_root=pos1, task_id="HRN-20261206-001")
        self.assertFalse(ok_attr)
        self.assertTrue(any(f["code"] == "JEV_ATTRIBUTION_MISMATCH" for f in ev_attr["findings"]), ev_attr["findings"])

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

    def test_11_tool_acquire_rejects_boolean_wrong_sha_and_non_os_driver(self) -> None:
        root = self._tmp_dir()
        ledger = root / "ledger.yml"
        payload = b"#!/usr/bin/env python3\nprint('ok')\n"
        good_sha = "sha256:" + hashlib.sha256(payload).hexdigest()
        ta.record_candidate(
            ledger, tool_id="strict_tool", version="1.0.0",
            source_url="https://example.org/strict.py", license_name="MIT", expected_sha256=good_sha,
        )
        cid = "CAND-strict_tool-1.0.0"
        bad_trials = (
            lambda p: True,
            lambda p: {"ok": True, "isolation_driver": "bwrap", "candidate_sha256": "sha256:" + ("0" * 64), "network_isolated": True, "product_code_provided": False, "credentials_provided": False},
            lambda p: {"ok": True, "isolation_driver": "ast_only", "candidate_sha256": good_sha, "network_isolated": True, "product_code_provided": False, "credentials_provided": False},
        )
        for fn in bad_trials:
            ok_sb, reason, cand = ta.verify_candidate_in_sandbox(
                ledger, candidate_id=cid, trial_approval={"approved": True, "approved_by": "user"},
                sandbox_dir=root / "sb", fetch_fn=lambda u: payload, trial_fn=fn,
            )
            self.assertFalse(ok_sb)
            self.assertEqual(reason, "invalid_or_unverified_isolation_evidence")
            self.assertFalse(cand["sandbox_evidence"]["isolation_verified"])

    def test_jev_egress_blocks_bare_apikey_and_mocked_typesafe_transport(self) -> None:
        root = self._tmp_dir()
        # 1. Bare apikey_ token must be blocked before any external transport call
        blk = eg.inspect_outbound_payload({"raw": "apikey_1234567890abcdef1234567890"})
        self.assertFalse(blk["allowed"])
        self.assertEqual(blk["status"], "blocked_sensitive")

        # 2. Live TypeSafe transport cleanly maps Choice response into contract-valid jev.yml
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


if __name__ == "__main__":
    unittest.main()
