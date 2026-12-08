#!/usr/bin/env python3
"""Step 6 Automated Test Suite — Unified Checkers (5.3-5.5), Gate 3/4, JEV Hierarchy, Egress Guard, Skills & PM Rules."""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_team_harness as cth  # noqa: E402
import contract_validator as cv  # noqa: E402
import egress_guard as eg  # noqa: E402
import jev_eval as jev  # noqa: E402
import stop_gate as sg  # noqa: E402


def _load_gate4_module():
    p = REPO_ROOT / ".githooks" / "pre-commit"
    spec = importlib.util.spec_from_loader("gate4_pre_commit", importlib.machinery.SourceFileLoader("gate4_pre_commit", str(p)))
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _make_readonly_writable(func, path, exc_info):
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        pass


class TestStep6CheckersGatesJevAndPm(unittest.TestCase):
    def test_all_registered_tools_selftest_and_schema_compliance(self) -> None:
        """All 7 tools pass --selftest matching check.schema.json, and check_team_harness validates all 8 skills."""
        schema = json.loads((REPO_ROOT / "templates" / "check.schema.json").read_text(encoding="utf-8"))
        rc_cth, diag = cth.run_diagnostics(REPO_ROOT, selftest_mode=True)
        self.assertEqual(rc_cth, 0, msg=diag)
        self.assertEqual(cv.validate_check_output(diag, schema), [])

        for script_name in ("plan_check.py", "result_facts.py", "direction_facts.py", "trace_check.py", "status_report.py"):
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / script_name), "--selftest", "--repo-root", str(REPO_ROOT)],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, msg=f"{script_name} failed: {proc.stderr}")
            obj = json.loads(proc.stdout)
            self.assertEqual(cv.validate_check_output(obj, schema), [], msg=script_name)
            self.assertEqual(obj["task_id"], cv.SELFTEST_SENTINEL_TASK_ID)
            self.assertFalse(obj["required"])

    def test_plan_check_operational_detects_dag_cycle_and_judgment_model_misuse(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(lambda d=td: (shutil.rmtree(d.name, onerror=_make_readonly_writable), d.cleanup()))
        root = pathlib.Path(td.name)
        tid = "HRN-20261206-301"
        tdir = root / ".agents" / ".tasks" / tid
        (tdir / "assignments" / "ASG-01").mkdir(parents=True)
        req = {
            "schema_version": "1.0", "task_id": tid, "request_version": 1,
            "created_at": "2026-12-06T03:00:00Z", "updated_at": "2026-12-06T03:00:00Z",
            "lease_id": "LEASE-20261206T030000Z-pm01", "lease_epoch": 1,
            "target_git_root": "90_common/devenv-ai-harness", "target_repo_kind": "harness_submodule",
            "purpose": "test", "read_scope": ["90_common/devenv-ai-harness/**"],
            "write_scope": ["90_common/devenv-ai-harness/docs/**"],
            "acceptance": ["ok"], "prohibited": ["no product"], "priority": "normal",
            "budget": {"max_wall_minutes": 60, "max_runs_total": 4, "max_external_calls": 0},
            "required_approvals": [],
            "assignments": [{"assignment_id": "ASG-01", "skill_name": "plan-review", "objective": "test", "required": True, "depends_on": [], "write_scope": ["90_common/devenv-ai-harness/docs/**"], "budget": {"max_runs": 4}}],
            "answers": [],
        }
        (tdir / "task-request.yml").write_text(yaml.safe_dump(req, sort_keys=False), encoding="utf-8")
        bad_plan = {
            "schema_version": "1.0", "task_id": tid, "request_version": 1, "assignment_id": "ASG-01", "plan_version": 1,
            "limits": {"max_runs": 4},
            "steps": [
                {"step_id": "STEP-01", "member_agent": "implementer", "model": "mai-code-2", "depends_on": ["STEP-02"], "write_scope": ["90_common/devenv-ai-harness/docs/**"], "requires_tools": [{"tool_id": "plan_check", "version_pin": "1.0.0"}]},
                {"step_id": "STEP-02", "member_agent": "tester", "model": "gpt-5", "depends_on": ["STEP-01"], "write_scope": ["90_common/devenv-ai-harness/docs/**"], "requires_tools": []},
            ],
        }
        (tdir / "assignments" / "ASG-01" / "task-plan.yml").write_text(yaml.safe_dump(bad_plan, sort_keys=False), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "plan_check.py"), "--operational", "--repo-root", str(REPO_ROOT), "--task-root", str(root), "--task-id", tid, "--assignment-id", "ASG-01"],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 1)
        out = json.loads(proc.stdout)
        codes = {f["code"] for f in out["findings"]}
        self.assertIn("TASK_PLAN_CONTRACT_ERROR", codes)
        self.assertIn("STEP_DEPENDENCY_CYCLE", codes)

    def test_gate3_stop_gate_and_gate4_pre_commit(self) -> None:
        pos1 = REPO_ROOT / "tests" / "fixtures" / "pos_01_complete"
        td = tempfile.TemporaryDirectory()
        self.addCleanup(lambda d=td: (shutil.rmtree(d.name, onerror=_make_readonly_writable), d.cleanup()))
        copy_root = pathlib.Path(td.name) / "pos1"
        shutil.copytree(pos1, copy_root)
        ok, msg, ev_doc = sg.execute_gate3(repo_root=REPO_ROOT, task_root=copy_root, task_id="HRN-20261206-001")
        self.assertTrue(ok, msg)
        self.assertEqual(ev_doc["overall_status"], "pass")

        # Gate 4 blocks product files staged under a custom product adapter & allows them under default generic adapter
        g4 = _load_gate4_module()
        adp_repo = pathlib.Path(td.name) / "adp_repo"
        for sub in ("README.md", "docs", "templates", "tools", "skills", "config", "adapters", "scripts"):
            src = REPO_ROOT / sub
            dst = adp_repo / sub
            if src.is_dir():
                shutil.copytree(src, dst)
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        cust_dir = adp_repo / "adapters" / "sample_product"
        cust_dir.mkdir(parents=True, exist_ok=True)
        (cust_dir / "adapter.yml").write_text(
            yaml.safe_dump({
                "schema_version": "1.0",
                "adapter_id": "sample_product",
                "display_name": "Sample Product",
                "harness_rel": "90_common/devenv-ai-harness",
                "forbidden_product_prefixes": ["80_product/"],
            }, sort_keys=False),
            encoding="utf-8",
        )
        ok_clean, reasons_clean = g4.verify_gate4_commit(
            adp_repo, staged_files=["90_common/devenv-ai-harness/docs/tool-index.md"], adapter_id="sample_product"
        )
        self.assertTrue(ok_clean, reasons_clean)
        ok_bad, reasons_bad = g4.verify_gate4_commit(adp_repo, staged_files=["80_product/forbidden.c"], adapter_id="sample_product")
        self.assertFalse(ok_bad)
        self.assertTrue(any("gate4_forbidden_product_path_staged" in r for r in reasons_bad))
        ok_def, reasons_def = g4.verify_gate4_commit(REPO_ROOT, staged_files=["80_product/forbidden.c"], adapter_id="default")
        self.assertTrue(ok_def, reasons_def)

    def test_jev_hierarchy_egress_guard_fail_closed_and_below_threshold(self) -> None:
        """TC-HRN-028..032: egress guard blocks secrets/product/PM text (0 calls), MAI 3-vote ensemble, below_threshold -> null."""
        td = tempfile.TemporaryDirectory()
        self.addCleanup(lambda d=td: (shutil.rmtree(d.name, onerror=_make_readonly_writable), d.cleanup()))
        root = pathlib.Path(td.name)

        # 1. Egress blocked by secret token -> 0 external transport invocations!
        calls = []

        def _spy_transport(method: str, req: dict) -> dict:
            calls.append(method)
            return {"candidate": "accept"}

        j_blk, _, n_blk = jev.evaluate_judgment(
            repo_root=REPO_ROOT, task_root=root, task_id="HRN-20261206-302", request_version=1,
            assignment_id="ASG-01", run_id="RUN-001", trial_id="TRIAL-01",
            question_type="result_classification", candidate_values=["accept", "retry", "escalate"],
            fact_input_refs=[], payload_for_model={"api_key": "super_secret_token_12345"}, transport_fn=_spy_transport,
        )
        self.assertEqual(n_blk, 0)
        self.assertEqual(calls, [])
        self.assertEqual(j_blk["route_status"], "blocked_egress")
        self.assertTrue(j_blk["model_judgment_held"])
        self.assertIsNone(j_blk["selected_value"])

        # 2. Clean payload with default policy (Jev & Decision unapproved -> MAI Code 2 3-vote unanimous)
        j_ok, _, n_ok = jev.evaluate_judgment(
            repo_root=REPO_ROOT, task_root=root, task_id="HRN-20261206-302", request_version=1,
            assignment_id="ASG-01", run_id="RUN-001", trial_id="TRIAL-02",
            question_type="result_classification", candidate_values=["accept", "retry", "escalate"],
            fact_input_refs=[], payload_for_model={"checks": "all_pass"}, transport_fn=_spy_transport,
        )
        self.assertEqual(n_ok, 3)
        self.assertEqual(j_ok["method"], "ensemble")
        self.assertEqual(j_ok["route_status"], "ok")
        self.assertFalse(j_ok["calibrated"])
        self.assertEqual(j_ok["vote_agreement"], {"matched_votes": 3, "total_votes": 3, "agreement_ratio": 1.0})
        self.assertEqual(j_ok["selected_value"], "accept")

        # 3. MAI split vote (2/3) -> below_threshold with selected_value: null
        vote_seq = iter(["accept", "retry", "accept"])
        j_split, _, n_split = jev.evaluate_judgment(
            repo_root=REPO_ROOT, task_root=root, task_id="HRN-20261206-302", request_version=1,
            assignment_id="ASG-01", run_id="RUN-001", trial_id="TRIAL-03",
            question_type="result_classification", candidate_values=["accept", "retry", "escalate"],
            fact_input_refs=[], payload_for_model={"checks": "ambiguous"},
            transport_fn=lambda m, r: {"candidate": next(vote_seq)},
        )
        self.assertEqual(n_split, 3)
        self.assertEqual(j_split["route_status"], "below_threshold")
        self.assertIsNone(j_split["selected_value"])
        self.assertEqual(j_split["top_candidate_hint"], "accept")

        # 4. Egress guard direct None / guard error fail-closed
        eg_none = eg.inspect_outbound_payload(None)
        self.assertFalse(eg_none["allowed"])
        self.assertEqual(eg_none["status"], "blocked_guard_error")

    def test_step6_adversarial_review_regressions(self) -> None:
        """Regression suite for AGY-REV-S6-01..05."""
        td = tempfile.TemporaryDirectory()
        self.addCleanup(lambda d=td: (shutil.rmtree(d.name, onerror=_make_readonly_writable), d.cleanup()))
        root = pathlib.Path(td.name)

        # AGY-REV-S6-01: egress_guard blocks #include, Bearer token, and nested pm_free_text with 0 calls
        for bad_payload in (
            {"snippet": "#include <foo.h>"},
            {"snippet": "  #include \"secret.h\""},
            {"headers": "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abc.def"},
            {"facts": {"nested": {"pm_free_text": "please approve"}}},
        ):
            res = eg.inspect_outbound_payload(bad_payload)
            self.assertFalse(res["allowed"], msg=bad_payload)
            self.assertEqual(res["status"], "blocked_sensitive", msg=bad_payload)

        # AGY-REV-S6-02: stop_gate.py fails closed on hash mismatch, pending_rerun, failed run_status, missing ASG-02 plan
        pos1 = REPO_ROOT / "tests" / "fixtures" / "pos_01_complete"
        for case_name in ("hash_mismatch", "pending_rerun", "failed_result", "missing_asg02"):
            cdir = root / case_name
            shutil.copytree(pos1, cdir)
            tdir = cdir / ".agents" / ".tasks" / "HRN-20261206-001"
            st = cv.load_yaml_strict(tdir / "status.yml")
            if case_name == "hash_mismatch":
                st["current_result_set"]["result_set_hash"] = "sha256:" + "a" * 64
                (tdir / "status.yml").write_text(yaml.safe_dump(st, sort_keys=False), encoding="utf-8")
            elif case_name == "pending_rerun":
                st["current_result_set"]["required_runs"][0]["run_status"] = "pending_rerun"
                st["current_result_set"]["required_runs"][0]["facts_verified"] = False
                st["current_result_set"]["result_set_hash"] = None
                (tdir / "status.yml").write_text(yaml.safe_dump(st, sort_keys=False), encoding="utf-8")
            elif case_name == "failed_result":
                res = cv.load_yaml_strict(tdir / "runs" / "RUN-001" / "result.yml")
                res["facts"]["run_status"] = "failed"
                res["facts"]["facts_verified"] = False
                res["facts"]["failure_classification"] = "env_error"
                (tdir / "runs" / "RUN-001" / "result.yml").write_text(yaml.safe_dump(res, sort_keys=False), encoding="utf-8")
                new_sha = cv.file_raw_sha256(tdir / "runs" / "RUN-001" / "result.yml")
                st["current_result_set"]["required_runs"][0]["result_sha256"] = new_sha
                st["current_result_set"]["result_set_hash"] = cv.compute_result_set_hash(st["current_result_set"]["required_runs"])
                (tdir / "status.yml").write_text(yaml.safe_dump(st, sort_keys=False), encoding="utf-8")
            elif case_name == "missing_asg02":
                req = cv.load_yaml_strict(tdir / "task-request.yml")
                req["assignments"].append({"assignment_id": "ASG-02", "skill_name": "trace-check", "objective": "missing", "required": True})
                (tdir / "task-request.yml").write_text(yaml.safe_dump(req, sort_keys=False), encoding="utf-8")
            ok_g3, _, ev_g3 = sg.execute_gate3(repo_root=REPO_ROOT, task_root=cdir, task_id="HRN-20261206-001")
            self.assertFalse(ok_g3, msg=case_name)
            self.assertEqual(ev_g3["overall_status"], "fail", msg=case_name)

        # AGY-REV-S6-03 & S6-04: trace_check & direction_facts reject bad gate3 link, SYS.2 leak, & req_version mismatch
        bad_dir = root / "trace_dir"
        shutil.copytree(pos1, bad_dir)
        tdir2 = bad_dir / ".agents" / ".tasks" / "HRN-20261206-001"
        rep = cv.load_yaml_strict(tdir2 / "task-report.yml")
        rep["gate3_evidence_id"] = "GATE3-NONEXISTENT"
        rep["summary"] = "Traces to SYS.2"
        (tdir2 / "task-report.yml").write_text(yaml.safe_dump(rep, sort_keys=False), encoding="utf-8")
        p_tc = subprocess.run([sys.executable, str(SCRIPTS_DIR / "trace_check.py"), "--operational", "--repo-root", str(REPO_ROOT), "--task-root", str(bad_dir), "--task-id", "HRN-20261206-001", "--assignment-id", "ASG-01"], capture_output=True, text=True)
        self.assertEqual(p_tc.returncode, 1)
        p_df = subprocess.run([sys.executable, str(SCRIPTS_DIR / "direction_facts.py"), "--operational", "--repo-root", str(REPO_ROOT), "--task-root", str(bad_dir), "--task-id", "HRN-20261206-001", "--request-version", "99", "--assignment-id", "ASG-01"], capture_output=True, text=True)
        self.assertEqual(p_df.returncode, 1)

        # AGY-REV-S6-05: MAI Code 2 space variant caught by validate_task_plan
        errs_m = cv.validate_task_plan({
            "schema_version": "1.0", "task_id": "HRN-20261206-001", "request_version": 1, "assignment_id": "ASG-01", "plan_version": 1,
            "limits": {"max_runs": 4},
            "steps": [{"step_id": "STEP-01", "member_agent": "implementer", "model": "MAI Code 2"}],
        })
        self.assertTrue(any("judgment-only model" in e for e in errs_m), msg=errs_m)


if __name__ == "__main__":
    unittest.main()
