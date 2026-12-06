#!/usr/bin/env python3
"""Regression tests for all code & policy findings from Sol's file-by-file static review."""
from __future__ import annotations

import os
import pathlib
import shutil
import stat
import sys
import tempfile
import unittest

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import adapter_loader as al  # noqa: E402
import boundary_runner as br  # noqa: E402
import contract_validator as cv  # noqa: E402
import harness  # noqa: E402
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

        cmd, precreated = br._build_bwrap_bind_args(task_root, run_dir, ctx_path, [new_file_scope])
        self.assertIn(target_file, precreated)
        self.assertTrue(target_file.is_file())

        bind_pairs = [(cmd[i + 1], cmd[i + 2]) for i, tok in enumerate(cmd) if tok == "--bind"]
        bound_targets = [dst for _, dst in bind_pairs]
        self.assertIn(str(target_file), bound_targets)
        self.assertNotIn(str(target_file.parent), bound_targets)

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

        # 3. _resolve_isolation_driver reflects adapter runtime policy
        self.assertEqual(pmo._resolve_isolation_driver(REPO_ROOT, "auto", adapter_id="gcu3"), "bwrap")
        self.assertEqual(pmo._resolve_isolation_driver(REPO_ROOT, "auto", adapter_id="linux-vm"), "bwrap")
        self.assertEqual(pmo._resolve_isolation_driver(REPO_ROOT, "auto", adapter_id="windows"), "mock-strict")
        self.assertEqual(pmo._resolve_isolation_driver(REPO_ROOT, "mock-strict", adapter_id="gcu3"), "mock-strict")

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


if __name__ == "__main__":
    unittest.main()
