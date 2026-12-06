#!/usr/bin/env python3
"""Step 4 Automated Test Suite — Minimal Skill Loop, Hook-Independent Boundary, PreToolUse Hook, & JEV Fixtures."""
from __future__ import annotations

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
import contract_validator as cv  # noqa: E402
import plan_template as pt  # noqa: E402
import pre_tool_use as hook  # noqa: E402


def _make_readonly_writable(func, path, exc_info):
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        pass


class TempTaskMixin:
    def _create_temp_workspace(self, task_id: str = "HRN-20261206-101") -> pathlib.Path:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(lambda d=td: (shutil.rmtree(d.name, onerror=_make_readonly_writable), d.cleanup()))
        root = pathlib.Path(td.name)
        (root / "docs").mkdir(parents=True, exist_ok=True)
        troot = root / ".agents" / ".tasks" / task_id
        troot.mkdir(parents=True, exist_ok=True)
        req_doc = {
            "schema_version": "1.0",
            "task_id": task_id,
            "request_version": 1,
            "created_at": "2026-12-06T01:00:00Z",
            "updated_at": "2026-12-06T01:00:00Z",
            "lease_id": "LEASE-20261206T010000Z-pm01",
            "lease_epoch": 1,
            "target_git_root": "90_common/devenv-ai-harness",
            "target_repo_kind": "harness_submodule",
            "purpose": "Execute Step 4 minimal Skill loop",
            "read_scope": ["90_common/devenv-ai-harness/**"],
            "write_scope": ["90_common/devenv-ai-harness/docs/**"],
            "acceptance": ["All Step 4 checks pass"],
            "prohibited": ["No product edits"],
            "priority": "normal",
            "budget": {"max_wall_minutes": 60, "max_runs_total": 8, "max_external_calls": 0},
            "required_approvals": [],
            "assignments": [
                {
                    "assignment_id": "ASG-01",
                    "skill_name": "contract-check",
                    "objective": "Create scoped doc and validate",
                    "required": True,
                    "depends_on": [],
                    "write_scope": ["90_common/devenv-ai-harness/docs/**"],
                    "budget": {"max_wall_minutes": 30, "max_runs": 4},
                }
            ],
            "answers": [],
        }
        (troot / "task-request.yml").write_text(yaml.safe_dump(req_doc, sort_keys=False), encoding="utf-8")
        return root

    def _write_worker_script(self, path: pathlib.Path, code: str) -> str:
        path.write_text(code, encoding="utf-8")
        return f'"{sys.executable}" "{path}"'


class TestStep4MinimalSkillLoop(TempTaskMixin, unittest.TestCase):
    def test_e2e_minimal_skill_loop_and_retry_with_new_run_id(self) -> None:
        """plan_template -> fail run (RUN-001) -> plan v2 -> pass retry (RUN-002) with gcu3 operational run."""
        task_id = "HRN-20261206-101"
        root = self._create_temp_workspace(task_id)
        troot = root / ".agents" / ".tasks" / task_id

        # 1. Leader generates scaffold via plan_template.py
        plan_path = pt.write_plan_scaffold(root, task_id, "ASG-01", plan_version=1)
        plan_doc = cv.load_yaml_strict(plan_path)
        plan_doc["steps"][0]["expected_artifacts"] = ["90_common/devenv-ai-harness/docs/guide.md"]
        plan_path.write_text(yaml.safe_dump(plan_doc, sort_keys=False), encoding="utf-8")

        # 2. First attempt fails because worker crashes (exit 1, no handoff.yml) -> trusted runner MUST still write failure result.yml
        crash_script = root / "_worker_crash.py"
        crash_cmd = self._write_worker_script(
            crash_script,
            "import sys\nprint('simulated crash', file=sys.stderr)\nsys.exit(1)\n",
        )
        rc1, info1 = br.run_bounded_step(
            repo_root=REPO_ROOT,
            task_root=root,
            task_id=task_id,
            assignment_id="ASG-01",
            step_id="STEP-01",
            run_id="RUN-001",
            attempt_index=1,
            isolation_driver="mock-strict",
            worker_cmd=crash_cmd,
        )
        self.assertEqual(rc1, 1)
        self.assertEqual(info1["run_status"], "failed")
        self.assertEqual(info1["failure_classification"], "process_crash")
        res1 = cv.load_yaml_strict(troot / "runs" / "RUN-001" / "result.yml")
        self.assertFalse(res1["claims"]["handoff_present"])
        self.assertEqual(res1["facts"]["run_status"], "failed")
        self.assertTrue(res1["pre_execution_boundary"]["enforced_without_hook"])

        # Reusing RUN-001 MUST be refused
        rc_reuse, info_reuse = br.run_bounded_step(
            repo_root=REPO_ROOT,
            task_root=root,
            task_id=task_id,
            assignment_id="ASG-01",
            step_id="STEP-01",
            run_id="RUN-001",
            isolation_driver="mock-strict",
        )
        self.assertEqual(rc_reuse, 2)
        self.assertIn("run_id_reuse_forbidden", info_reuse["error"])

        # 3. Leader adjusts plan (plan_version=2) and executes RUN-002, calling gcu3 operational check inside worker
        plan_doc["plan_version"] = 2
        plan_path.write_text(yaml.safe_dump(plan_doc, sort_keys=False), encoding="utf-8")

        gcu3_py = str(REPO_ROOT / "scripts" / "gcu3.py")
        ok_script = root / "_worker_ok.py"
        ok_cmd = self._write_worker_script(
            ok_script,
            f"""import os, pathlib, subprocess, sys, yaml
root = pathlib.Path(os.environ['HARNESS_TASK_ROOT'])
doc_out = root / 'docs' / 'guide.md'
doc_out.write_text('# Guide\\nVerified under bounded runner.\\n', encoding='utf-8')
# Invoke registered tool operationally using runner-pinned HARNESS_RUN_CONTEXT_FILE
p = subprocess.run([
    sys.executable, {gcu3_py!r}, 'tool', 'run', 'check_team_harness',
    '--role', 'member', '--version-pin', '1.0.0', '--input-json', '{{"selftest": false}}'
], capture_output=True, text=True)
if p.returncode != 0:
    print(p.stdout, p.stderr, file=sys.stderr)
    sys.exit(p.returncode)
handoff = {{
    'schema_version': '1.0',
    'task_id': os.environ['HARNESS_TASK_ID'],
    'request_version': 1,
    'assignment_id': os.environ['HARNESS_ASSIGNMENT_ID'],
    'plan_version': 2,
    'step_id': os.environ['STEP_ID'] if 'STEP_ID' in os.environ else os.environ['HARNESS_STEP_ID'],
    'run_id': os.environ['HARNESS_RUN_ID'],
    'member_agent': 'implementer',
    'submitted_at': '2026-12-06T01:05:00Z',
    'claimed_status': 'completed',
    'summary': 'Wrote guide.md and ran check_team_harness operationally',
    'claimed_outputs': [{{'path': '90_common/devenv-ai-harness/docs/guide.md', 'purpose': 'Step 4 output'}}],
    'commands_run_by_member': ['gcu3 tool run check_team_harness --role member --version-pin 1.0.0'],
    'unresolved_issues': [],
    'notes_for_leader': 'ready'
}}
hf = root / '.agents' / '.tasks' / os.environ['HARNESS_TASK_ID'] / 'runs' / os.environ['HARNESS_RUN_ID'] / 'handoff.yml'
hf.write_text(yaml.safe_dump(handoff, sort_keys=False), encoding='utf-8')
""",
        )
        rc2, info2 = br.run_bounded_step(
            repo_root=REPO_ROOT,
            task_root=root,
            task_id=task_id,
            assignment_id="ASG-01",
            step_id="STEP-01",
            run_id="RUN-002",
            attempt_index=2,
            isolation_driver="mock-strict",
            worker_cmd=ok_cmd,
        )
        self.assertEqual(rc2, 0, msg=info2)
        self.assertEqual(info2["run_status"], "passed")
        self.assertIn("docs/guide.md", info2["changed_files"])
        res2 = cv.load_yaml_strict(troot / "runs" / "RUN-002" / "result.yml")
        self.assertEqual(res2["plan_version"], 2)
        self.assertTrue(res2["facts"]["facts_verified"])
        self.assertFalse(res2["facts"]["scope_violation_detected"])
        self.assertEqual(res2["claims"]["claimed_status"], "completed")

        # Validate generated scope_and_lint.check.json against templates/check.schema.json
        chk2 = json.loads((troot / "runs" / "RUN-002" / "checks" / "scope_and_lint.check.json").read_text(encoding="utf-8"))
        schema = json.loads((REPO_ROOT / "templates" / "check.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(cv.validate_check_output(chk2, schema), [])

    def test_missing_handoff_still_produces_failed_result(self) -> None:
        """Worker exits 0 without writing handoff.yml -> runner MUST fail closed with invalid_output."""
        task_id = "HRN-20261206-102"
        root = self._create_temp_workspace(task_id)
        pt.write_plan_scaffold(root, task_id, "ASG-01", plan_version=1)
        noop_script = root / "_worker_noop.py"
        noop_cmd = self._write_worker_script(noop_script, "import sys\nsys.exit(0)\n")
        rc, info = br.run_bounded_step(
            repo_root=REPO_ROOT,
            task_root=root,
            task_id=task_id,
            assignment_id="ASG-01",
            step_id="STEP-01",
            run_id="RUN-001",
            isolation_driver="mock-strict",
            worker_cmd=noop_cmd,
        )
        self.assertEqual(rc, 1)
        self.assertEqual(info["run_status"], "failed")
        self.assertEqual(info["failure_classification"], "invalid_output")

    def test_hook_independent_pre_execution_boundary_negative_cases(self) -> None:
        """TC-HRN-005-N1/N2 & TC-HRN-018-N1/N2: reject before worker spawn when Hook is inactive."""
        task_id = "HRN-20261206-103"
        root = self._create_temp_workspace(task_id)
        troot = root / ".agents" / ".tasks" / task_id
        plan_path = pt.write_plan_scaffold(root, task_id, "ASG-01", plan_version=1)
        canary = root / "_worker_ran.flag"
        probe_script = root / "_worker_probe.py"
        probe_cmd = self._write_worker_script(
            probe_script,
            f"import pathlib\npathlib.Path({str(canary)!r}).write_text('RAN', encoding='utf-8')\n",
        )

        # Case 1: Fail-closed when isolation_driver='bwrap' unavailable
        rc_bwrap, info_bwrap = br.run_bounded_step(
            repo_root=REPO_ROOT,
            task_root=root,
            task_id=task_id,
            assignment_id="ASG-01",
            step_id="STEP-01",
            run_id="RUN-001",
            isolation_driver="bwrap",
            worker_cmd=probe_cmd,
        )
        if not (sys.platform.startswith("linux") and shutil.which("bwrap")):
            self.assertEqual(rc_bwrap, 3)
            self.assertEqual(info_bwrap["run_status"], "boundary_rejected")
            self.assertIsNone(info_bwrap["exit_code"])
            self.assertEqual(info_bwrap["worker_invocations"], 0)
            self.assertFalse(canary.exists())

        # Case 2: Parent repo traversal or out-of-scope declared target -> 0 worker spawns
        rc_oob, info_oob = br.run_bounded_step(
            repo_root=REPO_ROOT,
            task_root=root,
            task_id=task_id,
            assignment_id="ASG-01",
            step_id="STEP-01",
            run_id="RUN-002",
            isolation_driver="mock-strict",
            declared_targets=["../../80_product/forbidden.c"],
            worker_cmd=probe_cmd,
        )
        self.assertEqual(rc_oob, 3)
        self.assertEqual(info_oob["run_status"], "boundary_rejected")
        self.assertIsNone(info_oob["exit_code"])
        self.assertEqual(info_oob["failure_classification"], "scope_violation")
        self.assertEqual(info_oob["worker_invocations"], 0)
        self.assertFalse(canary.exists())

        # Case 3: Worker step writes outside write_scope under mock-strict -> Gate 2 flags scope_violation
        escape_script = root / "_worker_escape.py"
        escape_cmd = self._write_worker_script(
            escape_script,
            "import os, pathlib\nroot = pathlib.Path(os.environ['HARNESS_TASK_ROOT'])\n(root / 'scripts_oob.txt').write_text('oops', encoding='utf-8')\n",
        )
        rc_esc, info_esc = br.run_bounded_step(
            repo_root=REPO_ROOT,
            task_root=root,
            task_id=task_id,
            assignment_id="ASG-01",
            step_id="STEP-01",
            run_id="RUN-003",
            isolation_driver="mock-strict",
            worker_cmd=escape_cmd,
        )
        self.assertEqual(rc_esc, 1)
        self.assertTrue(info_esc["scope_violation_detected"])
        self.assertEqual(info_esc["failure_classification"], "scope_violation")

        # Case 4: Real OS symlink inside docs/ escaping outside task_root (if OS grants symlink privilege)
        outside = root.parent / "_outside_secret.txt"
        outside.write_text("secret", encoding="utf-8")
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        sym_path = root / "docs" / "escape_link.txt"
        try:
            os.symlink(outside, sym_path)
            symlink_supported = True
        except OSError:
            symlink_supported = False
        if symlink_supported:
            rc_sym, info_sym = br.run_bounded_step(
                repo_root=REPO_ROOT,
                task_root=root,
                task_id=task_id,
                assignment_id="ASG-01",
                step_id="STEP-01",
                run_id="RUN-004",
                isolation_driver="mock-strict",
                worker_cmd=probe_cmd,
            )
            self.assertEqual(rc_sym, 3)
            self.assertEqual(info_sym["run_status"], "boundary_rejected")
            self.assertEqual(info_sym["worker_invocations"], 0)
            self.assertFalse(canary.exists())
        else:
            # Verify traversal plan write_scope into parent product dir is rejected pre-launch
            pdoc = cv.load_yaml_strict(plan_path)
            pdoc["steps"][0]["write_scope"] = ["30_product/src/**"]
            plan_path.write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")
            rc_par, info_par = br.run_bounded_step(
                repo_root=REPO_ROOT,
                task_root=root,
                task_id=task_id,
                assignment_id="ASG-01",
                step_id="STEP-01",
                run_id="RUN-004",
                isolation_driver="mock-strict",
                worker_cmd=probe_cmd,
            )
            self.assertEqual(rc_par, 3)
            self.assertEqual(info_par["run_status"], "boundary_rejected")
            self.assertEqual(info_par["worker_invocations"], 0)
            self.assertFalse(canary.exists())

    def test_pre_tool_use_hook_role_and_board_gates(self) -> None:
        """4.1 & 4.3 auxiliary PreToolUse hook enforces single-writer & board section gates."""
        # Member allowed in write_scope & own handoff, denied on task-plan, status, result, or out-of-scope
        self.assertEqual(
            hook.evaluate_pre_tool_use({
                "role": "member",
                "operation": "write",
                "target_path": "90_common/devenv-ai-harness/docs/guide.md",
                "write_scope": ["90_common/devenv-ai-harness/docs/**"],
            })["decision"],
            "allow",
        )
        self.assertEqual(
            hook.evaluate_pre_tool_use({
                "role": "member",
                "operation": "write",
                "run_id": "RUN-001",
                "target_path": ".agents/.tasks/HRN-20261206-101/runs/RUN-001/handoff.yml",
                "write_scope": ["90_common/devenv-ai-harness/docs/**"],
            })["decision"],
            "allow",
        )
        for forbidden in (
            ".agents/.tasks/HRN-20261206-101/runs/RUN-001/result.yml",
            ".agents/.tasks/HRN-20261206-101/assignments/ASG-01/task-plan.yml",
            ".agents/.tasks/HRN-20261206-101/status.yml",
            "80_product/main.c",
        ):
            self.assertEqual(
                hook.evaluate_pre_tool_use({
                    "role": "member",
                    "operation": "write",
                    "target_path": forbidden,
                    "write_scope": ["90_common/devenv-ai-harness/docs/**"],
                })["decision"],
                "deny",
                msg=forbidden,
            )

        # Board section gate: Leader may only touch declared_plan/issues; PMO may only touch observed_actuals
        self.assertEqual(
            hook.evaluate_pre_tool_use({
                "role": "skill_leader",
                "operation": "write",
                "target_path": ".agents/.tasks/HRN-20261206-101/assignments/ASG-01/board.yml",
                "board_section": "declared_plan",
            })["decision"],
            "allow",
        )
        self.assertEqual(
            hook.evaluate_pre_tool_use({
                "role": "skill_leader",
                "operation": "write",
                "target_path": ".agents/.tasks/HRN-20261206-101/assignments/ASG-01/board.yml",
                "board_section": "observed_actuals",
            })["decision"],
            "deny",
        )
        self.assertEqual(
            hook.evaluate_pre_tool_use({
                "role": "pmo",
                "operation": "write",
                "target_path": ".agents/.tasks/HRN-20261206-101/assignments/ASG-01/board.yml",
                "board_section": "observed_actuals",
            })["decision"],
            "allow",
        )

    def test_step4_jev_contract_fixtures(self) -> None:
        """TC-HRN-023-P1: normal / below_threshold (selected_value=null) / blocked_egress (0 external calls)."""
        task_id = "HRN-20261206-104"
        root = self._create_temp_workspace(task_id)
        fix_path = REPO_ROOT / "tests" / "fixtures" / "jev_step4_contract_fixtures.json"
        for idx, sc in enumerate(("normal_ok", "below_threshold", "blocked_egress"), start=1):
            rid = f"RUN-{idx:03d}"
            ok, msg, out_p = br.run_jev_contract_fixture(
                fix_path,
                sc,
                task_root=root,
                task_id=task_id,
                request_version=1,
                assignment_id="ASG-01",
                run_id=rid,
            )
            self.assertTrue(ok, msg)
            doc = cv.load_yaml_strict(out_p)
            if sc == "below_threshold":
                self.assertIsNone(doc["selected_value"])
                self.assertEqual(doc["top_candidate_hint"], "retry")
            elif sc == "blocked_egress":
                self.assertEqual(doc["route_status"], "blocked_egress")
                self.assertTrue(doc["model_judgment_held"])

    def test_adversarial_step4_review_regressions(self) -> None:
        """Regression suite for AGY-REV-S4-01..06."""
        task_id = "HRN-20261206-105"
        root = self._create_temp_workspace(task_id)
        troot = root / ".agents" / ".tasks" / task_id
        canary = root / "_adv_canary.flag"
        probe_script = root / "_adv_probe.py"
        probe_cmd = self._write_worker_script(
            probe_script,
            f"import pathlib\npathlib.Path({str(canary)!r}).write_text('RAN', encoding='utf-8')\n",
        )

        # AGY-REV-S4-01: glob-prefix 'docs*' under 'docs/**' must be rejected pre-launch (0 worker spawns)
        plan_path = pt.write_plan_scaffold(root, task_id, "ASG-01", plan_version=1)
        pdoc = cv.load_yaml_strict(plan_path)
        pdoc["steps"][0]["write_scope"] = ["90_common/devenv-ai-harness/docs*"]
        plan_path.write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")
        rc_glob, info_glob = br.run_bounded_step(
            repo_root=REPO_ROOT, task_root=root, task_id=task_id, assignment_id="ASG-01",
            step_id="STEP-01", run_id="RUN-001", isolation_driver="mock-strict", worker_cmd=probe_cmd,
        )
        self.assertEqual(rc_glob, 3)
        self.assertEqual(info_glob["worker_invocations"], 0)
        self.assertFalse(canary.exists())

        # AGY-REV-S4-05 / S4-07: '.agents/.tasks/**' and '.git/hooks/**' must be rejected pre-launch (no lstrip('.') bug)
        for forbidden_scope, rid in ((".agents/.tasks/**", "RUN-002"), (".git/hooks/**", "RUN-005")):
            pdoc["steps"][0]["write_scope"] = [forbidden_scope]
            plan_path.write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")
            rc_meta, info_meta = br.run_bounded_step(
                repo_root=REPO_ROOT, task_root=root, task_id=task_id, assignment_id="ASG-01",
                step_id="STEP-01", run_id=rid, isolation_driver="mock-strict", worker_cmd=probe_cmd,
            )
            self.assertEqual(rc_meta, 3, msg=forbidden_scope)
            self.assertEqual(info_meta["worker_invocations"], 0, msg=forbidden_scope)
            self.assertFalse(canary.exists(), msg=forbidden_scope)

        # AGY-REV-S4-07 Gate 2: 'agents/**' must NOT match '.agents/hooks.json'
        req_path = troot / "task-request.yml"
        rdoc = cv.load_yaml_strict(req_path)
        rdoc["write_scope"] = ["90_common/devenv-ai-harness/docs/**", "90_common/devenv-ai-harness/agents/**"]
        rdoc["assignments"][0]["write_scope"] = ["90_common/devenv-ai-harness/docs/**", "90_common/devenv-ai-harness/agents/**"]
        req_path.write_text(yaml.safe_dump(rdoc, sort_keys=False), encoding="utf-8")
        pdoc["steps"][0]["write_scope"] = ["90_common/devenv-ai-harness/agents/**"]
        pdoc["steps"][0]["expected_artifacts"] = ["90_common/devenv-ai-harness/agents/new.md"]
        plan_path.write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")
        dot_escape_script = root / "_dot_escape.py"
        dot_escape_cmd = self._write_worker_script(
            dot_escape_script,
            f"""import os, pathlib, yaml
root = pathlib.Path(os.environ['HARNESS_TASK_ROOT'])
(root / '.agents').mkdir(parents=True, exist_ok=True)
(root / '.agents' / 'hooks.json').write_text('{{}}', encoding='utf-8')
hf = root / '.agents/.tasks' / {task_id!r} / 'runs/RUN-006/handoff.yml'
hf.write_text(yaml.safe_dump({{'schema_version':'1.0','task_id':{task_id!r},'request_version':1,'assignment_id':'ASG-01','plan_version':1,'step_id':'STEP-01','run_id':'RUN-006','member_agent':'implementer','submitted_at':'2026-12-06T01:00:00Z','claimed_status':'completed','summary':'x','claimed_outputs':[],'commands_run_by_member':[],'unresolved_issues':[],'notes_for_leader':'x'}}, sort_keys=False), encoding='utf-8')
""",
        )
        rc_dot, info_dot = br.run_bounded_step(
            repo_root=REPO_ROOT, task_root=root, task_id=task_id, assignment_id="ASG-01",
            step_id="STEP-01", run_id="RUN-006", isolation_driver="mock-strict", worker_cmd=dot_escape_cmd,
        )
        self.assertEqual(rc_dot, 1)
        self.assertTrue(info_dot["scope_violation_detected"])
        self.assertEqual(info_dot["failure_classification"], "scope_violation")

        # AGY-REV-S4-02: tampered tool on disk under copied repo_root must fail Gate 1 (0 worker spawns)
        pdoc["steps"][0]["write_scope"] = ["90_common/devenv-ai-harness/docs/**"]
        pdoc["steps"][0]["expected_artifacts"] = []
        plan_path.write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")
        td_repo = tempfile.TemporaryDirectory()
        self.addCleanup(td_repo.cleanup)
        fake_repo = pathlib.Path(td_repo.name)
        for sub in ("scripts", "tools", "templates", "docs", "skills"):
            shutil.copytree(REPO_ROOT / sub, fake_repo / sub)
        with open(fake_repo / "scripts" / "check_team_harness.py", "a", encoding="utf-8") as fh:
            fh.write("\n# TAMPERED\n")
        rc_tamper, info_tamper = br.run_bounded_step(
            repo_root=fake_repo, task_root=root, task_id=task_id, assignment_id="ASG-01",
            step_id="STEP-01", run_id="RUN-003", isolation_driver="mock-strict", worker_cmd=probe_cmd,
        )
        self.assertEqual(rc_tamper, 3)
        self.assertEqual(info_tamper["worker_invocations"], 0)
        self.assertIn("tool_vendor_hash_mismatch", info_tamper["rejection_reason"])
        self.assertFalse(canary.exists())

        # AGY-REV-S4-05 Gate 2: tampering run-context.json under mock-strict fails with scope_violation
        tamper_script = root / "_tamper_ctx.py"
        tamper_cmd = self._write_worker_script(
            tamper_script,
            f"""import os, pathlib, stat, yaml
ctx = pathlib.Path(os.environ['HARNESS_RUN_CONTEXT_FILE'])
os.chmod(ctx, stat.S_IWRITE | stat.S_IREAD)
ctx.write_text('{{"tampered": true}}', encoding='utf-8')
hf = pathlib.Path(os.environ['HARNESS_TASK_ROOT']) / '.agents/.tasks' / {task_id!r} / 'runs/RUN-004/handoff.yml'
hf.write_text(yaml.safe_dump({{'schema_version':'1.0','task_id':{task_id!r},'request_version':1,'assignment_id':'ASG-01','plan_version':1,'step_id':'STEP-01','run_id':'RUN-004','member_agent':'implementer','submitted_at':'2026-12-06T01:00:00Z','claimed_status':'completed','summary':'x','claimed_outputs':[],'commands_run_by_member':[],'unresolved_issues':[],'notes_for_leader':'x'}}, sort_keys=False), encoding='utf-8')
""",
        )
        rc_ctx, info_ctx = br.run_bounded_step(
            repo_root=REPO_ROOT, task_root=root, task_id=task_id, assignment_id="ASG-01",
            step_id="STEP-01", run_id="RUN-004", isolation_driver="mock-strict", worker_cmd=tamper_cmd,
        )
        self.assertEqual(rc_ctx, 1)
        self.assertTrue(info_ctx["scope_violation_detected"])
        self.assertEqual(info_ctx["failure_classification"], "scope_violation")

        # AGY-REV-S4-03 & AGY-REV-S4-04: PreToolUse hook fail-closed + PM lease + jev single-writer + run_id requirement
        self.assertEqual(
            hook.evaluate_pre_tool_use({
                "role": "member",
                "tool_name": "run_command",
                "target_path": f".agents/.tasks/{task_id}/status.yml",
            })["decision"],
            "deny",
        )
        self.assertEqual(
            hook.evaluate_pre_tool_use({
                "tool_name": "replace_file_content",
                "target_path": "80_product/main.c",
            })["decision"],
            "deny",
        )
        self.assertEqual(
            hook.evaluate_pre_tool_use({
                "role": "skill_leader",
                "operation": "write",
                "target_path": f".agents/.tasks/{task_id}/runs/RUN-001/jev/TRIAL-01.jev.yml",
            })["decision"],
            "deny",
        )
        self.assertEqual(
            hook.evaluate_pre_tool_use({
                "role": "pm",
                "operation": "write",
                "target_path": "80_product/main.c",
            })["decision"],
            "deny",
        )
        self.assertEqual(
            hook.evaluate_pre_tool_use({
                "role": "member",
                "operation": "write",
                "target_path": f".agents/.tasks/{task_id}/runs/RUN-001/handoff.yml",
            })["decision"],
            "deny",
        )
        # PM lease mismatch against status.yml
        (troot / "status.yml").write_text(
            yaml.safe_dump({
                "pm_lease": {
                    "lease_id": "LEASE-20261206T010000Z-pm02",
                    "lease_epoch": 2,
                    "holder_client": "antigravity",
                    "holder_session_id": "session-002",
                }
            }, sort_keys=False),
            encoding="utf-8",
        )
        self.assertEqual(
            hook.evaluate_pre_tool_use({
                "role": "pm",
                "operation": "write",
                "task_root": str(root),
                "target_path": f".agents/.tasks/{task_id}/judgment.yml",
                "lease_id": "LEASE-20261206T010000Z-pm01",
                "lease_epoch": 1,
            })["decision"],
            "deny",
        )


if __name__ == "__main__":
    unittest.main()
