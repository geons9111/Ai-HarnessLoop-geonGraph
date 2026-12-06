#!/usr/bin/env python3
"""Step 7 Automated Test Suite — Web Tool Acquisition (2-Stage Approval, Offline Fallback) & L3 Improvement Loop."""
from __future__ import annotations

import hashlib
import json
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

import contract_validator as cv  # noqa: E402
import l3_improve as l3  # noqa: E402
import tool_acquire as ta  # noqa: E402


def _make_readonly_writable(func, path, exc_info):
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        pass


class TestStep7ToolAcquireAndL3(unittest.TestCase):
    def _tmp_dir(self) -> pathlib.Path:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(lambda d=td: (shutil.rmtree(d.name, onerror=_make_readonly_writable), d.cleanup()))
        return pathlib.Path(td.name)

    def test_two_stage_approval_hash_egress_and_offline_continuation(self) -> None:
        """TC-HRN-035-N1..N4 & HRN-REQ-034: 2-stage gate, hash mismatch, egress block, offline continuation."""
        root = self._tmp_dir()
        fake_repo = root / "repo"
        (fake_repo / "templates").mkdir(parents=True)
        shutil.copy2(REPO_ROOT / "templates" / "tool-input.schema.json", fake_repo / "templates" / "tool-input.schema.json")
        shutil.copy2(REPO_ROOT / "templates" / "check.schema.json", fake_repo / "templates" / "check.schema.json")

        ledger = root / "ledger.yml"
        payload = b"#!/usr/bin/env python3\nprint('ok')\n"
        good_sha = "sha256:" + hashlib.sha256(payload).hexdigest()

        cand = ta.record_candidate(
            ledger, tool_id="sample_lint", version="1.0.0",
            source_url="https://example.org/tools/sample_lint.py",
            license_name="MIT", expected_sha256=good_sha,
        )
        cid = cand["candidate_id"]

        # 1. Stage 1 trial without approval -> rejected
        ok1, msg1, _ = ta.verify_candidate_in_sandbox(
            ledger, candidate_id=cid, trial_approval={"approved": False}, sandbox_dir=root / "sb",
            fetch_fn=lambda u: payload,
        )
        self.assertFalse(ok1)
        self.assertEqual(msg1, "stage1_trial_approval_required")

        # 2. Stage 2 promotion directly from discovered -> rejected
        ok_premature, msg_premature, _ = ta.promote_candidate_to_registered(
            ledger, repo_root=fake_repo, candidate_id=cid,
            pm_approval={"approved": True, "approved_by": "pm"}, regression_evidence_ref="tests/ref.py",
        )
        self.assertFalse(ok_premature)
        self.assertIn("stage1_sandbox_not_approved", msg_premature)

        # 3. Egress block (internal host URL) -> blocked with 0 downloads
        ta.record_candidate(
            ledger, tool_id="bad_host", version="1.0.0",
            source_url="https://secret.internal.kubota/leak.py", license_name="MIT", expected_sha256=good_sha,
        )
        fetch_calls = []
        ok_eg, msg_eg, _ = ta.verify_candidate_in_sandbox(
            ledger, candidate_id="CAND-bad_host-1.0.0",
            trial_approval={"approved": True, "approved_by": "user"}, sandbox_dir=root / "sb",
            fetch_fn=lambda u: (fetch_calls.append(u), payload)[1],
        )
        self.assertFalse(ok_eg)
        self.assertIn("egress_blocked", msg_eg)
        self.assertEqual(fetch_calls, [])

        # 4. SHA-256 mismatch -> sandbox_failed
        ok_sha, msg_sha, _ = ta.verify_candidate_in_sandbox(
            ledger, candidate_id=cid,
            trial_approval={"approved": True, "approved_by": "user"}, sandbox_dir=root / "sb",
            fetch_fn=lambda u: b"tampered",
        )
        self.assertFalse(ok_sha)
        self.assertIn("candidate_sha256_mismatch", msg_sha)

        # 5a. Syntax-only check WITHOUT OS isolation trial_fn MUST NOT grant isolation_verified or Stage 2 promotion
        ok_syn, msg_syn, _ = ta.verify_candidate_in_sandbox(
            ledger, candidate_id=cid,
            trial_approval={"approved": True, "approved_by": "user"}, sandbox_dir=root / "sb",
            fetch_fn=lambda u: payload, trial_fn=None,
        )
        self.assertFalse(ok_syn)
        self.assertEqual(msg_syn, "real_os_isolation_evidence_required")
        ok_syn_prom, _, _ = ta.promote_candidate_to_registered(
            ledger, repo_root=fake_repo, candidate_id=cid,
            pm_approval={"approved": True, "approved_by": "pm"}, regression_evidence_ref="tests/ref.py",
        )
        self.assertFalse(ok_syn_prom)

        # 5b. Valid Stage 1 (persisted structured OS isolation evidence bound to candidate SHA-256) -> Valid Stage 2 -> registered manifest valid!
        def _valid_isolated_trial(sb_path: pathlib.Path) -> dict:
            rep = {
                "ok": sb_path.is_file(),
                "isolation_driver": "bwrap",
                "candidate_sha256": "sha256:" + hashlib.sha256(sb_path.read_bytes()).hexdigest(),
                "network_isolated": True,
                "product_code_provided": False,
                "credentials_provided": False,
                "runner_id": "trusted-bwrap-runner-01",
                "executed_at": "2026-12-06T00:00:00Z",
            }
            ev_p = sb_path.parent / f"{sb_path.stem}.isolation.json"
            ev_p.write_text(json.dumps(rep, indent=2), encoding="utf-8")
            rep["evidence_path"] = str(ev_p)
            return rep

        ok_sb, _, _ = ta.verify_candidate_in_sandbox(
            ledger, candidate_id=cid,
            trial_approval={"approved": True, "approved_by": "user"}, sandbox_dir=root / "sb",
            fetch_fn=lambda u: payload, trial_fn=_valid_isolated_trial,
        )
        self.assertTrue(ok_sb)
        ok_reg, _, mpath = ta.promote_candidate_to_registered(
            ledger, repo_root=fake_repo, candidate_id=cid,
            pm_approval={"approved": True, "approved_by": "pm"}, regression_evidence_ref="tests/test_step7_tool_acquire_and_l3.py",
        )
        self.assertTrue(ok_reg)
        assert mpath is not None
        mdoc = cv.load_yaml_strict(mpath)
        self.assertEqual(cv.validate_tool_manifest(mdoc, repo_root=fake_repo, enforce_real_hash=True), [])

        # 6. Offline continuation keeps required local checks non-omissible
        off_ok = ta.resolve_offline_continuation(["check_team_harness"], ["check_team_harness"], optional_web_tools=["extra_web_linter"])
        self.assertTrue(off_ok["can_continue_partially"])
        off_blk = ta.resolve_offline_continuation(["missing_mandatory_tool"], ["check_team_harness"])
        self.assertFalse(off_blk["can_continue_partially"])

    def test_l3_improvement_lifecycle_rejection_hold_and_rollback(self) -> None:
        """TC-HRN-010: taxonomy classification, rejection -> waiting_human (NOT aborted), failed apply/rerun -> rollback."""
        root = self._tmp_dir()
        lessons_p = root / "lessons.yml"
        failed_res = {"facts": {"run_status": "failed", "failure_classification": "invalid_output", "scope_violation_detected": False}}

        e1 = l3.open_l3_improvement(
            lessons_p, lesson_id="LES-001", origin_task_id="HRN-20261206-401", origin_run_id="RUN-001",
            failure_evidence_ref=".agents/.tasks/HRN-20261206-401/runs/RUN-001/result.yml",
            result_doc=failed_res, improvement_hrn_task_id="HRN-20261206-499",
            previous_verified_version="1.0.0", candidate_version="1.0.1", summary="Fix parser edge case",
        )
        self.assertEqual(e1["taxonomy_class"], "invalid_output")

        # Rejection holds task without auto-abort
        out_rej = l3.process_l3_decision(lessons_p, lesson_id="LES-001", pm_decision="reject", isolation_passed=False)
        self.assertEqual(out_rej["lesson"]["status"], "held_rejected")
        self.assertEqual(out_rej["next_task_status"], "waiting_human")

        # Adopt + isolation passed, but rerun fails -> automatic rollback to 1.0.0!
        rolled_back_to = []
        out_rb = l3.process_l3_decision(
            lessons_p, lesson_id="LES-001", pm_decision="adopt", isolation_passed=True,
            new_run_id="RUN-002", apply_fn=lambda v: True, rollback_fn=lambda v: rolled_back_to.append(v), rerun_fn=lambda rid: False,
        )
        self.assertEqual(rolled_back_to, ["1.0.0"])
        self.assertEqual(out_rb["lesson"]["status"], "rolled_back")
        self.assertEqual(out_rb["lesson"]["applied_version"], "1.0.0")
        self.assertEqual(out_rb["next_task_status"], "waiting_human")

        # Adopt + isolation passed + rerun passes with new RUN-003 -> adopted_verified
        out_ok = l3.process_l3_decision(
            lessons_p, lesson_id="LES-001", pm_decision="adopt", isolation_passed=True,
            new_run_id="RUN-003", apply_fn=lambda v: True, rerun_fn=lambda rid: True,
        )
        self.assertEqual(out_ok["lesson"]["status"], "adopted_verified")
        self.assertTrue(out_ok["lesson"]["rerun_accepted_under_original_criteria"])
        self.assertEqual(out_ok["next_task_status"], "running")

        metrics = l3.generate_metrics(lessons_p, root / "metrics.json")
        self.assertEqual(metrics["adopted_verified_count"], 1)

    def test_step7_adversarial_review_regressions(self) -> None:
        """Regression suite for AGY-REV-S7-01..05."""
        root = self._tmp_dir()
        fake_repo = root / "repo"
        (fake_repo / "templates").mkdir(parents=True)
        (fake_repo / "tools" / "manifests").mkdir(parents=True)
        ledger = root / "ledger.yml"
        payload = b"#!/usr/bin/env python3\nprint('ok')\n"
        good_sha = "sha256:" + hashlib.sha256(payload).hexdigest()

        # AGY-REV-S7-04: unsafe tool_id / non-HTTPS / SSRF hosts blocked before fetch
        with self.assertRaises(ValueError):
            ta.record_candidate(ledger, tool_id="../escape", version="1.0.0", source_url="https://example.org/t.py", license_name="MIT", expected_sha256=good_sha)
        for bad_url, tid in (
            ("http://127.0.0.1:8080/t.py", "t1"),
            ("http://169.254.169.254/latest", "t2"),
            ("file:///etc/passwd", "t3"),
            ("https://localhost/t.py", "t4"),
        ):
            ta.record_candidate(ledger, tool_id=tid, version="1.0.0", source_url=bad_url, license_name="MIT", expected_sha256=good_sha)
            ok_u, _, _ = ta.verify_candidate_in_sandbox(ledger, candidate_id=f"CAND-{tid}-1.0.0", trial_approval={"approved": True, "approved_by": "pm"}, sandbox_dir=root / "sb", fetch_fn=lambda u: payload)
            self.assertFalse(ok_u, msg=bad_url)

        # AGY-REV-S7-01 & S7-05: whitespace approval rejected; trial_fn=False rejected; tampered isolation_verified fails Stage 2
        ta.record_candidate(ledger, tool_id="safe_tool", version="1.0.0", source_url="https://example.org/safe.py", license_name="MIT", expected_sha256=good_sha)
        ok_ws, _, _ = ta.verify_candidate_in_sandbox(ledger, candidate_id="CAND-safe_tool-1.0.0", trial_approval={"approved": True, "approved_by": "   "}, sandbox_dir=root / "sb", fetch_fn=lambda u: payload)
        self.assertFalse(ok_ws)
        ok_tf, msg_tf, _ = ta.verify_candidate_in_sandbox(ledger, candidate_id="CAND-safe_tool-1.0.0", trial_approval={"approved": True, "approved_by": "pm"}, sandbox_dir=root / "sb", fetch_fn=lambda u: payload, trial_fn=lambda p: False)
        self.assertFalse(ok_tf)
        self.assertEqual(msg_tf, "invalid_or_unverified_isolation_evidence")
        def _ok_persisted_trial(p: pathlib.Path) -> dict:
            rep = {
                "ok": True,
                "isolation_driver": "bwrap",
                "candidate_sha256": good_sha,
                "network_isolated": True,
                "product_code_provided": False,
                "credentials_provided": False,
                "runner_id": "trusted-bwrap-runner-02",
                "executed_at": "2026-12-06T00:00:00Z",
            }
            ev_p = p.parent / "safe_tool.isolation.json"
            ev_p.write_text(json.dumps(rep), encoding="utf-8")
            rep["evidence_path"] = str(ev_p)
            return rep

        ok_ok, _, _ = ta.verify_candidate_in_sandbox(
            ledger,
            candidate_id="CAND-safe_tool-1.0.0",
            trial_approval={"approved": True, "approved_by": "pm"},
            sandbox_dir=root / "sb",
            fetch_fn=lambda u: payload,
            trial_fn=_ok_persisted_trial,
        )
        self.assertTrue(ok_ok)
        # Mutate ledger isolation_verified=False -> promote MUST reject
        ld = ta.load_ledger(ledger)
        ld["candidates"]["CAND-safe_tool-1.0.0"]["sandbox_evidence"]["isolation_verified"] = False
        ta.save_ledger(ledger, ld)
        ok_prom, msg_prom, _ = ta.promote_candidate_to_registered(ledger, repo_root=fake_repo, candidate_id="CAND-safe_tool-1.0.0", pm_approval={"approved": True, "approved_by": "pm"}, regression_evidence_ref="tests/ref.py")
        self.assertFalse(ok_prom)
        self.assertIn("isolation_evidence", msg_prom)

        # AGY-REV-S7-03: --offline-check MUST reject revoked / non-registered manifest
        (fake_repo / "tools" / "manifests" / "revoked_tool.manifest.yml").write_text(
            yaml.safe_dump({"schema_version": "1.0", "tool_id": "revoked_tool", "approval": {"status": "revoked", "operational_registration_approval": {"approved": False}}}),
            encoding="utf-8",
        )
        self.assertNotIn("revoked_tool", ta.list_registered_tool_ids(fake_repo))

        # AGY-REV-S7-02 & S7-05: apply_fn / rerun_fn exception triggers rollback + prevents reusing failed RUN-002
        lessons_p = root / "lessons2.yml"
        failed_res = {"facts": {"run_status": "failed", "failure_classification": "env_error", "scope_violation_detected": False}}
        l3.open_l3_improvement(
            lessons_p, lesson_id="LES-002", origin_task_id="HRN-20261206-402", origin_run_id="RUN-001",
            failure_evidence_ref=".agents/.tasks/HRN-20261206-402/runs/RUN-001/result.yml",
            result_doc=failed_res, improvement_hrn_task_id="HRN-20261206-498",
            previous_verified_version="1.0.0", candidate_version="1.0.1", summary="exc test",
        )
        rb_calls = []
        out_exc = l3.process_l3_decision(
            lessons_p, lesson_id="LES-002", pm_decision="adopt", isolation_passed=True, new_run_id="RUN-002",
            apply_fn=lambda v: True, rollback_fn=lambda v: rb_calls.append(v),
            rerun_fn=lambda r: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        self.assertEqual(rb_calls, ["1.0.0"])
        self.assertEqual(out_exc["lesson"]["status"], "rolled_back")
        # Reusing failed RUN-002 MUST be refused
        with self.assertRaises(ValueError):
            l3.process_l3_decision(lessons_p, lesson_id="LES-002", pm_decision="adopt", isolation_passed=True, new_run_id="RUN-002")


if __name__ == "__main__":
    unittest.main()
