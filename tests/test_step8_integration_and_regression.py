#!/usr/bin/env python3
"""Step 8 Integration & Legacy §10 Regression Suite (9.3–9.5, C10 Doxygen Exclusion)."""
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
HOOKS_DIR = REPO_ROOT / "hooks"
for p in (SCRIPTS_DIR, HOOKS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import boundary_runner as br  # noqa: E402
cde = None
for _adp_chk in sorted((REPO_ROOT / "adapters").glob("*/check_doxygen_exclusion.py")):
    _spec = importlib.util.spec_from_file_location("check_doxygen_exclusion", str(_adp_chk))
    if _spec and _spec.loader:
        _mod = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        cde = _mod
        break
import check_team_harness as cth  # noqa: E402
import contract_validator as cv  # noqa: E402
import jev_eval as jev  # noqa: E402
import l3_improve as l3  # noqa: E402
import plan_template as pt  # noqa: E402
import pmo  # noqa: E402
import pre_tool_use as hook  # noqa: E402
import stop_gate as sg  # noqa: E402


def _make_readonly_writable(func, path, exc_info):
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        pass


class TestStep8IntegrationAndRegression(unittest.TestCase):
    def _tmp_dir(self) -> pathlib.Path:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(lambda d=td: (shutil.rmtree(d.name, onerror=_make_readonly_writable), d.cleanup()))
        return pathlib.Path(td.name)

    def test_legacy_section10_all_8_inherited_capabilities_regression(self) -> None:
        """9.3 RG: Verify every inherited capability row in 00_作成目録 §10 end-to-end."""
        root = self._tmp_dir()
        tid = "HRN-20261206-501"
        tdir = root / ".agents" / ".tasks" / tid
        (tdir).mkdir(parents=True)
        (root / "docs").mkdir(parents=True)

        # 1. task-start (.agents/.tasks/<task_id>/task-request.yml + init_task)
        req_doc = {
            "schema_version": "1.0", "task_id": tid, "request_version": 1,
            "created_at": "2026-12-06T05:00:00Z", "updated_at": "2026-12-06T05:00:00Z",
            "lease_id": "LEASE-20261206T050000Z-pm01", "lease_epoch": 1,
            "target_git_root": "90_common/devenv-ai-harness", "target_repo_kind": "harness_submodule",
            "purpose": "Step 8 legacy §10 RG full regression",
            "read_scope": ["90_common/devenv-ai-harness/**"],
            "write_scope": ["90_common/devenv-ai-harness/docs/**"],
            "acceptance": ["All 9.3 legacy checks pass"],
            "prohibited": ["No product edits"], "priority": "normal",
            "budget": {"max_wall_minutes": 120, "max_runs_total": 8, "max_external_calls": 3},
            "required_approvals": [],
            "assignments": [{
                "assignment_id": "ASG-01", "skill_name": "contract-check", "objective": "RG end-to-end",
                "required": True, "depends_on": [], "write_scope": ["90_common/devenv-ai-harness/docs/**"],
                "budget": {"max_wall_minutes": 60, "max_runs": 4},
            }],
            "answers": [],
        }
        (tdir / "task-request.yml").write_text(yaml.safe_dump(req_doc, sort_keys=False), encoding="utf-8")
        pmo.init_task(root, tid, lease_id="LEASE-20261206T050000Z-pm01", holder_client="antigravity", holder_session_id="session-001")

        # 2. Plan & dispatch via PMO -> Gate 1 + Gate 2 + JEV + Gate 3 -> PM judgment -> complete!
        pp = pt.write_plan_scaffold(root, tid, "ASG-01", plan_version=1)
        pdoc = cv.load_yaml_strict(pp)
        pdoc["leader_skill"] = "contract-check"
        pdoc["steps"][0]["verification"]["checks"] = []
        pdoc["steps"][0]["expected_artifacts"] = ["90_common/devenv-ai-harness/docs/rg_doc.md"]
        pp.write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")

        for cid, act in (("CMD-20261206T050100Z-ldr-1", "submit_plan"), ("CMD-20261206T050101Z-ldr-2", "run_step")):
            c = {
                "schema_version": "1.0", "command_id": cid, "task_id": tid, "created_at": "2026-12-06T05:01:00Z",
                "sender_role": "skill_leader", "sender_id": "ldr", "sender_client": None,
                "lease_id": None, "lease_epoch": None, "action": act, "request_version": 1,
                "target_assignment_id": "ASG-01", "target_step_id": "STEP-01" if act == "run_step" else None,
                "expected_result_set_hash": None, "payload_ref": None,
            }
            (tdir / "inbox" / f"{cid}.yml").write_text(yaml.safe_dump(c, sort_keys=False), encoding="utf-8")
        pmo.process_inbox(root, REPO_ROOT, tid)

        # Verify auxiliary hook denies out-of-scope write (PreToolUse inherited check)
        self.assertEqual(hook.evaluate_pre_tool_use({"role": "member", "operation": "write", "target_path": "80_product/bad.c", "write_scope": ["docs/**"]})["decision"], "deny")

        worker = root / "_rg_worker.py"
        worker.write_text(
            f"""import os, pathlib, yaml
r = pathlib.Path(os.environ['HARNESS_TASK_ROOT'])
(r / 'docs' / 'rg_doc.md').write_text('# RG OK\\n', encoding='utf-8')
hf = r / '.agents/.tasks' / os.environ['HARNESS_TASK_ID'] / 'runs' / os.environ['HARNESS_RUN_ID'] / 'handoff.yml'
hf.write_text(yaml.safe_dump({{'schema_version':'1.0','task_id':os.environ['HARNESS_TASK_ID'],'request_version':1,'assignment_id':'ASG-01','plan_version':1,'step_id':'STEP-01','run_id':os.environ['HARNESS_RUN_ID'],'member_agent':'implementer','submitted_at':'2026-12-06T05:02:00Z','claimed_status':'completed','summary':'rg','claimed_outputs':[{{'path':'90_common/devenv-ai-harness/docs/rg_doc.md','purpose':'rg'}}],'commands_run_by_member':[],'unresolved_issues':[],'notes_for_leader':'rg'}}, sort_keys=False), encoding='utf-8')
""",
            encoding="utf-8",
        )
        disp = pmo.dispatch_reserved(root, REPO_ROOT, tid, isolation_driver="mock-strict", worker_cmd=f'"{sys.executable}" "{worker}"')
        self.assertEqual(disp[0]["run_status"], "passed")

        # JEV evaluation + Gate 3 (stop_gate.py)
        jdoc, jpath, _ = jev.evaluate_judgment(
            repo_root=REPO_ROOT, task_root=root, task_id=tid, request_version=1, assignment_id="ASG-01", run_id="RUN-001",
            trial_id="TRIAL-01", question_type="result_classification", candidate_values=["accept", "retry", "escalate"],
            fact_input_refs=[f".agents/.tasks/{tid}/runs/RUN-001/checks/scope_and_lint.check.json"],
            payload_for_model={"scope_and_lint": "pass"}, transport_fn=lambda m, p: {"candidate": "accept"},
        )
        self.assertEqual(jdoc["route_status"], "ok")

        st1 = cv.load_yaml_strict(tdir / "status.yml")
        rs_hash = st1["current_result_set"]["result_set_hash"]
        self.assertIsNotNone(rs_hash)
        g3_cmd = {
            "schema_version": "1.0", "command_id": "CMD-20261206T050300Z-pm01-3", "task_id": tid,
            "created_at": "2026-12-06T05:03:00Z", "sender_role": "pm", "sender_id": "session-001",
            "sender_client": "antigravity", "lease_id": "LEASE-20261206T050000Z-pm01", "lease_epoch": 1,
            "action": "execute_gate3", "request_version": 1, "target_assignment_id": None,
            "target_step_id": None, "expected_result_set_hash": rs_hash, "payload_ref": None,
        }
        (tdir / "inbox" / "CMD-20261206T050300Z-pm01-3.yml").write_text(yaml.safe_dump(g3_cmd, sort_keys=False), encoding="utf-8")
        pmo.process_inbox(root, REPO_ROOT, tid)
        st2 = cv.load_yaml_strict(tdir / "status.yml")
        ev_id = st2["gate3_latest"]["evidence_id"]

        # PM judgment + task-report + request_complete -> completed
        res_sha = cv.file_raw_sha256(tdir / "runs" / "RUN-001" / "result.yml")
        (tdir / "judgment.yml").write_text(yaml.safe_dump({
            "schema_version": "1.0", "decision_id": "DEC-20261206-501", "task_id": tid, "request_version": 1,
            "result_set_hash": rs_hash, "gate3_evidence_id": ev_id,
            "lease_id": "LEASE-20261206T050000Z-pm01", "lease_epoch": 1,
            "sender_id": "session-001", "sender_client": "antigravity", "decided_at": "2026-12-06T05:04:00Z",
            "decision": "complete", "rationale": "All checks & Gate3 pass", "alternative_trials": [],
            "improvement_decision": {"hrn_improvement_task_id": None, "source_failure_evidence_ref": None, "applied_version": None, "adoption": None, "rerun_required_with_new_run_id": False},
        }, sort_keys=False), encoding="utf-8")
        (tdir / "task-report.yml").write_text(yaml.safe_dump({
            "schema_version": "1.0", "task_id": tid, "request_version": 1, "result_set_hash": rs_hash,
            "lease_id": "LEASE-20261206T050000Z-pm01", "lease_epoch": 1, "reported_at": "2026-12-06T05:04:10Z",
            "final_status": "completed", "summary": "RG complete",
            "included_runs": [{"assignment_id": "ASG-01", "step_id": "STEP-01", "run_id": "RUN-001", "result_path": f".agents/.tasks/{tid}/runs/RUN-001/result.yml", "result_sha256": res_sha}],
            "gate3_evidence_id": ev_id, "gate3_evidence_path": f".agents/.tasks/{tid}/evidence/gate3-{ev_id}.json",
            "judgment_path": f".agents/.tasks/{tid}/judgment.yml", "jev_records": [], "follow_up_hrn_tasks": [],
        }, sort_keys=False), encoding="utf-8")
        comp_cmd = {
            "schema_version": "1.0", "command_id": "CMD-20261206T050400Z-pm01-4", "task_id": tid,
            "created_at": "2026-12-06T05:04:00Z", "sender_role": "pm", "sender_id": "session-001",
            "sender_client": "antigravity", "lease_id": "LEASE-20261206T050000Z-pm01", "lease_epoch": 1,
            "action": "request_complete", "request_version": 1, "target_assignment_id": None,
            "target_step_id": None, "expected_result_set_hash": rs_hash,
            "payload_ref": f".agents/.tasks/{tid}/judgment.yml",
        }
        (tdir / "inbox" / "CMD-20261206T050400Z-pm01-4.yml").write_text(yaml.safe_dump(comp_cmd, sort_keys=False), encoding="utf-8")
        out_comp = pmo.process_inbox(root, REPO_ROOT, tid)
        self.assertTrue(out_comp[0]["accepted"], msg=out_comp)
        self.assertEqual(cv.load_yaml_strict(tdir / "status.yml")["task_status"], "completed")

        # 9.2 + 5.8 Gate 4 pre-commit + check_team_harness skills check
        rc_cth, diag = cth.run_diagnostics(REPO_ROOT, selftest_mode=True)
        self.assertEqual(rc_cth, 0, msg=diag)
        p_g4 = subprocess.run([sys.executable, str(REPO_ROOT / ".githooks" / "pre-commit")], capture_output=True, text=True)
        self.assertEqual(p_g4.returncode, 0, msg=p_g4.stderr)

    @unittest.skipIf(cde is None, "optional product adapter check_doxygen_exclusion not present in public core")
    def test_doxygen_exclusion_check_on_readonly_product_portal_and_synthetic_leak(self) -> None:
        """10.3: Real gcu3-platform copy (if present) contains zero HRN/harness leaks; synthetic leak triggers FAIL."""
        # Negative test with synthetic HRN-REQ-001 leak
        tmp_portal = self._tmp_dir()
        (tmp_portal / "index.html").write_text("<html><body>Requirement HRN-REQ-001</body></html>", encoding="utf-8")
        ok_bad, rep_bad = cde.scan_doxygen_portal(tmp_portal)
        self.assertFalse(ok_bad)
        self.assertEqual(rep_bad["leaks"][0]["code"], "HRN_REQ_ID_LEAK")

        # Clean temp portal -> PASS
        clean_portal = self._tmp_dir()
        (clean_portal / "index.html").write_text("<html><body>SYS-001 Product Portal</body></html>", encoding="utf-8")
        ok_good, rep_good = cde.scan_doxygen_portal(clean_portal)
        self.assertTrue(ok_good, msg=rep_good)

        # Read-only product portal check if present in parent OneDrive folder
        readonly_portal = REPO_ROOT.parent / "gcu3-platform"
        if readonly_portal.is_dir():
            ok_prod, rep_prod = cde.scan_doxygen_portal(readonly_portal)
            self.assertTrue(ok_prod, msg=rep_prod)


if __name__ == "__main__":
    unittest.main()
