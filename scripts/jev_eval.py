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
import os
import pathlib
import sys
import urllib.error
import urllib.request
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


def _user_config_dir() -> pathlib.Path:
    return pathlib.Path.home() / ".config" / "ai-harness"


def load_typesafe_api_key() -> Optional[str]:
    """Load TypeSafe API key from environment or ~/.config/ai-harness/jev.env (never from Git repo)."""
    for env_name in ("TYPESAFE_API_KEY", "JEV_API_KEY"):
        val = os.environ.get(env_name, "").strip()
        if val:
            return val
    env_file = _user_config_dir() / "jev.env"
    if not env_file.is_file():
        return None
    for raw_line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() in ("TYPESAFE_API_KEY", "JEV_API_KEY"):
            cleaned = v.strip().strip('"').strip("'")
            if cleaned:
                return cleaned
    return None


def resolve_default_policy_path(repo_root: pathlib.Path, *, live: bool = False) -> pathlib.Path:
    """Resolve model-policy path: HARNESS_JEV_POLICY > local user policy (when live) > repo default."""
    env_pol = os.environ.get("HARNESS_JEV_POLICY", "").strip()
    if env_pol:
        p = pathlib.Path(env_pol).expanduser()
        if p.is_file():
            return p
    if live:
        local_pol = _user_config_dir() / "model-policy.local.yml"
        if local_pol.is_file():
            return local_pol
    return repo_root / "config" / "model-policy.yml"


def _extract_choice_metrics(
    *,
    candidates: List[str],
    choice_val: Any,
    confidence_val: Any,
    probabilities: Any,
    model_version: str,
) -> Dict[str, Any]:
    probs: Dict[str, float] = {}
    if isinstance(probabilities, dict):
        for k, v in probabilities.items():
            try:
                probs[str(k)] = float(v)
            except (TypeError, ValueError):
                pass
    cand_probs = [probs[c] for c in candidates if c in probs]
    prob_values = sorted(cand_probs if cand_probs else list(probs.values()), reverse=True)
    top1 = float(confidence_val) if confidence_val is not None else (prob_values[0] if prob_values else 0.0)
    margin = (prob_values[0] - prob_values[1]) if len(prob_values) >= 2 else (prob_values[0] if prob_values else top1)
    return {
        "candidate": choice_val,
        "top1_confidence": round(max(0.0, min(1.0, top1)), 6),
        "margin_top2": round(max(0.0, min(1.0, margin)), 6),
        "model_version": model_version,
        "calibration_evidence_ref": None,
    }


def create_typesafe_jev_transport(
    *,
    api_key: Optional[str] = None,
    model: str = "jev-latest",
    endpoint: str = "https://api.typesafe.ai/v1/systemone",
    timeout_sec: float = 30.0,
) -> Callable[[str, Dict[str, Any]], Dict[str, Any]]:
    """Create live TypeSafe AI Jev transport using official typesafe_sdk or HTTPS fallback."""

    def _transport(method: str, req: Dict[str, Any]) -> Dict[str, Any]:
        if method != "jev":
            raise RuntimeError(f"unsupported_live_method:{method}")
        key = (api_key or load_typesafe_api_key() or "").strip()
        if not key:
            raise RuntimeError("typesafe_api_key_missing")

        candidates = [str(c) for c in (req.get("candidates") or [])]
        if not candidates:
            raise ValueError("candidates_required")
        state = json.dumps(req.get("facts", {}), ensure_ascii=False, sort_keys=True)
        qtype = str(req.get("question_type") or "judgment")
        instructions = f"Select the best outcome for {qtype} based strictly on the structured facts."
        criteria = {c: c for c in candidates}

        try:
            from typesafe_sdk import Choice, TypeSafeClient
        except ImportError:
            Choice = None
            TypeSafeClient = None

        if TypeSafeClient is not None and Choice is not None:
            with TypeSafeClient(api_key=key, timeout=timeout_sec) as client:
                resp = client.system_one(
                    model=model,
                    state=state,
                    questions={"judgment": Choice(instructions=instructions, criteria=criteria)},
                )
            ans = resp.answers["judgment"]
            return _extract_choice_metrics(
                candidates=candidates,
                choice_val=getattr(ans, "choice", None),
                confidence_val=getattr(ans, "confidence", None),
                probabilities=getattr(ans, "probabilities", None),
                model_version=str(getattr(resp, "model", None) or model),
            )

        body = json.dumps({
            "model": model,
            "state": state,
            "questions": {
                "judgment": {
                    "type": "choice",
                    "instructions": instructions,
                    "criteria": criteria,
                }
            },
        }).encode("utf-8")
        http_req = urllib.request.Request(
            endpoint,
            data=body,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(http_req, timeout=timeout_sec) as http_resp:
                data = json.loads(http_resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"typesafe_http_error:{exc.code}") from None
        ans_d = (data.get("answers") or {}).get("judgment") or {}
        return _extract_choice_metrics(
            candidates=candidates,
            choice_val=ans_d.get("choice"),
            confidence_val=ans_d.get("confidence"),
            probabilities=ans_d.get("probabilities"),
            model_version=str(data.get("model") or model),
        )

    return _transport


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
    parser.add_argument("--policy", default=None)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--model", default="jev-latest")
    args = parser.parse_args(argv)

    repo_root = pathlib.Path(args.repo_root)
    pol_path = pathlib.Path(args.policy) if args.policy else resolve_default_policy_path(repo_root, live=args.live)
    transport_fn = create_typesafe_jev_transport(model=args.model) if args.live else None

    facts_obj = json.loads(args.facts_json)
    cands = json.loads(args.candidates_json)
    jdoc, out_p, calls = evaluate_judgment(
        repo_root=repo_root,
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
        policy_path=pol_path,
        transport_fn=transport_fn,
    )
    print(json.dumps({
        "ok": True,
        "jev_path": str(out_p),
        "method": jdoc["method"],
        "model_name": jdoc["model_name"],
        "model_version": jdoc["model_version"],
        "route_status": jdoc["route_status"],
        "selected_value": jdoc["selected_value"],
        "probability": jdoc["probability"],
        "external_calls": calls,
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
