#!/usr/bin/env python3
"""6.2 jev_eval.py — Judgment Hierarchy Executor (Jev -> Microsoft-Decision-1.1 -> MAI Code 2 3-Vote Ensemble).

Single writer for runs/<run_id>/jev/<trial_id>.jev.yml (README.md §3, §6.4, C8):
- Runs egress_guard.py BEFORE any external route transport; blocked egress -> route_status='blocked_egress',
  selected_value=null, model_judgment_held=true, and ZERO outbound transport calls.
- Respects config/model-policy.yml approvals (company_approved / configured); never uses M365 Copilot.
- On below_threshold -> selected_value=null (fixed), top_candidate_hint optional, threshold_met=false.
- Validates output via contract_validator.validate_jev_doc before persisting.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import yaml

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import contract_validator as cv  # noqa: E402
import egress_guard as eg  # noqa: E402


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def evaluate_judgment(
    *,
    repo_root: pathlib.Path,
    task_root: pathlib.Path,
    task_id: str,
    request_version: int,
    assignment_id: str,
    run_id: str,
    trial_id: str,
    question_type: str,
    candidate_values: List[str],
    fact_input_refs: List[str],
    payload_for_model: Dict[str, Any],
    policy_path: Optional[pathlib.Path] = None,
    transport_fn: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], pathlib.Path, int]:
    """Run typed judgment through hierarchy and persist <trial_id>.jev.yml. Returns (jev_doc, path, external_calls_made)."""
    repo_root = repo_root.resolve()
    task_root = task_root.resolve()
    pol_p = policy_path or (repo_root / "config" / "model-policy.yml")
    policy = cv.load_yaml_strict(pol_p)
    tiers = sorted(policy.get("tiers", []), key=lambda t: int(t.get("order", 99)))

    # 1. Fail-closed Egress Guard FIRST (0 external calls if blocked!)
    eg_res = eg.inspect_outbound_payload(payload_for_model, enforce_no_pm_free_text=True)
    external_calls = 0

    route_diag: Dict[str, str] = {}
    for t in tiers:
        m = str(t.get("method"))
        if not t.get("company_approved", False):
            route_diag[m] = "prohibited_unapproved"
        elif not t.get("configured", False):
            route_diag[m] = "prohibited_unconfigured"
        else:
            route_diag[m] = "not_run" if not eg_res["allowed"] else "unattempted"

    jev_doc: Dict[str, Any] = {
        "schema_version": "1.0",
        "trial_id": trial_id,
        "task_id": task_id,
        "request_version": int(request_version),
        "assignment_id": assignment_id,
        "run_id": run_id,
        "evaluated_at": _utc_now(),
        "question_type": question_type,
        "candidate_values": list(candidate_values),
        "fact_input_refs": list(fact_input_refs),
        "pm_free_text_included": False,
        "egress_check": {
            "checked_at": eg_res["checked_at"],
            "status": eg_res["status"],
            "blocked": bool(eg_res["blocked"]),
        },
        "route_diagnostics": route_diag,
        "method": "none",
        "model_name": "none",
        "model_version": "none",
        "route_status": "all_unavailable",
        "calibrated": False,
        "calibration_evidence_ref": None,
        "probability": None,
        "vote_agreement": None,
        "selected_value": None,
        "top_candidate_hint": None,
        "threshold_met": False,
        "model_judgment_held": True,
    }

    if not eg_res["allowed"]:
        jev_doc["method"] = "none"
        jev_doc["route_status"] = "blocked_egress"
        jev_doc["model_judgment_held"] = True
    else:
        for tier in tiers:
            method = str(tier.get("method"))
            if not tier.get("company_approved", False):
                route_diag[method] = "prohibited_unapproved"
                continue
            if not tier.get("configured", False):
                route_diag[method] = "prohibited_unconfigured"
                continue
            if transport_fn is None:
                route_diag[method] = "route_error"
                continue

            if method in {"jev", "decision"}:
                try:
                    external_calls += 1
                    resp = transport_fn(method, {"question_type": question_type, "candidates": candidate_values, "facts": payload_for_model})
                    route_diag[method] = "ok"
                    top1 = float(resp.get("top1_confidence", 0.0))
                    margin = float(resp.get("margin_top2", 0.0))
                    cand = resp.get("candidate")
                    cal_ref = resp.get("calibration_evidence_ref")
                    cal_state: Any = True if cal_ref else "unverified"
                    min_t1 = float(tier.get("min_top1_confidence", 0.70))
                    min_mg = float(tier.get("min_margin_top2", 0.15))

                    jev_doc["method"] = method
                    jev_doc["model_name"] = str(tier.get("model_name"))
                    jev_doc["model_version"] = str(resp.get("model_version") or "1.0")
                    jev_doc["calibrated"] = cal_state
                    jev_doc["calibration_evidence_ref"] = cal_ref if cal_ref else None
                    jev_doc["probability"] = {"top1_confidence": top1, "margin_top2": margin}
                    jev_doc["vote_agreement"] = None

                    if cand not in candidate_values:
                        route_diag[method] = "route_error"
                        jev_doc["route_status"] = "route_error"
                        jev_doc["probability"] = None
                        jev_doc["selected_value"] = None
                        jev_doc["top_candidate_hint"] = None
                        jev_doc["threshold_met"] = False
                        jev_doc["model_judgment_held"] = False
                        continue
                    if top1 >= min_t1 and margin >= min_mg:
                        jev_doc["route_status"] = "ok"
                        jev_doc["selected_value"] = cand
                        jev_doc["top_candidate_hint"] = None
                        jev_doc["threshold_met"] = True
                        jev_doc["model_judgment_held"] = False
                    else:
                        # Below threshold -> NEVER set selected_value; do NOT silently fall back to another route!
                        jev_doc["route_status"] = "below_threshold"
                        jev_doc["selected_value"] = None
                        jev_doc["top_candidate_hint"] = cand if cand in candidate_values else None
                        jev_doc["threshold_met"] = False
                        jev_doc["model_judgment_held"] = False
                    break
                except Exception:
                    route_diag[method] = "route_error"
                    continue

            elif method == "ensemble":
                votes_req = int(tier.get("votes_required", 3))
                votes: List[str] = []
                route_err = False
                for _ in range(votes_req):
                    try:
                        external_calls += 1
                        resp = transport_fn("ensemble", {"question_type": question_type, "candidates": candidate_values, "facts": payload_for_model})
                        v = resp.get("candidate")
                        if v not in candidate_values:
                            route_err = True
                            break
                        votes.append(v)
                    except Exception:
                        route_err = True
                        break
                if route_err or len(votes) < votes_req:
                    route_diag["ensemble"] = "route_error"
                    continue
                route_diag["ensemble"] = "ok"
                counts = Counter(votes)
                best_cand, best_cnt = counts.most_common(1)[0]
                ratio = round(best_cnt / float(votes_req), 4)
                jev_doc["method"] = "ensemble"
                jev_doc["model_name"] = str(tier.get("model_name"))
                jev_doc["model_version"] = "vm-copilot-cli"
                jev_doc["calibrated"] = False
                jev_doc["calibration_evidence_ref"] = None
                jev_doc["probability"] = None
                jev_doc["vote_agreement"] = {
                    "matched_votes": int(best_cnt),
                    "total_votes": votes_req,
                    "agreement_ratio": ratio,
                }
                if best_cnt == votes_req:
                    jev_doc["route_status"] = "ok"
                    jev_doc["selected_value"] = best_cand
                    jev_doc["top_candidate_hint"] = None
                    jev_doc["threshold_met"] = True
                    jev_doc["model_judgment_held"] = False
                else:
                    jev_doc["route_status"] = "below_threshold"
                    jev_doc["selected_value"] = None
                    jev_doc["top_candidate_hint"] = best_cand
                    jev_doc["threshold_met"] = False
                    jev_doc["model_judgment_held"] = False
                break

    jerrs = cv.validate_jev_doc(jev_doc)
    if jerrs:
        raise ValueError(f"Generated jev.yml violated contract: {'; '.join(jerrs)}")

    out_path = task_root / ".agents" / ".tasks" / task_id / "runs" / run_id / "jev" / f"{trial_id}.jev.yml"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(yaml.safe_dump(jev_doc, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return jev_doc, out_path, external_calls


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="GCU3 JEV Hierarchy Evaluator (6.2)")
    parser.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT))
    parser.add_argument("--task-root", required=True)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--request-version", type=int, default=1)
    parser.add_argument("--assignment-id", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--trial-id", default="TRIAL-01")
    parser.add_argument("--question-type", default="result_classification")
    parser.add_argument("--candidates-json", required=True)
    parser.add_argument("--facts-json", required=True)
    args = parser.parse_args(argv)

    facts_obj = json.loads(args.facts_json)
    cands = json.loads(args.candidates_json)
    jdoc, out_p, calls = evaluate_judgment(
        repo_root=pathlib.Path(args.repo_root),
        task_root=pathlib.Path(args.task_root),
        task_id=args.task_id,
        request_version=args.request_version,
        assignment_id=args.assignment_id,
        run_id=args.run_id,
        trial_id=args.trial_id,
        question_type=args.question_type,
        candidate_values=cands,
        fact_input_refs=[],
        payload_for_model=facts_obj,
        transport_fn=None,
    )
    print(json.dumps({"ok": True, "jev_path": str(out_p), "route_status": jdoc["route_status"], "external_calls": calls}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
