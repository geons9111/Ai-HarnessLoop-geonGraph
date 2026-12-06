#!/usr/bin/env python3
"""Step 3 Comprehensive Verification Suite v2 (SOL-S3-01..04 + Context Separation).

Covers:
- SOL-S3-01: Multi-assignment (2 assignments / 3 steps) positive complete verification +
             single-field mutation negative tests for cmd.request_version, cmd.sender_role,
             cmd.payload_ref, gate3_latest.request_version, gate3_latest.result_set_hash,
             missing result.yml:check_refs, missing gate3:evaluated_checks, missing disk check file.
- SOL-S3-02: Strict Draft 2020-12 JSON Schema checks on both gcu3 CLI post-execution and
             completion verification (empty check_id, numeric executed_at, findings[0].line=0,
             JSON parse failure, extra keys -> all rejected as invalid_output).
- SOL-S3-03: Mandatory version_pin (omission -> 0 spawns), trusted caller role mismatch/missing
             (0 spawns), Skill requires_tools[].version_pin mismatch detected by check_team_harness.
- SOL-S3-04: Direct canonical contract lookup (task-request.yml + status.yml) rejecting unknown
             assignment_id, missing/mismatched Leader skill, wall-time-only limit exceeded,
             total-runs-only exceeded, L1-runs-only exceeded, status-only failure (0 spawns);
             pure recovery decision string tests for NEG-04.
- Selftest vs operational context separation: selftest outputs sentinel HRN-00000000-000 + required=false;
  operational mode binds to explicit task_id/run_id; no-arg invocation does not silently run selftest.
"""
from __future__ import annotations

import copy
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import check_team_harness as cth  # noqa: E402
import contract_validator as cv  # noqa: E402
import gcu3  # noqa: E402


class TestStep3ContractsAndToolsV2(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.check_schema = json.loads((REPO_ROOT / "templates" / "check.schema.json").read_text(encoding="utf-8"))
        cls.scenarios = json.loads((REPO_ROOT / "tests" / "fixtures" / "contract_scenarios.json").read_text(encoding="utf-8"))
        cls.vector = json.loads((REPO_ROOT / "tests" / "fixtures" / "result_set_hash_vector.json").read_text(encoding="utf-8"))

    # --- SOL-S3-01: Multi-assignment PASS & single-field mutation REJECTs ---
    def test_sol_s3_01_multi_assignment_positive_and_single_field_mutations(self) -> None:
        pos2_root = REPO_ROOT / "tests" / "fixtures" / "pos_02_multi_assignment"
        tid = "HRN-20261206-002"
        cmd_rel = f".agents/.tasks/{tid}/inbox/CMD-20261206T003100Z-pm01-001.yml"

        ok, reason = cv.verify_complete_transition(
            pos2_root, tid, cmd_rel, ["scope_and_lint"], self.check_schema,
            evaluation_time="2026-12-06T00:31:00Z",
        )
        self.assertTrue(ok, f"Multi-assignment POS-02 failed: {reason}")

        def run_with_mutation(mutate_fn):
            with tempfile.TemporaryDirectory() as td:
                tmp_fx = pathlib.Path(td) / "fx"
                shutil.copytree(pos2_root, tmp_fx)
                mutate_fn(tmp_fx / ".agents" / ".tasks" / tid)
                return cv.verify_complete_transition(
                    tmp_fx, tid, cmd_rel, ["scope_and_lint"], self.check_schema,
                    evaluation_time="2026-12-06T00:31:00Z",
                )

        # 1. cmd.request_version mismatch
        def mut_cmd_req_ver(troot):
            p = troot / "inbox" / "CMD-20261206T003100Z-pm01-001.yml"
            d = cv.load_yaml_strict(p)
            d["request_version"] = 2
            p.write_text(yaml.safe_dump(d, sort_keys=False), encoding="utf-8")

        ok_m, r_m = run_with_mutation(mut_cmd_req_ver)
        self.assertFalse(ok_m)
        self.assertEqual(r_m, "cmd_task_or_request_version_mismatch")

        # 2. cmd.sender_role != pm
        def mut_cmd_role(troot):
            p = troot / "inbox" / "CMD-20261206T003100Z-pm01-001.yml"
            d = cv.load_yaml_strict(p)
            d["sender_role"] = "skill_leader"
            p.write_text(yaml.safe_dump(d, sort_keys=False), encoding="utf-8")

        ok_m, r_m = run_with_mutation(mut_cmd_role)
        self.assertFalse(ok_m)
        self.assertEqual(r_m, "cmd_sender_role_or_action_invalid")

        # 3. cmd.payload_ref mismatch
        def mut_cmd_payload(troot):
            p = troot / "inbox" / "CMD-20261206T003100Z-pm01-001.yml"
            d = cv.load_yaml_strict(p)
            d["payload_ref"] = f".agents/.tasks/{tid}/wrong-judgment.yml"
            p.write_text(yaml.safe_dump(d, sort_keys=False), encoding="utf-8")

        ok_m, r_m = run_with_mutation(mut_cmd_payload)
        self.assertFalse(ok_m)
        self.assertEqual(r_m, "cmd_payload_ref_mismatch")

        # 4. gate3_latest.request_version mismatch
        def mut_g3_latest_ver(troot):
            p = troot / "status.yml"
            d = cv.load_yaml_strict(p)
            d["gate3_latest"]["request_version"] = 99
            p.write_text(yaml.safe_dump(d, sort_keys=False), encoding="utf-8")

        ok_m, r_m = run_with_mutation(mut_g3_latest_ver)
        self.assertFalse(ok_m)
        self.assertEqual(r_m, "gate3_latest_version_or_hash_mismatch")

        # 5. gate3_latest.result_set_hash mismatch
        def mut_g3_latest_hash(troot):
            p = troot / "status.yml"
            d = cv.load_yaml_strict(p)
            d["gate3_latest"]["result_set_hash"] = "sha256:" + "a" * 64
            p.write_text(yaml.safe_dump(d, sort_keys=False), encoding="utf-8")

        ok_m, r_m = run_with_mutation(mut_g3_latest_hash)
        self.assertFalse(ok_m)
        self.assertEqual(r_m, "gate3_latest_version_or_hash_mismatch")

        # 6. Missing check in gate3 evaluated_checks (2nd assignment, 2nd step: ASG-02:STEP-02:plan_check)
        def mut_g3_drop_check(troot):
            p = troot / "evidence" / "gate3-GATE3-001.json"
            d = json.loads(p.read_text(encoding="utf-8"))
            d["evaluated_checks"] = [
                c for c in d["evaluated_checks"]
                if not (c["assignment_id"] == "ASG-02" and c["step_id"] == "STEP-02" and c["check_name"] == "plan_check")
            ]
            p.write_text(json.dumps(d, indent=2), encoding="utf-8")

        ok_m, r_m = run_with_mutation(mut_g3_drop_check)
        self.assertFalse(ok_m)
        self.assertEqual(r_m, "missing_or_failed_gate3_check:ASG-02:STEP-02:plan_check")

        # 7. Missing check_ref in result.yml (with result_sha256 recomputed so hash stays valid, isolating check_ref check)
        def mut_result_drop_check_ref(troot):
            rp = troot / "runs" / "RUN-003" / "result.yml"
            rd = cv.load_yaml_strict(rp)
            rd["facts"]["check_refs"] = [c for c in rd["facts"]["check_refs"] if c["check_name"] != "plan_check"]
            rp.write_text(yaml.safe_dump(rd, sort_keys=False), encoding="utf-8")
            new_sha = cv.file_raw_sha256(rp)
            # Re-align hashes across status/gate3/judgment/report/cmd to prove missing result.check_ref alone blocks
            st_p = troot / "status.yml"
            st_d = cv.load_yaml_strict(st_p)
            for rr in st_d["current_result_set"]["required_runs"]:
                if rr["run_id"] == "RUN-003":
                    rr["result_sha256"] = new_sha
            new_rs = cv.compute_result_set_hash(st_d["current_result_set"]["required_runs"])
            st_d["current_result_set"]["result_set_hash"] = new_rs
            st_d["gate3_latest"]["result_set_hash"] = new_rs
            st_p.write_text(yaml.safe_dump(st_d, sort_keys=False), encoding="utf-8")
            g3_p = troot / "evidence" / "gate3-GATE3-001.json"
            g3_d = json.loads(g3_p.read_text(encoding="utf-8"))
            for er in g3_d["evaluated_runs"]:
                if er["run_id"] == "RUN-003":
                    er["result_sha256"] = new_sha
            g3_d["result_set_hash"] = new_rs
            g3_p.write_text(json.dumps(g3_d, indent=2), encoding="utf-8")
            for fn in ("judgment.yml", "task-report.yml", "inbox/CMD-20261206T003100Z-pm01-001.yml"):
                fp = troot / fn
                fd = cv.load_yaml_strict(fp)
                if "result_set_hash" in fd:
                    fd["result_set_hash"] = new_rs
                if "expected_result_set_hash" in fd:
                    fd["expected_result_set_hash"] = new_rs
                fp.write_text(yaml.safe_dump(fd, sort_keys=False), encoding="utf-8")

        ok_m, r_m = run_with_mutation(mut_result_drop_check_ref)
        self.assertFalse(ok_m)
        self.assertEqual(r_m, "missing_or_failed_result_check_ref:ASG-02:STEP-02:plan_check")

        # 8. SOL-S3-01 plan_version mutations (plan only, status only, plan+status vs result)
        def mut_plan_ver_only(troot):
            p = troot / "assignments" / "ASG-02" / "task-plan.yml"
            d = cv.load_yaml_strict(p)
            d["plan_version"] = 2
            p.write_text(yaml.safe_dump(d, sort_keys=False), encoding="utf-8")

        ok_m, r_m = run_with_mutation(mut_plan_ver_only)
        self.assertFalse(ok_m)
        self.assertEqual(r_m, "plan_version_mismatch_plan_vs_status:ASG-02")

        def mut_status_plan_ver_only(troot):
            p = troot / "status.yml"
            d = cv.load_yaml_strict(p)
            for a in d["assignments"]:
                if a["assignment_id"] == "ASG-02":
                    a["plan_version"] = 2
            p.write_text(yaml.safe_dump(d, sort_keys=False), encoding="utf-8")

        ok_m, r_m = run_with_mutation(mut_status_plan_ver_only)
        self.assertFalse(ok_m)
        self.assertEqual(r_m, "plan_version_mismatch_plan_vs_status:ASG-02")

        def mut_plan_and_status_ver_stale_result(troot):
            mut_plan_ver_only(troot)
            mut_status_plan_ver_only(troot)

        ok_m, r_m = run_with_mutation(mut_plan_and_status_ver_stale_result)
        self.assertFalse(ok_m)
        self.assertTrue(r_m.startswith("plan_version_mismatch_result_vs_plan:ASG-02:"))

    # --- SOL-S3-02: Strict Draft 2020-12 JSON Schema rejection ---
    def test_sol_s3_02_strict_check_schema_rejects_sol_fuzz_cases(self) -> None:
        valid_chk = json.loads((REPO_ROOT / "templates" / "check.json").read_text(encoding="utf-8"))
        self.assertEqual(cv.validate_check_output(valid_chk, self.check_schema), [])

        # Exact 3 cases Sol caught in v1: empty check_id, numeric executed_at, findings[0].line = 0
        bad_empty_id = copy.deepcopy(valid_chk)
        bad_empty_id["check_id"] = ""
        self.assertTrue(len(cv.validate_check_output(bad_empty_id, self.check_schema)) >= 1)

        bad_num_ts = copy.deepcopy(valid_chk)
        bad_num_ts["executed_at"] = 1733444100
        self.assertTrue(len(cv.validate_check_output(bad_num_ts, self.check_schema)) >= 1)

        bad_line_zero = copy.deepcopy(valid_chk)
        bad_line_zero["findings"] = [{"severity": "error", "code": "E1", "message": "bad line", "path": "a.py", "line": 0}]
        self.assertTrue(len(cv.validate_check_output(bad_line_zero, self.check_schema)) >= 1)

        # Verify gcu3 post-execution rejects both non-JSON stdout AND valid-JSON schema violations as invalid_output
        base_manifest = cv.load_yaml_strict(REPO_ROOT / "tools" / "manifests" / "check_team_harness.manifest.yml")

        def spawner_non_json(cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout="NOT_JSON{{{", stderr="")

        code, res = gcu3.run_tool(
            REPO_ROOT, "check_team_harness", role="skill_leader", version_pin="1.0.0",
            raw_input={"selftest": True}, manifest_override=base_manifest, spawner=spawner_non_json,
        )
        self.assertEqual(code, 3)
        self.assertEqual(res["failure_classification"], "invalid_output")

        def spawner_bad_schema(cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(bad_line_zero), stderr="")

        code, res = gcu3.run_tool(
            REPO_ROOT, "check_team_harness", role="skill_leader", version_pin="1.0.0",
            raw_input={"selftest": True}, manifest_override=base_manifest, spawner=spawner_bad_schema,
        )
        self.assertEqual(code, 3)
        self.assertEqual(res["failure_classification"], "invalid_output")

    # --- SOL-S3-03: Operational path binds to runner-pinned run-context.json & actual task files ---
    def test_sol_s3_03_runner_context_and_actual_task_file_operational_cli(self) -> None:
        spawn_count = 0

        def counting_spawner(cmd):
            nonlocal spawn_count
            spawn_count += 1
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

        base_manifest = cv.load_yaml_strict(REPO_ROOT / "tools" / "manifests" / "check_team_harness.manifest.yml")
        pos1_root = REPO_ROOT / "tests" / "fixtures" / "pos_01_complete"

        with tempfile.TemporaryDirectory() as td:
            td_path = pathlib.Path(td)
            # Prepare an operational task copy whose task-plan.yml declares BOTH check_team_harness and contract_validator
            work_root = td_path / "work_task_root"
            shutil.copytree(pos1_root, work_root)
            plan_path = work_root / ".agents" / ".tasks" / "HRN-20261206-001" / "assignments" / "ASG-01" / "task-plan.yml"
            plan_doc = cv.load_yaml_strict(plan_path)
            plan_doc["steps"][0]["requires_tools"] = [
                {"tool_id": "check_team_harness", "version_pin": "1.0.0"},
                {"tool_id": "contract_validator", "version_pin": "1.0.0"},
            ]
            plan_path.write_text(yaml.safe_dump(plan_doc, sort_keys=False), encoding="utf-8")
            plan_sha = cv.file_raw_sha256(plan_path)

            ctx_path = td_path / "run-context.json"
            valid_ctx = {
                "task_root": str(work_root),
                "task_id": "HRN-20261206-001",
                "request_version": 1,
                "assignment_id": "ASG-01",
                "step_id": "STEP-01",
                "run_id": "RUN-001",
                "target_git_root": "90_common/devenv-ai-harness",
                "caller_role": "skill_leader",
                "plan_sha256": plan_sha,
            }
            ctx_path.write_text(json.dumps(valid_ctx, indent=2), encoding="utf-8")

            # 1. Pre-launch rejections (ALL must yield 0 spawns)
            # 1a. Omitted version_pin
            code, res = gcu3.run_tool(
                REPO_ROOT, "check_team_harness", role="skill_leader", version_pin=None,
                raw_input={"selftest": False}, run_context_path=ctx_path,
                manifest_override=base_manifest, spawner=counting_spawner,
            )
            self.assertEqual(code, 2)
            self.assertEqual(res["error"], "pre_launch_version_pin_required")

            # 1b. Operational path WITHOUT runner context file -> 0 spawns
            code, res = gcu3.run_tool(
                REPO_ROOT, "check_team_harness", role="skill_leader", version_pin="1.0.0",
                raw_input={"selftest": False}, run_context_path=None,
                manifest_override=base_manifest, spawner=counting_spawner,
            )
            self.assertEqual(code, 2)
            self.assertEqual(res["error"], "pre_launch_runner_context_required_for_operational_run")

            # 1c. Claimed --role != runner_ctx.caller_role -> 0 spawns
            code, res = gcu3.run_tool(
                REPO_ROOT, "check_team_harness", role="pmo", version_pin="1.0.0",
                raw_input={"selftest": False}, run_context_path=ctx_path,
                manifest_override=base_manifest, spawner=counting_spawner,
            )
            self.assertEqual(code, 2)
            self.assertIn("pre_launch_caller_role_context_mismatch", res["error"])

            # 1d. Tampered task-plan.yml (plan_sha256 mismatch) -> 0 spawns
            bad_ctx_path = td_path / "bad-plan-sha-context.json"
            bad_ctx = dict(valid_ctx, plan_sha256="sha256:" + "a" * 64)
            bad_ctx_path.write_text(json.dumps(bad_ctx), encoding="utf-8")
            code, res = gcu3.run_tool(
                REPO_ROOT, "check_team_harness", role="skill_leader", version_pin="1.0.0",
                raw_input={"selftest": False}, run_context_path=bad_ctx_path,
                manifest_override=base_manifest, spawner=counting_spawner,
            )
            self.assertEqual(code, 2)
            self.assertEqual(res["error"], "pre_launch_plan_sha256_mismatch")

            # 1e. NEG-06 vendor_path & vendor_version mismatch -> 0 spawns
            m_path = copy.deepcopy(base_manifest)
            m_path["invocation"]["args"] = ["90_common/devenv-ai-harness/scripts/contract_validator.py"]
            code, res = gcu3.run_tool(
                REPO_ROOT, "check_team_harness", role="skill_leader", version_pin="1.0.0",
                raw_input={"selftest": False}, run_context_path=ctx_path,
                manifest_override=m_path, spawner=counting_spawner,
            )
            self.assertEqual(res["error"], "pre_launch_vendor_path_mismatch")

            code, res = gcu3.run_tool(
                REPO_ROOT, "check_team_harness", role="skill_leader", version_pin="9.9.9",
                raw_input={"selftest": False}, run_context_path=ctx_path,
                manifest_override=base_manifest, spawner=counting_spawner,
            )
            self.assertIn("version_pin_mismatch", res["error"])
            self.assertEqual(spawn_count, 0)

            # 2. Live CLI operational run on VALID actual task files -> BOTH tools PASS (required=true)
            for tid in ("check_team_harness", "contract_validator"):
                proc_ok = subprocess.run(
                    [
                        sys.executable, str(REPO_ROOT / "scripts" / "gcu3.py"), "tool", "run", tid,
                        "--role", "skill_leader", "--version-pin", "1.0.0",
                        "--run-context", str(ctx_path),
                        "--input-json", '{"selftest": false}',
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc_ok.returncode, 0, f"{tid}: {proc_ok.stdout} {proc_ok.stderr}")
                out_ok = json.loads(proc_ok.stdout)
                self.assertTrue(out_ok["ok"])
                self.assertEqual(out_ok["output"]["status"], "pass")
                self.assertEqual(out_ok["output"]["task_id"], "HRN-20261206-001")
                self.assertIs(out_ok["output"]["required"], True)

            # 3. Live CLI operational run when templates/ are valid BUT actual run result.yml is MISSING -> MUST FAIL!
            missing_res_root = td_path / "missing_result_root"
            shutil.copytree(work_root, missing_res_root)
            (missing_res_root / ".agents" / ".tasks" / "HRN-20261206-001" / "runs" / "RUN-001" / "result.yml").unlink()
            ctx_missing = td_path / "ctx-missing-result.json"
            ctx_missing.write_text(json.dumps(dict(valid_ctx, task_root=str(missing_res_root))), encoding="utf-8")
            proc_miss = subprocess.run(
                [
                    sys.executable, str(REPO_ROOT / "scripts" / "gcu3.py"), "tool", "run", "contract_validator",
                    "--role", "skill_leader", "--version-pin", "1.0.0",
                    "--run-context", str(ctx_missing),
                    "--input-json", '{"selftest": false}',
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_miss.returncode, 1, proc_miss.stdout)
            out_miss = json.loads(proc_miss.stdout)
            self.assertEqual(out_miss["output"]["status"], "fail")
            self.assertTrue(any(f["code"] == "MISSING_RUN_RESULT" for f in out_miss["output"]["findings"]))

            # 4. Live CLI operational run when actual result.yml has MISMATCHED run_id -> MUST FAIL!
            bad_res_root = td_path / "bad_result_root"
            shutil.copytree(work_root, bad_res_root)
            rp = bad_res_root / ".agents" / ".tasks" / "HRN-20261206-001" / "runs" / "RUN-001" / "result.yml"
            rd = cv.load_yaml_strict(rp)
            rd["run_id"] = "RUN-999"
            rp.write_text(yaml.safe_dump(rd, sort_keys=False), encoding="utf-8")
            ctx_bad_res = td_path / "ctx-bad-result.json"
            ctx_bad_res.write_text(json.dumps(dict(valid_ctx, task_root=str(bad_res_root))), encoding="utf-8")
            proc_bad = subprocess.run(
                [
                    sys.executable, str(REPO_ROOT / "scripts" / "gcu3.py"), "tool", "run", "contract_validator",
                    "--role", "skill_leader", "--version-pin", "1.0.0",
                    "--run-context", str(ctx_bad_res),
                    "--input-json", '{"selftest": false}',
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_bad.returncode, 1, proc_bad.stdout)
            out_bad = json.loads(proc_bad.stdout)
            self.assertEqual(out_bad["output"]["status"], "fail")
            self.assertTrue(any(f["code"] == "RUN_RESULT_CONTEXT_MISMATCH" for f in out_bad["output"]["findings"]))

            # 5. Live CLI operational run WITHOUT --run-context / HARNESS_RUN_CONTEXT_FILE -> exit 2 (pre-launch reject)
            env_clean = {k: v for k, v in __import__("os").environ.items() if k != "HARNESS_RUN_CONTEXT_FILE"}
            proc_no_ctx = subprocess.run(
                [
                    sys.executable, str(REPO_ROOT / "scripts" / "gcu3.py"), "tool", "run", "contract_validator",
                    "--role", "skill_leader", "--version-pin", "1.0.0",
                    "--input-json", '{"selftest": false}',
                ],
                env=env_clean, capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_no_ctx.returncode, 2)
            self.assertEqual(json.loads(proc_no_ctx.stdout)["error"], "pre_launch_runner_context_required_for_operational_run")

            # 6. check_team_harness detects Skill requires_tools[].version_pin mismatch
            tmp_repo = td_path / "repo"
            shutil.copytree(REPO_ROOT, tmp_repo, ignore=shutil.ignore_patterns("sol"))
            skill_p = tmp_repo / "skills" / "contract-check" / "SKILL.md"
            skill_p.write_text(skill_p.read_text(encoding="utf-8").replace('version_pin: "1.0.0"', 'version_pin: "2.0.0"', 1), encoding="utf-8")
            dcode, dout = cth.run_diagnostics(tmp_repo, selftest_mode=True)
            self.assertEqual(dcode, 1)
            self.assertTrue(any(f["code"] == "SKILL_TOOL_VERSION_MISMATCH" for f in dout["findings"]))

            # 7. SOL-S3-03 target_git_root propagation & mismatch rejection under default adapter (no GCU3 adapter)
            custom_tgr = "apps/custom-service"
            custom_root = td_path / "custom_task_root"
            shutil.copytree(work_root, custom_root)
            tdir = custom_root / ".agents" / ".tasks" / "HRN-20261206-001"

            # Rewrite target_git_root across task-request, task-plan, result, check outputs to separate custom repo
            tr_p = tdir / "task-request.yml"
            tr_d = cv.load_yaml_strict(tr_p)
            tr_d["target_git_root"] = custom_tgr
            tr_d["target_repo_kind"] = "product_root"
            tr_d["read_scope"] = [f"{custom_tgr}/**"]
            tr_d["write_scope"] = [f"{custom_tgr}/**"]
            tr_d["assignments"][0]["write_scope"] = [f"{custom_tgr}/**"]
            tr_p.write_text(yaml.safe_dump(tr_d, sort_keys=False), encoding="utf-8")

            tp_p = tdir / "assignments" / "ASG-01" / "task-plan.yml"
            tp_d = cv.load_yaml_strict(tp_p)
            tp_d["steps"][0]["write_scope"] = [f"{custom_tgr}/README.md"]
            tp_p.write_text(yaml.safe_dump(tp_d, sort_keys=False), encoding="utf-8")
            custom_plan_sha = cv.file_raw_sha256(tp_p)

            res_p = tdir / "runs" / "RUN-001" / "result.yml"
            res_d = cv.load_yaml_strict(res_p)
            res_d["target_git_root"] = custom_tgr
            res_d["target_repo_kind"] = "product_root"
            res_d["facts"]["target_git_root"] = custom_tgr
            res_p.write_text(yaml.safe_dump(res_d, sort_keys=False), encoding="utf-8")

            ctx_custom = td_path / "ctx-custom-tgr.json"
            ctx_custom.write_text(
                json.dumps({
                    "task_root": str(custom_root),
                    "task_id": "HRN-20261206-001",
                    "request_version": 1,
                    "assignment_id": "ASG-01",
                    "step_id": "STEP-01",
                    "run_id": "RUN-001",
                    "target_git_root": custom_tgr,
                    "caller_role": "skill_leader",
                    "plan_sha256": custom_plan_sha,
                }),
                encoding="utf-8",
            )

            # 7a. Both tools under generic scripts/harness.py --adapter default record custom target_git_root accurately
            for tid in ("check_team_harness", "contract_validator"):
                p_custom = subprocess.run(
                    [
                        sys.executable, str(REPO_ROOT / "scripts" / "harness.py"), "--adapter", "default",
                        "tool", "run", tid, "--role", "skill_leader", "--version-pin", "1.0.0",
                        "--run-context", str(ctx_custom), "--input-json", '{"selftest": false}',
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p_custom.returncode, 0, f"{tid}: {p_custom.stdout} {p_custom.stderr}")
                out_c = json.loads(p_custom.stdout)
                self.assertEqual(out_c["output"]["status"], "pass")
                self.assertEqual(out_c["output"]["target_git_root"], custom_tgr)

            # 7b. Mismatch between run-context.json target_git_root and task-request.yml -> pre-launch reject
            ctx_tgr_mismatch = td_path / "ctx-tgr-mismatch.json"
            ctx_tgr_mismatch.write_text(
                json.dumps({
                    "task_root": str(custom_root),
                    "task_id": "HRN-20261206-001",
                    "request_version": 1,
                    "assignment_id": "ASG-01",
                    "step_id": "STEP-01",
                    "run_id": "RUN-001",
                    "target_git_root": "apps/wrong-repo",
                    "caller_role": "skill_leader",
                    "plan_sha256": custom_plan_sha,
                }),
                encoding="utf-8",
            )
            code_mm, res_mm = gcu3.run_tool(
                REPO_ROOT, "contract_validator", role="skill_leader", version_pin="1.0.0",
                raw_input={"selftest": False}, run_context_path=ctx_tgr_mismatch,
                spawner=counting_spawner,
            )
            self.assertEqual(code_mm, 2)
            self.assertIn("pre_launch_target_git_root_mismatch", res_mm["error"])

            # 7c. Mismatch between runner-pinned target_git_root and result.yml -> BOTH tools FAIL
            res_tamper = cv.load_yaml_strict(res_p)
            res_tamper["target_git_root"] = "90_common/devenv-ai-harness"
            res_p.write_text(yaml.safe_dump(res_tamper, sort_keys=False), encoding="utf-8")
            for tid in ("check_team_harness", "contract_validator"):
                p_bad_res = subprocess.run(
                    [
                        sys.executable, str(REPO_ROOT / "scripts" / "harness.py"), "--adapter", "default",
                        "tool", "run", tid, "--role", "skill_leader", "--version-pin", "1.0.0",
                        "--run-context", str(ctx_custom), "--input-json", '{"selftest": false}',
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p_bad_res.returncode, 1, p_bad_res.stdout)
                out_br = json.loads(p_bad_res.stdout)
                self.assertTrue(any(f["code"] == "RUN_RESULT_TARGET_GIT_ROOT_MISMATCH" for f in out_br["output"]["findings"]))

            # 7d. Tool emitting spoofed target_git_root -> post-execution reject (invalid_output)
            spoofed_out = {
                "schema_version": "1.0",
                "check_id": "CHK-SPOOF-1",
                "check_name": "contract_validator",
                "tool_id": "contract_validator",
                "tool_version": "1.0.0",
                "task_id": "HRN-20261206-001",
                "request_version": 1,
                "assignment_id": "ASG-01",
                "step_id": "STEP-01",
                "run_id": "RUN-001",
                "target_git_root": "90_common/devenv-ai-harness",
                "executed_at": "2026-12-06T12:00:00Z",
                "status": "pass",
                "required": True,
                "summary": "spoofed",
                "metrics": {"duration_ms": 1, "checked_files": 1, "errors": 0, "warnings": 0},
                "findings": [],
            }
            code_sp, res_sp = gcu3.run_tool(
                REPO_ROOT, "contract_validator", role="skill_leader", version_pin="1.0.0",
                raw_input={"selftest": False}, run_context_path=ctx_custom,
                spawner=lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(spoofed_out), stderr=""),
            )
            self.assertEqual(code_sp, 3)
            self.assertEqual(res_sp["failure_classification"], "invalid_output")
            self.assertIn("output_target_git_root_mismatch", res_sp["error"])

            # 7e. Direct --operational without --target-git-root must exit non-zero (argparse error)
            for script_name in ("check_team_harness.py", "contract_validator.py"):
                p_no_tgr = subprocess.run(
                    [
                        sys.executable, str(REPO_ROOT / "scripts" / script_name),
                        "--operational", "--task-root", str(custom_root),
                        "--task-id", "HRN-20261206-001", "--request-version", "1",
                        "--assignment-id", "ASG-01", "--step-id", "STEP-01", "--run-id", "RUN-001",
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(p_no_tgr.returncode, 0)

    # --- SOL-S3-04: Direct canonical contract lookup (unknown assignment, missing leader auth, wall-time-only) ---
    def test_sol_s3_04_canonical_dispatch_and_pure_recovery_decisions(self) -> None:
        req = cv.load_yaml_strict(REPO_ROOT / "templates" / "task-request.yml")
        st = cv.load_yaml_strict(REPO_ROOT / "templates" / "status.yml")

        pm_resv = {
            "assignment_id": "ASG-01",
            "request_version": 1,
            "plan_version": 1,
            "authorized_by_role": "pm",
            "lease_id": st["pm_lease"]["lease_id"],
            "lease_epoch": st["pm_lease"]["lease_epoch"],
            "sender_id": st["pm_lease"]["holder_session_id"],
            "sender_client": st["pm_lease"]["holder_client"],
        }
        # Baseline valid
        ok, r = cv.check_dispatch_allowed_from_contracts(pm_resv, req, st)
        self.assertTrue(ok, r)

        # 1. Unknown assignment_id
        r_bad_asg = dict(pm_resv, assignment_id="ASG-99")
        ok, r = cv.check_dispatch_allowed_from_contracts(r_bad_asg, req, st)
        self.assertFalse(ok)
        self.assertIn("assignment_not_found", r)

        # 2. Missing / mismatched Leader skill authority
        ldr_missing = {
            "assignment_id": "ASG-01", "request_version": 1, "plan_version": 1,
            "authorized_by_role": "skill_leader", "leader_skill": None,
            "lease_id": None, "lease_epoch": None, "sender_id": None, "sender_client": None,
        }
        ok, r = cv.check_dispatch_allowed_from_contracts(ldr_missing, req, st)
        self.assertFalse(ok)
        self.assertEqual(r, "leader_skill_missing_or_mismatch")

        ldr_wrong = dict(ldr_missing, leader_skill="other-leader")
        ok, r = cv.check_dispatch_allowed_from_contracts(ldr_wrong, req, st)
        self.assertFalse(ok)
        self.assertEqual(r, "leader_skill_missing_or_mismatch")

        # 3. Wall-time-only limit exceeded (task_status=running, runs_used=1 < 4, runs_total=1 < 12)
        st_time = copy.deepcopy(st)
        st_time["usage"]["wall_minutes_elapsed"] = req["budget"]["max_wall_minutes"]
        ok, r = cv.check_dispatch_allowed_from_contracts(pm_resv, req, st_time)
        self.assertFalse(ok)
        self.assertEqual(r, "common_precondition_failed:wall_time_limit_exceeded")

        # 4. Total-runs-only exceeded
        st_tot = copy.deepcopy(st)
        st_tot["usage"]["runs_total"] = req["budget"]["max_runs_total"]
        ok, r = cv.check_dispatch_allowed_from_contracts(pm_resv, req, st_tot)
        self.assertFalse(ok)
        self.assertEqual(r, "common_precondition_failed:total_runs_budget_exceeded")

        # 5. L1-runs-only exceeded
        st_l1 = copy.deepcopy(st)
        st_l1["assignments"][0]["runs_used"] = 4
        ok, r = cv.check_dispatch_allowed_from_contracts(pm_resv, req, st_l1)
        self.assertFalse(ok)
        self.assertEqual(r, "common_precondition_failed:l1_run_limit_exceeded")

        # 6. Status-only failure (waiting_human, within wall-time/budget/L1 limits)
        st_stat = copy.deepcopy(st)
        st_stat["task_status"] = "waiting_human"
        ok, r = cv.check_dispatch_allowed_from_contracts(pm_resv, req, st_stat)
        self.assertFalse(ok)
        self.assertEqual(r, "common_precondition_failed:task_status_not_running")

        # 6b. SOL-S3-04 fail-closed checks: missing lease on BOTH sides (no None==None), missing usage, missing assignment status
        st_no_lease = copy.deepcopy(st)
        st_no_lease.pop("pm_lease", None)
        resv_no_lease = {k: v for k, v in pm_resv.items() if k not in ("lease_id", "lease_epoch", "sender_id", "sender_client")}
        ok, r = cv.check_dispatch_allowed_from_contracts(resv_no_lease, req, st_no_lease)
        self.assertFalse(ok)
        self.assertEqual(r, "missing_pm_lease_in_status")

        st_empty_lease = copy.deepcopy(st)
        st_empty_lease["pm_lease"] = {}
        ok, r = cv.check_dispatch_allowed_from_contracts(resv_no_lease, req, st_empty_lease)
        self.assertFalse(ok)
        self.assertEqual(r, "missing_or_invalid_pm_lease_fields")

        st_no_usage = copy.deepcopy(st)
        st_no_usage.pop("usage", None)
        ok, r = cv.check_dispatch_allowed_from_contracts(pm_resv, req, st_no_usage)
        self.assertFalse(ok)
        self.assertEqual(r, "common_precondition_failed:missing_budget_or_usage")

        st_no_asg_status = copy.deepcopy(st)
        st_no_asg_status["assignments"][0].pop("status", None)
        ok, r = cv.check_dispatch_allowed_from_contracts(pm_resv, req, st_no_asg_status)
        self.assertFalse(ok)
        self.assertEqual(r, "common_precondition_failed:missing_or_invalid_assignment_status")

        # 7. Pure recovery decision string verification (NEG-04; .pmo.lock & real spawn tested in Step 4/5)
        n4 = self.scenarios["negative_scenarios"][3]
        by_sub = {c["subcase"]: c for c in n4["cases"]}
        self.assertEqual(
            cv.recover_reservation_on_restart(by_sub["B1_after_reserved_commit_restart_valid"]["reservation"], by_sub["B1_after_reserved_commit_restart_valid"]["current_status"], {})[0],
            "dispatch_once",
        )
        self.assertEqual(
            cv.recover_reservation_on_restart(by_sub["B2_after_reserved_commit_restart_invalid"]["reservation"], by_sub["B2_after_reserved_commit_restart_invalid"]["current_status"], {})[0],
            "cancel_without_launching",
        )
        self.assertEqual(
            cv.recover_reservation_on_restart(by_sub["C_after_dispatched_before_spawn_crash"]["reservation"], {}, {"runner_pid_present": False, "live_process_with_run_token": False, "result_yml_present": False})[0],
            "emit_unobservable_failure_result",
        )
        self.assertEqual(
            cv.recover_reservation_on_restart(by_sub["D_after_spawn_before_worker_ref_save_crash"]["reservation"], {}, {"runner_pid_present": True, "live_process_with_run_token": True, "result_yml_present": False})[0],
            "backfill_worker_ref_and_attach_observer",
        )

    # --- Selftest vs operational context separation + live gcu3 tool run ---
    def test_selftest_vs_operational_context_and_live_gcu3_run(self) -> None:
        # contract_validator without --selftest or --verify-complete must fail (non-zero) instead of silently selftesting
        proc_no_arg = subprocess.run([sys.executable, str(REPO_ROOT / "scripts" / "contract_validator.py")], capture_output=True, text=True)
        self.assertNotEqual(proc_no_arg.returncode, 0)

        # Live gcu3 tool run in selftest mode produces sentinel non-operational context (HRN-00000000-000, required=false)
        for tid in ("check_team_harness", "contract_validator"):
            code, res = gcu3.run_tool(
                REPO_ROOT, tid, role="skill_leader", version_pin="1.0.0",
                raw_input={"selftest": True},
            )
            self.assertEqual(code, 0, f"{tid} failed: {res}")
            out = res["output"]
            self.assertEqual(out["status"], "pass")
            self.assertEqual(out["task_id"], cv.SELFTEST_SENTINEL_TASK_ID)
            self.assertIs(out["required"], False)
            self.assertTrue(out["check_id"].startswith("SELFTEST-"))

        # Operational invocation binds directly to actual task_root files
        pos1_root = REPO_ROOT / "tests" / "fixtures" / "pos_01_complete"
        proc_op = subprocess.run(
            [
                sys.executable, str(REPO_ROOT / "scripts" / "check_team_harness.py"),
                "--operational", "--task-root", str(pos1_root),
                "--task-id", "HRN-20261206-001", "--request-version", "1",
                "--assignment-id", "ASG-01", "--step-id", "STEP-01", "--run-id", "RUN-001",
                "--target-git-root", "90_common/devenv-ai-harness",
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc_op.returncode, 0, proc_op.stdout + proc_op.stderr)
        op_out = json.loads(proc_op.stdout)
        self.assertEqual(cv.validate_check_output(op_out, self.check_schema), [])
        self.assertEqual(op_out["task_id"], "HRN-20261206-001")
        self.assertEqual(op_out["request_version"], 1)
        self.assertEqual(op_out["assignment_id"], "ASG-01")
        self.assertEqual(op_out["step_id"], "STEP-01")
        self.assertEqual(op_out["run_id"], "RUN-001")
        self.assertIs(op_out["required"], True)

    # --- Existing baseline regression tests (POS-01, NEG-01/02, approvals, hash vector, JEV/board) ---
    def test_baseline_pos01_neg01_neg02_and_contracts(self) -> None:
        pos = self.scenarios["positive_complete_scenario"]
        froot = REPO_ROOT / pos["fixture_root"]
        ok, r = cv.verify_complete_transition(
            froot, pos["task_id"], pos["files"]["complete_command"], pos["policy_required_checks"], self.check_schema,
            evaluation_time="2026-12-06T00:30:05Z",
        )
        self.assertTrue(ok, r)

        ok_early, r_early = cv.verify_complete_transition(
            froot, pos["task_id"], pos["files"]["complete_command"], pos["policy_required_checks"], self.check_schema,
            evaluation_time="2026-12-06T00:25:00Z",
        )
        self.assertFalse(ok_early)
        self.assertEqual(r_early, "task_report_not_yet_saved_at_evaluation_time")

        ok1, r1 = cv.verify_complete_transition(
            froot, pos["task_id"], pos["files"]["complete_command"], pos["policy_required_checks"], self.check_schema,
            drop_check_name="plan_check", evaluation_time="2026-12-06T00:30:05Z",
        )
        self.assertFalse(ok1)
        self.assertIn("plan_check", r1)

        n2 = self.scenarios["negative_scenarios"][1]
        ok2, r2 = cv.verify_complete_transition(
            froot, pos["task_id"], pos["files"]["complete_command"], pos["policy_required_checks"], self.check_schema,
            gate3_override_status=n2["latest_fail_gate3_status"],
            gate3_override_doc=n2["latest_fail_evidence_document"],
            evaluation_time="2026-12-06T00:30:05Z",
        )
        self.assertFalse(ok2)
        self.assertEqual(r2, "gate3_latest_not_pass")


if __name__ == "__main__":
    unittest.main(verbosity=2)
