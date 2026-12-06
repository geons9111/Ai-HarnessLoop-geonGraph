#!/usr/bin/env python3
"""5.7 stop_gate.py — Gate 3 Reviewer (Executed by PMO, Separated from PM Completed Decision)."""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import contract_validator as cv  # noqa: E402
import pmo  # noqa: E402


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def execute_gate3(
    *,
    repo_root: pathlib.Path,
    task_root: pathlib.Path,
    task_id: str,
    req_doc: Optional[Dict[str, Any]] = None,
    st_doc: Optional[Dict[str, Any]] = None,
    policy_required_checks: Optional[List[str]] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Evaluate Gate 3 across required runs & checks and emit gate3-evidence JSON (NEVER sets completed)."""
    repo_root = repo_root.resolve()
    task_root = task_root.resolve()
    task_dir = task_root / ".agents" / ".tasks" / task_id
    req_doc = req_doc or cv.load_yaml_strict(task_dir / "task-request.yml")
    st_doc = st_doc or cv.load_yaml_strict(task_dir / "status.yml")
    policy_checks = set(policy_required_checks or ["scope_and_lint"])
    req_ver = int(req_doc["request_version"])

    check_schema = json.loads((repo_root / "templates" / "check.schema.json").read_text(encoding="utf-8"))

    findings: List[Dict[str, Any]] = []
    expected_keys: set[Tuple[str, str]] = set()
    needed_by_key: Dict[Tuple[str, str], set[str]] = {}
    for asg in req_doc.get("assignments", []):
        if not asg.get("required", True):
            continue
        aid = asg["assignment_id"]
        pp = task_dir / "assignments" / aid / "task-plan.yml"
        if not pp.is_file():
            findings.append({"severity": "error", "code": "MISSING_REQUIRED_ASSIGNMENT_PLAN", "message": f"Required assignment {aid} missing task-plan.yml"})
            continue
        pdoc = cv.load_yaml_strict(pp)
        req_steps = [st for st in pdoc.get("steps", []) if st.get("required", True)]
        if not req_steps:
            findings.append({"severity": "error", "code": "NO_REQUIRED_STEPS_IN_ASSIGNMENT", "message": f"Required assignment {aid} defines no required steps"})
        for st in req_steps:
            sid = st["step_id"]
            expected_keys.add((aid, sid))
            needed_by_key[(aid, sid)] = set(policy_checks) | set(st.get("verification", {}).get("checks", []))

    crs = st_doc.get("current_result_set") or {}
    req_runs = crs.get("required_runs") or []
    # Validate run_status == 'passed' and facts_verified is True on EVERY required run (AGY-REV-S6-02)
    all_runs_passed = all(
        isinstance(r, dict) and r.get("run_status") == "passed" and r.get("facts_verified") is True
        for r in req_runs
    )
    rs_hash = cv.compute_result_set_hash(req_runs, expected_required_keys=expected_keys) if (expected_keys and all_runs_passed and not findings) else None
    recorded_hash = crs.get("result_set_hash")

    evaluated_runs: List[Dict[str, Any]] = []
    evaluated_checks: List[Dict[str, Any]] = []
    scope_ok = True
    lint_ok = True
    review_ok = True
    jev_ok = True
    jev_required = bool(req_doc.get("jev_required") is True)
    referenced_jev_paths: List[str] = []
    for doc_name in ("judgment.yml", "task-report.yml"):
        dp = task_dir / doc_name
        if dp.is_file():
            try:
                ddoc = cv.load_yaml_strict(dp)
                for jref in ddoc.get("jev_records") or []:
                    if isinstance(jref, str) and jref.strip():
                        referenced_jev_paths.append(jref.strip())
                    elif isinstance(jref, dict) and isinstance(jref.get("path"), str) and jref["path"].strip():
                        referenced_jev_paths.append(jref["path"].strip())
            except Exception as exc:
                jev_ok = False
                findings.append({"severity": "error", "code": "JEV_REF_PARSE_ERROR", "message": f"{doc_name}: {exc}"})
    if referenced_jev_paths:
        jev_required = True

    if rs_hash is None or recorded_hash != rs_hash:
        scope_ok = False
        review_ok = False
        findings.append({"severity": "error", "code": "RESULT_SET_HASH_MISMATCH_OR_INCOMPLETE", "message": f"Computed result_set_hash={rs_hash!r} vs status.yml={recorded_hash!r} (or run_status!=passed/pending_rerun)"})
    else:
        for r in req_runs:
            aid, sid, rid = r["assignment_id"], r["step_id"], r["run_id"]
            res_p = task_dir / "runs" / rid / "result.yml"
            if not res_p.is_file():
                findings.append({"severity": "error", "code": "MISSING_RESULT_FILE", "message": f"Missing {res_p}"})
                scope_ok = False
                continue
            actual_sha = cv.file_raw_sha256(res_p)
            if actual_sha != r.get("result_sha256"):
                findings.append({"severity": "error", "code": "RESULT_SHA_MISMATCH", "message": f"{aid}:{sid}:{rid} raw SHA-256 mismatch"})
                review_ok = False
                continue
            evaluated_runs.append({"assignment_id": aid, "step_id": sid, "run_id": rid, "result_sha256": actual_sha})
            res_doc = cv.load_yaml_strict(res_p)
            facts = res_doc.get("facts") or {}
            if facts.get("run_status") != "passed" or facts.get("facts_verified") is not True:
                scope_ok = False
                review_ok = False
                findings.append({"severity": "error", "code": "RESULT_FACT_NOT_PASSED", "message": f"{aid}:{sid}:{rid} facts.run_status={facts.get('run_status')!r}, facts_verified={facts.get('facts_verified')!r}"})
            if facts.get("scope_violation_detected"):
                scope_ok = False
                findings.append({"severity": "error", "code": "SCOPE_VIOLATION", "message": f"{aid}:{sid}:{rid} scope_violation_detected"})
            if not res_doc.get("claims", {}).get("handoff_present"):
                review_ok = False
                findings.append({"severity": "error", "code": "HANDOFF_MISSING", "message": f"{aid}:{sid}:{rid} missing handoff.yml"})

            refs = {c.get("check_name"): c for c in res_doc["facts"].get("check_refs", []) if isinstance(c, dict)}
            for cname in sorted(needed_by_key.get((aid, sid), set())):
                ref = refs.get(cname)
                if not ref or ref.get("status") != "pass":
                    lint_ok = False
                    findings.append({"severity": "error", "code": "MISSING_REQUIRED_CHECK", "message": f"{aid}:{sid}:{cname} missing or failed"})
                    continue
                cp = task_root / ref["path"]
                if not cp.is_file():
                    lint_ok = False
                    findings.append({"severity": "error", "code": "CHECK_FILE_MISSING", "message": ref["path"]})
                    continue
                cobj = json.loads(cp.read_text(encoding="utf-8"))
                cerrs = cv.validate_check_output(cobj, check_schema)
                if cerrs or cobj.get("status") != "pass" or (
                    cobj.get("task_id"), cobj.get("request_version"), cobj.get("assignment_id"), cobj.get("step_id"), cobj.get("run_id"), cobj.get("check_name")
                ) != (task_id, req_ver, aid, sid, rid, cname):
                    lint_ok = False
                    findings.append({"severity": "error", "code": "CHECK_INVALID_OR_ATTRIBUTION_MISMATCH", "message": f"{aid}:{sid}:{cname}"})
                    continue
                evaluated_checks.append({
                    "check_name": cname, "assignment_id": aid, "step_id": sid, "run_id": rid, "status": "pass", "path": ref["path"]
                })

    def _has_symlink_in_chain(path: pathlib.Path, stop_at: pathlib.Path) -> bool:
        cur = path
        while True:
            if cur.is_symlink():
                return True
            if cur == stop_at or cur.parent == cur:
                break
            cur = cur.parent
        return False

    # Unified canonical path & attribution verification for BOTH auto-discovered and explicitly referenced JEV files
    def _verify_jev_record(
        raw_path: pathlib.Path,
        *,
        label: str,
        runs_root_res: pathlib.Path,
        evaluated_pairs: Set[Tuple[str, str]],
        expected_pair: Optional[Tuple[str, str]] = None,
    ) -> Optional[pathlib.Path]:
        nonlocal jev_ok
        if _has_symlink_in_chain(raw_path, task_dir):
            jev_ok = False
            findings.append({"severity": "error", "code": "JEV_PATH_OUTSIDE_TASK_RUNS", "message": f"Symlinked JEV path forbidden: {label}"})
            return None
        jp_res = raw_path.resolve()
        try:
            jp_res.relative_to(runs_root_res)
        except ValueError:
            jev_ok = False
            findings.append({"severity": "error", "code": "JEV_PATH_OUTSIDE_TASK_RUNS", "message": f"JEV path outside task runs dir: {label}"})
            return None
        if not jp_res.name.endswith(".jev.yml"):
            jev_ok = False
            findings.append({"severity": "error", "code": "JEV_PATH_OUTSIDE_TASK_RUNS", "message": f"JEV record must end with .jev.yml: {label}"})
            return None
        if not jp_res.is_file():
            jev_ok = False
            findings.append({"severity": "error", "code": "MISSING_REQUIRED_JEV_RECORD", "message": f"JEV record missing: {label}"})
            return None
        try:
            jdoc = cv.load_yaml_strict(jp_res)
        except Exception as exc:
            jev_ok = False
            findings.append({"severity": "error", "code": "JEV_GATE_FAIL", "message": f"{label}: {exc}"})
            return None
        jerrs = cv.validate_jev_doc(jdoc)
        if jerrs or jdoc.get("egress_check", {}).get("blocked"):
            jev_ok = False
            findings.append({"severity": "error", "code": "JEV_GATE_FAIL", "message": f"{label}: {jerrs or 'blocked_egress'}"})
            return None
        j_aid = jdoc.get("assignment_id")
        j_rid = jdoc.get("run_id")
        expected_run_jev_dir = (runs_root_res / str(j_rid) / "jev").resolve()
        if (
            jdoc.get("task_id") != task_id
            or jdoc.get("request_version") != req_ver
            or (j_aid, j_rid) not in evaluated_pairs
            or (expected_pair is not None and (j_aid, j_rid) != expected_pair)
            or jp_res.parent != expected_run_jev_dir
        ):
            jev_ok = False
            findings.append({"severity": "error", "code": "JEV_ATTRIBUTION_MISMATCH", "message": f"{label}: JEV attribution/location mismatch for {task_id}:v{req_ver}"})
            return None
        return jp_res

    task_root_res = task_root.resolve()
    task_dir_res = task_dir.resolve()
    runs_dir = task_dir / "runs"
    runs_root_res = runs_dir.resolve()
    runs_root_trusted = True
    try:
        task_dir_res.relative_to(task_root_res)
        runs_root_res.relative_to(task_dir_res)
    except ValueError:
        runs_root_trusted = False
    if _has_symlink_in_chain(task_dir, task_root) or runs_dir.is_symlink() or runs_root_res != (task_dir_res / "runs"):
        runs_root_trusted = False

    evaluated_pairs: Set[Tuple[str, str]] = {(er["assignment_id"], er["run_id"]) for er in evaluated_runs}
    verified_jev_paths: Set[pathlib.Path] = set()

    if not runs_root_trusted:
        jev_ok = False
        findings.append({
            "severity": "error",
            "code": "JEV_PATH_OUTSIDE_TASK_RUNS",
            "message": f"Task runs root is symlinked or escapes task_dir: {runs_dir}",
        })
    else:
        for er in evaluated_runs:
            aid_r, rid_r = er["assignment_id"], er["run_id"]
            jev_dir = runs_dir / rid_r / "jev"
            if _has_symlink_in_chain(jev_dir, runs_dir):
                jev_ok = False
                findings.append({"severity": "error", "code": "JEV_PATH_OUTSIDE_TASK_RUNS", "message": f"Symlinked JEV dir forbidden: {jev_dir}"})
                continue
            if jev_dir.is_dir():
                for jp in sorted(jev_dir.glob("*.jev.yml")):
                    verified = _verify_jev_record(
                        jp,
                        label=jp.name,
                        runs_root_res=runs_root_res,
                        evaluated_pairs=evaluated_pairs,
                        expected_pair=(aid_r, rid_r),
                    )
                    if verified is not None:
                        verified_jev_paths.add(verified)

        if jev_required:
            for ref_p in referenced_jev_paths:
                ref_norm = ref_p.replace("\\", "/")
                if pathlib.PurePosixPath(ref_norm).is_absolute() or ".." in pathlib.PurePosixPath(ref_norm).parts:
                    jev_ok = False
                    findings.append({"severity": "error", "code": "JEV_PATH_OUTSIDE_TASK_RUNS", "message": f"Invalid JEV path syntax: {ref_p}"})
                    continue
                verified_ref = _verify_jev_record(
                    task_root / ref_norm,
                    label=ref_p,
                    runs_root_res=runs_root_res,
                    evaluated_pairs=evaluated_pairs,
                )
                if verified_ref is not None:
                    verified_jev_paths.add(verified_ref)
            if not verified_jev_paths:
                jev_ok = False
                findings.append({"severity": "error", "code": "MISSING_REQUIRED_JEV_RECORD", "message": "Task requires JEV evidence (jev_required=true) but no valid attributed *.jev.yml records exist"})

    overall = "pass" if (not findings and scope_ok and lint_ok and review_ok and jev_ok) else "fail"
    ev_id = f"GATE3-{int(time.time())}-{uuid.uuid4().hex[:4]}"
    executed_at = _utc_now()
    ev_doc: Dict[str, Any] = {
        "schema_version": "1.0",
        "evidence_id": ev_id,
        "task_id": task_id,
        "request_version": req_ver,
        "result_set_hash": rs_hash,
        "executed_by": "pmo",
        "tool_id": "stop_gate",
        "tool_version": "1.0.0",
        "executed_at": executed_at,
        "overall_status": overall,
        "note": "Gate3 PASS is review evidence only; PMO checks gate3_latest + 6 conditions in README §6.2 before completed.",
        "checks": {
            "scope": "pass" if scope_ok else "fail",
            "jev_gate": "pass" if jev_ok else "fail",
            "review_claim": "pass" if review_ok else "fail",
            "lint": "pass" if lint_ok else "fail",
        },
        "evaluated_runs": evaluated_runs,
        "evaluated_checks": evaluated_checks,
        "findings": findings,
    }
    ev_path = task_dir / "evidence" / f"gate3-{ev_id}.json"
    pmo.atomic_write_text(ev_path, json.dumps(ev_doc, indent=2, ensure_ascii=False) + "\n")
    st_doc["gate3_latest"] = {
        "evidence_id": ev_id,
        "request_version": req_ver,
        "result_set_hash": rs_hash,
        "overall_status": overall,
        "executed_at": executed_at,
    }
    return (overall == "pass"), f"gate3_{overall}:{ev_id}", ev_doc


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="5.7 stop_gate.py — Gate 3 Evidence Generator")
    parser.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT))
    parser.add_argument("--task-root", required=True)
    parser.add_argument("--task-id", required=True)
    args = parser.parse_args(argv)
    ok, msg, ev = execute_gate3(repo_root=pathlib.Path(args.repo_root), task_root=pathlib.Path(args.task_root), task_id=args.task_id)
    print(json.dumps({"ok": ok, "message": msg, "evidence_id": ev["evidence_id"], "overall_status": ev["overall_status"]}, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
