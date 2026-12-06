#!/usr/bin/env python3
"""11.5–11.7 l3_improve.py — Failure Taxonomy Classifier, Metrics & L3 Improvement Lifecycle.

Fixes AGY-REV-S7-02 & AGY-REV-S7-05:
- Wraps apply_fn and rerun_fn calls in try/except so exceptions trigger rollback_fn(previous_verified_version)
  and persist status='rolled_back', task_status='waiting_human'.
- Enforces ^RUN-[0-9]{3}$ format, tracks attempted_rerun_ids to forbid reusing failed run_ids,
  and forbids improvement_hrn_task_id == origin_task_id.
"""
from __future__ import annotations

import json
import pathlib
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

import yaml

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import contract_validator as cv  # noqa: E402

RUN_ID_RE = re.compile(r"^RUN-[0-9]{3}$")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def classify_failure(result_doc: Dict[str, Any]) -> str:
    """Classify observed result.yml failure into canonical FailureClass Enum."""
    facts = result_doc.get("facts") or {}
    fc = facts.get("failure_classification")
    if fc in cv.FAILURE_CLASSES:
        return str(fc)
    if facts.get("scope_violation_detected"):
        return "scope_violation"
    rs = facts.get("run_status")
    if rs == "timed_out":
        return "timeout"
    if rs == "boundary_rejected":
        return "scope_violation"
    if rs in {"unobservable", "aborted"}:
        return "process_crash"
    return "invalid_output"


def open_l3_improvement(
    lessons_path: pathlib.Path,
    *,
    lesson_id: str,
    origin_task_id: str,
    origin_run_id: str,
    failure_evidence_ref: str,
    result_doc: Dict[str, Any],
    improvement_hrn_task_id: str,
    previous_verified_version: str,
    candidate_version: str,
    summary: str,
) -> Dict[str, Any]:
    """Create a traceable L3 improvement entry linked to failure evidence."""
    if not improvement_hrn_task_id or improvement_hrn_task_id == origin_task_id:
        raise ValueError("improvement_hrn_task_id MUST be a separate HRN task distinct from origin_task_id")
    data = cv.load_yaml_strict(lessons_path) if lessons_path.is_file() else {"schema_version": "1.0", "task_id": origin_task_id, "lessons": []}
    lessons = data.setdefault("lessons", [])
    taxonomy = classify_failure(result_doc)
    entry = {
        "lesson_id": lesson_id,
        "origin_task_id": origin_task_id,
        "origin_run_id": origin_run_id,
        "failure_evidence_ref": failure_evidence_ref,
        "taxonomy_class": taxonomy,
        "summary": summary,
        "improvement_hrn_task_id": improvement_hrn_task_id,
        "previous_verified_version": previous_verified_version,
        "candidate_version": candidate_version,
        "applied_version": None,
        "status": "pending_isolation",
        "rerun_with_new_run_id": None,
        "attempted_rerun_ids": [origin_run_id],
        "rerun_accepted_under_original_criteria": False,
        "recorded_at": _utc_now(),
    }
    lessons.append(entry)
    lessons_path.parent.mkdir(parents=True, exist_ok=True)
    lessons_path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return entry


def process_l3_decision(
    lessons_path: pathlib.Path,
    *,
    lesson_id: str,
    pm_decision: str,
    isolation_passed: bool,
    new_run_id: Optional[str] = None,
    apply_fn: Optional[Callable[[str], bool]] = None,
    rollback_fn: Optional[Callable[[str], None]] = None,
    rerun_fn: Optional[Callable[[str], bool]] = None,
) -> Dict[str, Any]:
    """Execute PM L3 adoption/rejection/rollback with exception-safe automatic rollback."""
    if pm_decision not in cv.IMPROVEMENT_ADOPTIONS:
        raise ValueError(f"Invalid PM improvement decision: {pm_decision!r}")
    data = cv.load_yaml_strict(lessons_path)
    lessons = data.get("lessons", [])
    entry = next((l for l in lessons if l.get("lesson_id") == lesson_id), None)
    if entry is None:
        raise KeyError(f"Lesson not found: {lesson_id}")

    prev_ver = entry["previous_verified_version"]
    cand_ver = entry["candidate_version"]
    attempted = list(entry.get("attempted_rerun_ids") or [entry.get("origin_run_id")])

    def _do_rollback(reason: str) -> str:
        if rollback_fn is None:
            entry["status"] = "rollback_failed"
            entry["rollback_error"] = "rollback_fn_not_provided"
            entry["rerun_accepted_under_original_criteria"] = False
            entry["rollback_reason"] = reason
            return "waiting_human"
        try:
            rb_res = rollback_fn(prev_ver)
            rb_ok = True if rb_res is None else bool(rb_res)
        except Exception as exc:
            entry["status"] = "rollback_failed"
            entry["rollback_error"] = str(exc)
            entry["rerun_accepted_under_original_criteria"] = False
            entry["rollback_reason"] = reason
            return "waiting_human"
        if not rb_ok:
            entry["status"] = "rollback_failed"
            entry["rollback_error"] = "rollback_returned_false"
            entry["rerun_accepted_under_original_criteria"] = False
            entry["rollback_reason"] = reason
            return "waiting_human"
        entry["status"] = "rolled_back"
        entry["applied_version"] = prev_ver
        entry["rerun_accepted_under_original_criteria"] = False
        entry["rollback_reason"] = reason
        return "waiting_human"

    if pm_decision == "reject" or not isolation_passed:
        entry["status"] = "held_rejected"
        entry["applied_version"] = None
        next_task_status = "waiting_human"
    elif pm_decision == "rollback":
        next_task_status = _do_rollback("explicit_pm_rollback")
    else:  # pm_decision == "adopt" and isolation_passed
        if not new_run_id or not RUN_ID_RE.match(str(new_run_id)):
            raise ValueError(f"Adopted improvement requires valid new_run_id matching ^RUN-[0-9]{{3}}$, got {new_run_id!r}")
        if new_run_id == entry.get("origin_run_id") or new_run_id in attempted:
            raise ValueError(f"Adopted improvement MUST allocate an unused new_run_id (attempted={attempted}): {new_run_id}")
        if apply_fn is None or rerun_fn is None:
            raise ValueError("adopt requires explicit apply_fn and rerun_fn evidence (no default True)")

        try:
            applied_ok = bool(apply_fn(cand_ver))
        except Exception as exc:
            applied_ok = False
            apply_err = str(exc)
        else:
            apply_err = "apply_returned_false"

        if not applied_ok:
            next_task_status = _do_rollback(apply_err)
        else:
            attempted.append(new_run_id)
            entry["attempted_rerun_ids"] = attempted
            entry["rerun_with_new_run_id"] = new_run_id
            try:
                rerun_ok = bool(rerun_fn(new_run_id))
            except Exception as exc:
                rerun_ok = False
                rerun_err = str(exc)
            else:
                rerun_err = "rerun_returned_false"

            if not rerun_ok:
                next_task_status = _do_rollback(rerun_err)
            else:
                entry["status"] = "adopted_verified"
                entry["applied_version"] = cand_ver
                entry["rerun_accepted_under_original_criteria"] = True
                next_task_status = "running"

    lessons_path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return {"lesson": entry, "next_task_status": next_task_status}


def generate_metrics(lessons_path: pathlib.Path, out_path: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    data = cv.load_yaml_strict(lessons_path) if lessons_path.is_file() else {"lessons": []}
    lessons = data.get("lessons") or []
    tax_counts = dict(Counter(str(l.get("taxonomy_class", "unknown")) for l in lessons))
    st_counts = dict(Counter(str(l.get("status", "unknown")) for l in lessons))
    metrics = {
        "schema_version": "1.0",
        "generated_at": _utc_now(),
        "total_lessons": len(lessons),
        "taxonomy_counts": tax_counts,
        "status_counts": st_counts,
        "adopted_verified_count": st_counts.get("adopted_verified", 0),
        "rolled_back_count": st_counts.get("rolled_back", 0),
        "held_rejected_count": st_counts.get("held_rejected", 0),
    }
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(metrics, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return metrics


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="11.5-11.7 l3_improve.py metrics")
    ap.add_argument("--lessons", required=True)
    ap.add_argument("--metrics-out", required=True)
    a = ap.parse_args()
    m = generate_metrics(pathlib.Path(a.lessons), pathlib.Path(a.metrics_out))
    print(json.dumps(m, indent=2))
