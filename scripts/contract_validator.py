#!/usr/bin/env python3
"""GCU3 AI Harness 1.0 Contract Validator (v4.1 canonical, Step 3 v2).

Fixes SOL-S3-01, SOL-S3-02, SOL-S3-04, and self-test/operational context separation:
- Full recursive Draft 2020-12 JSON Schema validator (used by both gcu3 CLI and completion verifier)
- Multi-assignment / multi-step complete transition verification (all 6 conditions + 3-way check cross-check)
- Direct canonical contract lookup for dispatch preconditions (task-request.yml + status.yml)
- Strict separation between --selftest mode and operational task-context validation mode
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import yaml

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import adapter_loader as al  # noqa: E402

try:
    import jsonschema as _jsonschema
except ImportError:
    _jsonschema = None

# Canonical Enum sets (README.md v4.1 §6.5)
REPO_KINDS = {"harness_submodule", "product_root"}
PRIORITIES = {"low", "normal", "high", "critical"}
APPROVAL_STATUSES = {"pending", "approved", "rejected"}
MEMBER_AGENTS = {"implementer", "tester", "reviewer"}
CLAIMED_STATUSES = {"completed", "blocked", "partial", "failed"}
OBSERVED_RUN_STATUSES = {
    "queued",
    "running",
    "passed",
    "failed",
    "timed_out",
    "aborted",
    "boundary_rejected",
    "unobservable",
}
REQUIRED_RUN_STATES = OBSERVED_RUN_STATUSES | {"pending_rerun"}
FAILURE_CLASSES = {
    "tool_missing_restore",
    "env_error",
    "invalid_output",
    "new_tool_required",
    "scope_violation",
    "timeout",
    "process_crash",
}
CHECK_STATUSES = {"pass", "fail", "error", "skipped"}
GATE3_STATUSES = {"pass", "fail", "error"}
LEADER_DECISIONS = {"accept_assignment", "retry_plan", "escalate_to_pm"}
ESCALATION_REASONS = {
    "max_runs_reached",
    "budget_exceeded",
    "scope_expansion_needed",
    "cross_skill_impact",
    "out_of_authority",
    "unresolvable",
}
PM_DECISIONS = {"complete", "rework", "pause_human", "pause_improvement", "abort"}
IMPROVEMENT_ADOPTIONS = {"adopt", "reject", "rollback"}
EGRESS_STATUSES = {"pass", "blocked_sensitive", "blocked_guard_error"}
JUDGMENT_METHODS = {"jev", "decision", "ensemble", "none"}
ROUTE_STATUSES = {
    "ok",
    "prohibited_unapproved",
    "prohibited_unconfigured",
    "route_error",
    "below_threshold",
    "blocked_egress",
    "all_unavailable",
}
TASK_STATUSES = {
    "draft",
    "queued",
    "running",
    "waiting_human",
    "paused_budget",
    "paused_improvement",
    "aborted",
    "completed",
}
PM_CLIENTS = {"antigravity", "github_copilot"}
ASSIGNMENT_STATUSES = {
    "assigned",
    "planning",
    "running",
    "verifying",
    "escalated",
    "completed",
    "aborted",
}
RESERVATION_STATES = {"reserved", "dispatched", "finished", "cancelled"}
RESERVATION_AUTHORIZERS = {"pm", "skill_leader"}
SENDER_ROLES = {"pm", "skill_leader", "runner"}
INBOX_ACTIONS = {
    "submit_request",
    "submit_plan",
    "run_step",
    "approve_rerun",
    "execute_gate3",
    "request_complete",
    "pause_task",
    "resume_task",
    "abort_task",
    "handover",
}
TOOL_ORIGIN_KINDS = {"local_internal", "web_acquired"}
TOOL_APPROVAL_STATUSES = {
    "discovered",
    "sandbox_approved",
    "sandbox_failed",
    "registered",
    "rejected",
    "revoked",
}
TOOL_SIDE_EFFECTS = {"none", "local_read_only", "scoped_write"}
DECLARED_STEP_STATUSES = {"pending", "in_progress", "submitted", "blocked"}
ISSUE_VERIFICATIONS = {"open", "verified_closed", "escalated"}
JUDGMENT_ONLY_MODELS = {"jev", "microsoft-decision-1.1", "mai-code-2", "m365-copilot"}

SHA256_RE = re.compile(r"^sha256:([0-9a-f]{64})$")
TASK_ID_RE = re.compile(r"^HRN-[0-9]{8}-[0-9]{3}$")
SELFTEST_SENTINEL_TASK_ID = "HRN-00000000-000"


class DuplicateKeyError(ValueError):
    """Raised when a YAML mapping contains duplicate keys."""


class UniqueKeyLoader(yaml.SafeLoader):
    """YAML SafeLoader that rejects duplicate mapping keys."""


def _construct_mapping_no_dups(loader: UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False) -> Dict[Any, Any]:
    mapping: Dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise DuplicateKeyError(f"Duplicate YAML key: {key!r}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping_no_dups)


def load_yaml_strict(path: pathlib.Path) -> Dict[str, Any]:
    data = yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueKeyLoader)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected YAML mapping root")
    return data


def is_placeholder_sha256(value: Optional[str]) -> bool:
    if not isinstance(value, str):
        return True
    m = SHA256_RE.match(value)
    if not m:
        return True
    return len(set(m.group(1))) == 1


def file_raw_sha256(path: pathlib.Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _matches_json_type(value: Any, expected: Any) -> bool:
    if isinstance(expected, list):
        return any(_matches_json_type(value, t) for t in expected)
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return False


SUPPORTED_SCHEMA_KEYWORDS = {
    "$schema", "$id", "title", "description", "default",
    "type", "const", "enum", "minLength", "maxLength", "pattern",
    "minimum", "maximum", "required", "properties", "additionalProperties", "items",
}


def validate_json_schema(instance: Any, schema: Dict[str, Any], path: str = "$") -> List[str]:
    """Strict recursive Draft 2020-12 JSON Schema validator (SOL-S3-02).

    Fails closed if an unknown schema keyword is encountered when jsonschema is unavailable.
    """
    if path == "$" and _jsonschema is not None:
        _jsonschema.Draft202012Validator.check_schema(schema)
        v = _jsonschema.Draft202012Validator(schema)
        return [f"{'.'.join(str(p) for p in e.absolute_path) or '$'}: {e.message}" for e in v.iter_errors(instance)]

    unsupported = set(schema.keys()) - SUPPORTED_SCHEMA_KEYWORDS
    if unsupported:
        raise ValueError(f"{path}: unsupported JSON Schema keyword(s) in fallback validator: {sorted(unsupported)}")

    errs: List[str] = []
    if "type" in schema:
        if not _matches_json_type(instance, schema["type"]):
            return [f"{path}: expected type {schema['type']!r}, got {type(instance).__name__}"]

    if "const" in schema:
        if instance != schema["const"] or type(instance) is not type(schema["const"]):
            errs.append(f"{path}: expected const {schema['const']!r}, got {instance!r}")

    if "enum" in schema:
        if not any(instance == opt and type(instance) is type(opt) for opt in schema["enum"]):
            errs.append(f"{path}: value {instance!r} not in enum {schema['enum']!r}")

    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errs.append(f"{path}: string length {len(instance)} < minLength {schema['minLength']}")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            errs.append(f"{path}: string length {len(instance)} > maxLength {schema['maxLength']}")
        if "pattern" in schema and re.search(schema["pattern"], instance) is None:
            errs.append(f"{path}: string {instance!r} does not match pattern {schema['pattern']!r}")

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errs.append(f"{path}: value {instance} < minimum {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            errs.append(f"{path}: value {instance} > maximum {schema['maximum']}")

    if isinstance(instance, dict):
        props = schema.get("properties", {})
        for req_key in schema.get("required", []):
            if req_key not in instance:
                errs.append(f"{path}: missing required key {req_key!r}")
        if schema.get("additionalProperties") is False:
            extra = set(instance.keys()) - set(props.keys())
            if extra:
                errs.append(f"{path}: additionalProperties not allowed: {sorted(extra)}")
        for k, v in instance.items():
            if k in props:
                errs.extend(validate_json_schema(v, props[k], f"{path}.{k}"))

    if isinstance(instance, list) and "items" in schema and isinstance(schema["items"], dict):
        for i, item in enumerate(instance):
            errs.extend(validate_json_schema(item, schema["items"], f"{path}[{i}]"))

    return errs


def validate_check_output(instance: Any, schema: Dict[str, Any]) -> List[str]:
    """Validate a check.json object strictly against templates/check.schema.json."""
    return validate_json_schema(instance, schema)


def validate_tool_input(instance: Any, schema: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    """Validate tool input against input_schema_ref and apply declared defaults."""
    if not isinstance(instance, dict):
        return ["$: tool input must be a JSON object"], {}
    normalized = dict(instance)
    for k, spec in schema.get("properties", {}).items():
        if k not in normalized and isinstance(spec, dict) and "default" in spec:
            normalized[k] = spec["default"]
    errs = validate_json_schema(normalized, schema)
    return errs, normalized


def compute_result_set_hash(
    runs: Iterable[Dict[str, Any]],
    expected_required_keys: Optional[Set[Tuple[str, str]]] = None,
) -> Optional[str]:
    """Compute canonical result_set_hash per README.md v4.1 §4.2."""
    seen: Set[Tuple[str, str]] = set()
    entries: List[Tuple[str, str, str, str]] = []
    for r in runs:
        aid = r.get("assignment_id")
        sid = r.get("step_id")
        rid = r.get("run_id")
        rsha = r.get("result_sha256")
        if not all(isinstance(x, str) and x for x in (aid, sid, rid, rsha)):
            return None
        if not SHA256_RE.match(rsha):
            return None
        key = (aid, sid)
        if key in seen:
            return None
        seen.add(key)
        entries.append((aid, sid, rid, rsha))
    if expected_required_keys is not None and seen != expected_required_keys:
        return None
    if not entries:
        return None
    entries.sort(key=lambda x: (x[0], x[1]))
    serialized = "".join(f"{a}:{s}:{rn}:{h}\n" for a, s, rn, h in entries).encode("utf-8")
    return "sha256:" + hashlib.sha256(serialized).hexdigest()


def validate_task_request(data: Dict[str, Any], requires_approval_policy: bool = False) -> List[str]:
    errs: List[str] = []
    for k in (
        "schema_version", "task_id", "request_version", "target_git_root", "target_repo_kind",
        "purpose", "read_scope", "write_scope", "acceptance", "prohibited",
        "priority", "budget", "required_approvals", "assignments", "answers",
    ):
        if k not in data:
            errs.append(f"task-request missing key: {k}")
    if errs:
        return errs
    if data["target_repo_kind"] not in REPO_KINDS:
        errs.append(f"invalid target_repo_kind: {data['target_repo_kind']!r}")
    if data["priority"] not in PRIORITIES:
        errs.append(f"invalid priority: {data['priority']!r}")
    approvals = data["required_approvals"]
    if not isinstance(approvals, list):
        errs.append("required_approvals must be a list")
    else:
        if requires_approval_policy and len(approvals) == 0:
            errs.append("required_approvals cannot be empty when pre-approval is mandatory")
        for i, ap in enumerate(approvals):
            if not isinstance(ap, dict):
                errs.append(f"required_approvals[{i}] must be object")
                continue
            st = ap.get("status")
            if st not in APPROVAL_STATUSES:
                errs.append(f"required_approvals[{i}].status invalid: {st!r}")
            if st == "approved":
                for fk in ("approved_by", "approved_at", "target_task_id", "approved_scope", "approval_evidence_ref"):
                    if not ap.get(fk):
                        errs.append(f"required_approvals[{i}].{fk} required when approved")
                if ap.get("target_task_id") and ap["target_task_id"] != data["task_id"]:
                    errs.append(f"required_approvals[{i}].target_task_id mismatch with task_id")
    return errs


def validate_task_plan(data: Dict[str, Any]) -> List[str]:
    errs: List[str] = []
    for k in ("schema_version", "task_id", "request_version", "assignment_id", "plan_version", "limits", "steps"):
        if k not in data:
            errs.append(f"task-plan missing key: {k}")
    if errs:
        return errs
    if not _is_pos_int(data.get("request_version")):
        errs.append(f"task-plan.request_version must be integer >= 1, got {data.get('request_version')!r}")
    if not _is_pos_int(data.get("plan_version")):
        errs.append(f"task-plan.plan_version must be integer >= 1, got {data.get('plan_version')!r}")
    if data["limits"].get("max_runs", 999) > 4:
        errs.append("L1 limits.max_runs cannot exceed 4 (1 initial + max 3 retries)")
    for i, step in enumerate(data["steps"]):
        if step.get("member_agent") not in MEMBER_AGENTS:
            errs.append(f"steps[{i}].member_agent invalid: {step.get('member_agent')!r}")
        norm_model = re.sub(r"[\s_]+", "-", str(step.get("model", "")).strip().lower())
        if norm_model in JUDGMENT_ONLY_MODELS:
            errs.append(f"steps[{i}].model misuses judgment-only model: {step.get('model')!r}")
    return errs


def validate_result_doc(data: Dict[str, Any]) -> List[str]:
    errs: List[str] = []
    for k in ("schema_version", "task_id", "request_version", "assignment_id", "step_id", "run_id", "facts", "claims"):
        if k not in data:
            errs.append(f"result.yml missing key: {k}")
    if errs:
        return errs
    facts = data["facts"]
    rs = facts.get("run_status")
    if rs not in OBSERVED_RUN_STATUSES:
        errs.append(f"result.yml facts.run_status must be ObservedRunStatus (no pending_rerun): {rs!r}")
    if rs == "passed":
        if facts.get("failure_classification") is not None:
            errs.append("passed run must have failure_classification: null")
        if facts.get("facts_verified") is not True:
            errs.append("passed run must have facts_verified: true")
    elif rs in {"failed", "timed_out", "aborted", "boundary_rejected", "unobservable"}:
        if facts.get("failure_classification") not in FAILURE_CLASSES:
            errs.append(f"non-passed run requires valid failure_classification: {facts.get('failure_classification')!r}")
    if rs in {"boundary_rejected", "unobservable"} and facts.get("exit_code") is not None:
        errs.append(f"{rs} must have exit_code: null")
    return errs


def validate_board_doc(data: Dict[str, Any]) -> List[str]:
    errs: List[str] = []
    for k in ("schema_version", "task_id", "request_version", "assignment_id", "absolute_rules_ref", "declared_plan", "observed_actuals", "issues"):
        if k not in data:
            errs.append(f"board.yml missing key: {k}")
    if errs:
        return errs
    if data["observed_actuals"].get("updated_by") != "pmo":
        errs.append("board.yml observed_actuals.updated_by must be 'pmo'")
    for i, item in enumerate(data["declared_plan"].get("items", [])):
        if item.get("declared_status") not in DECLARED_STEP_STATUSES:
            errs.append(f"board declared_plan.items[{i}].declared_status invalid")
    for i, item in enumerate(data["observed_actuals"].get("items", [])):
        if item.get("observed_status") not in OBSERVED_RUN_STATUSES:
            errs.append(f"board observed_actuals.items[{i}].observed_status must be ObservedRunStatus")
    for i, iss in enumerate(data.get("issues", [])):
        if iss.get("verification_result") not in ISSUE_VERIFICATIONS:
            errs.append(f"board issues[{i}].verification_result invalid")
    return errs


def validate_jev_doc(data: Dict[str, Any]) -> List[str]:
    errs: List[str] = []
    if data.get("pm_free_text_included") is not False:
        errs.append("jev.yml pm_free_text_included must be false")
    eg_st = data.get("egress_check", {}).get("status")
    method = data.get("method")
    rst = data.get("route_status")
    cal = data.get("calibrated")
    prob = data.get("probability")
    vote = data.get("vote_agreement")
    sel = data.get("selected_value")
    held = data.get("model_judgment_held")
    tmet = data.get("threshold_met")

    if eg_st not in EGRESS_STATUSES:
        errs.append(f"invalid egress_check.status: {eg_st!r}")
    if method not in JUDGMENT_METHODS:
        errs.append(f"invalid method: {method!r}")
    if rst not in ROUTE_STATUSES:
        errs.append(f"invalid route_status: {rst!r}")
    if not (isinstance(cal, bool) or cal == "unverified"):
        errs.append(f"invalid calibrated type/value: {cal!r}")
    if cal is True and not data.get("calibration_evidence_ref"):
        errs.append("calibrated: true requires non-null calibration_evidence_ref")

    if eg_st != "pass":
        if not (method == "none" and rst == "blocked_egress" and sel is None and held is True and tmet is False):
            errs.append("egress failure must set method=none, route_status=blocked_egress, selected_value=null, model_judgment_held=true")
    elif rst == "all_unavailable":
        if not (method == "none" and sel is None and held is True and prob is None and vote is None):
            errs.append("all_unavailable must set method=none, selected_value=null, model_judgment_held=true")
    elif rst == "below_threshold":
        if sel is not None or tmet is not False:
            errs.append("below_threshold must fix selected_value=null and threshold_met=false")
    elif rst == "ok":
        if method in {"jev", "decision"}:
            if not isinstance(prob, dict) or vote is not None or cal is False:
                errs.append("jev/decision ok requires probability object, vote_agreement=null, calibrated in {true,'unverified'}")
        elif method == "ensemble":
            if cal is not False or prob is not None or not isinstance(vote, dict):
                errs.append("ensemble ok requires calibrated=false, probability=null, vote_agreement object")
    return errs


def validate_tool_manifest(
    data: Dict[str, Any],
    repo_root: Optional[pathlib.Path] = None,
    enforce_real_hash: bool = False,
) -> List[str]:
    errs: List[str] = []
    for k in ("schema_version", "tool_id", "version", "source", "approval", "invocation"):
        if k not in data:
            errs.append(f"tool-manifest missing key: {k}")
    if errs:
        return errs
    src = data["source"]
    appr = data["approval"]
    inv = data["invocation"]
    if src.get("origin_kind") not in TOOL_ORIGIN_KINDS:
        errs.append("invalid source.origin_kind")
    if appr.get("status") not in TOOL_APPROVAL_STATUSES:
        errs.append("invalid approval.status")
    if inv.get("permissions", {}).get("side_effects") not in TOOL_SIDE_EFFECTS:
        errs.append("invalid invocation.permissions.side_effects")
    if not isinstance(inv.get("executable"), str) or not isinstance(inv.get("args"), list):
        errs.append("invocation must separate executable (string) and args (list)")
    if enforce_real_hash and is_placeholder_sha256(src.get("sha256")):
        errs.append("placeholder sha256 rejected in operational registration")
    if repo_root is not None:
        in_ref = repo_root / inv.get("input_schema_ref", "")
        out_ref = repo_root / inv.get("output_schema_ref", "")
        if not in_ref.is_file():
            errs.append(f"input_schema_ref does not exist: {inv.get('input_schema_ref')}")
        if not out_ref.is_file():
            errs.append(f"output_schema_ref does not exist: {inv.get('output_schema_ref')}")
    return errs


def _is_pos_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 1


def _is_nonneg_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _is_nonempty_str(v: Any) -> bool:
    return isinstance(v, str) and len(v) > 0


def check_dispatch_allowed_from_contracts(
    reservation: Dict[str, Any],
    task_request: Dict[str, Any],
    status_doc: Dict[str, Any],
) -> Tuple[bool, str]:
    """Check common dispatch preconditions + role authority directly against canonical contracts (SOL-S3-04).

    Fail-closed: validates presence, types, and allowed enums of all required fields BEFORE comparing
    (prevents None==None matches and 0-default masking of missing usage/budget/status fields).
    """
    if not isinstance(reservation, dict) or not isinstance(task_request, dict) or not isinstance(status_doc, dict):
        return False, "invalid_contract_document_type"

    # Required integer versions (reject missing/None/bool/<=0)
    r_req_ver = reservation.get("request_version")
    st_req_ver = status_doc.get("request_version")
    tr_req_ver = task_request.get("request_version")
    if not (_is_pos_int(r_req_ver) and _is_pos_int(st_req_ver) and _is_pos_int(tr_req_ver)):
        return False, "common_precondition_failed:missing_or_invalid_request_version"
    if r_req_ver != st_req_ver or r_req_ver != tr_req_ver:
        return False, "common_precondition_failed:request_version_mismatch"

    # Required task_status enum
    t_status = status_doc.get("task_status")
    if t_status not in TASK_STATUSES:
        return False, "common_precondition_failed:missing_or_invalid_task_status"
    if t_status != "running":
        return False, "common_precondition_failed:task_status_not_running"

    # Lookup target assignment in both task-request.yml and status.yml
    aid = reservation.get("assignment_id")
    if not _is_nonempty_str(aid):
        return False, "common_precondition_failed:missing_assignment_id"
    if not isinstance(task_request.get("assignments"), list) or not isinstance(status_doc.get("assignments"), list):
        return False, "common_precondition_failed:missing_assignments_list"
    req_asg = next((a for a in task_request["assignments"] if isinstance(a, dict) and a.get("assignment_id") == aid), None)
    st_asg = next((a for a in status_doc["assignments"] if isinstance(a, dict) and a.get("assignment_id") == aid), None)
    if req_asg is None or st_asg is None:
        return False, f"common_precondition_failed:assignment_not_found:{aid}"

    # Required assignment status & plan_version (reject missing status!)
    asg_status = st_asg.get("status")
    if asg_status not in ASSIGNMENT_STATUSES:
        return False, "common_precondition_failed:missing_or_invalid_assignment_status"
    if asg_status in {"aborted", "completed"}:
        return False, "common_precondition_failed:assignment_not_active"

    r_plan_ver = reservation.get("plan_version")
    st_plan_ver = st_asg.get("plan_version")
    if not (_is_pos_int(r_plan_ver) and _is_pos_int(st_plan_ver)):
        return False, "common_precondition_failed:missing_or_invalid_plan_version"
    if r_plan_ver != st_plan_ver:
        return False, "common_precondition_failed:plan_version_mismatch"

    # Required budget & usage dicts and numeric counters (NO 0-default fallback!)
    budget = task_request.get("budget")
    usage = status_doc.get("usage")
    if not isinstance(budget, dict) or not isinstance(usage, dict):
        return False, "common_precondition_failed:missing_budget_or_usage"
    max_wall = budget.get("max_wall_minutes")
    max_runs_total = budget.get("max_runs_total")
    wall_elapsed = usage.get("wall_minutes_elapsed")
    runs_total = usage.get("runs_total")
    if not (_is_pos_int(max_wall) and _is_pos_int(max_runs_total) and _is_nonneg_int(wall_elapsed) and _is_nonneg_int(runs_total)):
        return False, "common_precondition_failed:missing_or_invalid_budget_usage_counters"
    if wall_elapsed >= max_wall:
        return False, "common_precondition_failed:wall_time_limit_exceeded"
    if runs_total >= max_runs_total:
        return False, "common_precondition_failed:total_runs_budget_exceeded"

    # Required L1 per-assignment counters (NO fallback!)
    runs_used = st_asg.get("runs_used")
    st_max_runs = st_asg.get("max_runs")
    req_asg_budget = req_asg.get("budget")
    req_max_runs = req_asg_budget.get("max_runs") if isinstance(req_asg_budget, dict) else None
    if not (_is_nonneg_int(runs_used) and _is_pos_int(st_max_runs) and _is_pos_int(req_max_runs)):
        return False, "common_precondition_failed:missing_or_invalid_l1_run_counters"
    effective_max_runs = min(st_max_runs, req_max_runs, 4)
    if runs_used >= effective_max_runs:
        return False, "common_precondition_failed:l1_run_limit_exceeded"

    # Role-specific authority check (fail-closed on missing lease fields — NO None==None!)
    role = reservation.get("authorized_by_role")
    if role == "pm":
        pl = status_doc.get("pm_lease")
        if not isinstance(pl, dict):
            return False, "missing_pm_lease_in_status"
        r_lid, r_ep, r_sid, r_cli = (
            reservation.get("lease_id"),
            reservation.get("lease_epoch"),
            reservation.get("sender_id"),
            reservation.get("sender_client"),
        )
        p_lid, p_ep, p_sid, p_cli = (
            pl.get("lease_id"),
            pl.get("lease_epoch"),
            pl.get("holder_session_id"),
            pl.get("holder_client"),
        )
        if not (
            _is_nonempty_str(r_lid) and _is_pos_int(r_ep) and _is_nonempty_str(r_sid) and r_cli in PM_CLIENTS
            and _is_nonempty_str(p_lid) and _is_pos_int(p_ep) and _is_nonempty_str(p_sid) and p_cli in PM_CLIENTS
        ):
            return False, "missing_or_invalid_pm_lease_fields"
        if (r_lid, r_ep, r_sid, r_cli) != (p_lid, p_ep, p_sid, p_cli):
            return False, "stale_pm_lease_4field_mismatch_on_reserved_dispatch"
    elif role == "skill_leader":
        if any(reservation.get(k) is not None for k in ("lease_id", "lease_epoch", "sender_id", "sender_client")):
            return False, "leader_reservation_must_not_carry_pm_lease"
        leader_skill = reservation.get("leader_skill")
        req_skill = req_asg.get("skill_name")
        if not _is_nonempty_str(leader_skill) or not _is_nonempty_str(req_skill) or leader_skill != req_skill:
            return False, "leader_skill_missing_or_mismatch"
    else:
        return False, f"invalid_authorized_by_role:{role}"
    return True, "ok"


def check_dispatch_allowed(reservation: Dict[str, Any], current_status: Dict[str, Any]) -> Tuple[bool, str]:
    """Compatibility wrapper for flat status dicts used in contract_scenarios.json fixtures."""
    if "assignments" in current_status and "usage" in current_status:
        # Already canonical status_doc; synthesize minimal task_request if not passed separately
        raise TypeError("Use check_dispatch_allowed_from_contracts(reservation, task_request, status_doc) for canonical docs")
    synth_req = {
        "request_version": current_status["request_version"],
        "budget": {
            "max_wall_minutes": 120 if current_status.get("within_budget", True) else 10,
            "max_runs_total": 12 if current_status.get("within_budget", True) else 1,
        },
        "assignments": [
            {
                "assignment_id": reservation["assignment_id"],
                "skill_name": current_status.get("assigned_leader_skill", "design-leader"),
                "budget": {"max_runs": current_status.get("max_runs", 4)},
            }
        ],
    }
    synth_st = {
        "request_version": current_status["request_version"],
        "task_status": current_status["task_status"],
        "pm_lease": current_status["pm_lease"],
        "usage": {
            "wall_minutes_elapsed": 15 if current_status.get("within_budget", True) else 15,
            "runs_total": current_status.get("runs_used", 1),
        },
        "assignments": [
            {
                "assignment_id": reservation["assignment_id"],
                "status": current_status["assignment_status"],
                "plan_version": current_status["plan_version"],
                "runs_used": current_status["runs_used"],
                "max_runs": current_status["max_runs"],
            }
        ],
    }
    return check_dispatch_allowed_from_contracts(reservation, synth_req, synth_st)


def recover_reservation_on_restart(
    reservation: Dict[str, Any],
    current_status: Dict[str, Any],
    observed_env: Dict[str, Any],
    *,
    task_request: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    """Pure recovery decision function per README.md v4.1 §5.1(5).

    Note: Unit tests assert the returned decision string; .pmo.lock serialization and
    real 0/1 process spawn are verified in Step 4/5 runner/PMO integration tests.
    """
    st = reservation["state"]
    if st in {"finished", "cancelled"}:
        return "noop", "terminal_state"
    if st == "reserved":
        if task_request is not None:
            ok, reason = check_dispatch_allowed_from_contracts(reservation, task_request, current_status)
        else:
            ok, reason = check_dispatch_allowed(reservation, current_status)
        if ok:
            return "dispatch_once", "recheck_passed"
        return "cancel_without_launching", reason
    if st == "dispatched":
        if reservation.get("worker_ref"):
            return "attach_observer", "already_dispatched_with_worker_ref"
        if observed_env.get("live_process_with_run_token") and observed_env.get("runner_pid_present"):
            return "backfill_worker_ref_and_attach_observer", "live_process_identified_by_run_token"
        if observed_env.get("result_yml_present"):
            return "ingest_existing_result", "result_already_written"
        return "emit_unobservable_failure_result", "unknown_spawn_outcome_no_auto_relaunch"
    return "error", f"unknown_reservation_state:{st}"


def verify_complete_transition(
    fixture_root: pathlib.Path,
    task_id: str,
    complete_command_rel: str,
    policy_required_checks: List[str],
    check_schema: Dict[str, Any],
    *,
    gate3_override_status: Optional[Dict[str, Any]] = None,
    gate3_override_doc: Optional[Dict[str, Any]] = None,
    drop_check_name: Optional[str] = None,
    requires_approval_policy: bool = False,
    evaluation_time: Optional[str] = None,
) -> Tuple[bool, str]:
    """Verify all 6 mechanical completion conditions across ALL required assignments and steps (SOL-S3-01).

    Reads actual files under <fixture_root>/.agents/.tasks/<task_id>/:
    - task-request.yml, status.yml, inbox/<cmd>.yml, judgment.yml, task-report.yml
    - assignments/<assignment_id>/task-plan.yml for EVERY required assignment
    - runs/<run_id>/result.yml for EVERY required (assignment_id, step_id)
    - 3-way check cross-check: result.yml:facts.check_refs <-> gate3:evaluated_checks <-> disk *.check.json
    """
    task_prefix = f".agents/.tasks/{task_id}"
    troot = fixture_root / ".agents" / ".tasks" / task_id

    req = load_yaml_strict(troot / "task-request.yml")
    st = load_yaml_strict(troot / "status.yml")
    cmd = load_yaml_strict(fixture_root / complete_command_rel)
    jdg = load_yaml_strict(troot / "judgment.yml")
    rep = load_yaml_strict(troot / "task-report.yml")

    req_errs = validate_task_request(req, requires_approval_policy=requires_approval_policy)
    if req_errs:
        return False, f"task_request_invalid:{';'.join(req_errs)}"

    req_ver = req["request_version"]
    if req.get("task_id") != task_id or st.get("task_id") != task_id:
        return False, "task_id_mismatch"
    if st.get("request_version") != req_ver or st.get("current_result_set", {}).get("request_version") != req_ver:
        return False, "status_request_version_mismatch"
    if st.get("task_status") != "running":
        return False, f"invalid_task_status_for_complete:{st.get('task_status')}"

    # Discover all required (assignment_id, step_id), plan_versions, and required check names from ALL required assignment plans
    expected_tgr = req.get("target_git_root")
    status_asg_by_id = {
        a["assignment_id"]: a
        for a in st.get("assignments", [])
        if isinstance(a, dict) and isinstance(a.get("assignment_id"), str)
    }
    expected_keys: Set[Tuple[str, str]] = set()
    needed_checks_by_key: Dict[Tuple[str, str], Set[str]] = {}
    expected_plan_ver_by_asg: Dict[str, int] = {}
    for asg in req["assignments"]:
        if not asg.get("required", True):
            continue
        aid = asg["assignment_id"]
        st_asg = status_asg_by_id.get(aid)
        if st_asg is None:
            return False, f"missing_status_assignment:{aid}"
        plan_path = troot / "assignments" / aid / "task-plan.yml"
        if not plan_path.is_file():
            return False, f"missing_task_plan:{aid}"
        plan = load_yaml_strict(plan_path)
        plan_errs = validate_task_plan(plan)
        if plan_errs:
            return False, f"task_plan_invalid:{aid}:{';'.join(plan_errs)}"
        if plan.get("task_id") != task_id or plan.get("request_version") != req_ver or plan.get("assignment_id") != aid:
            return False, f"task_plan_context_mismatch:{aid}"
        p_ver = plan.get("plan_version")
        st_p_ver = st_asg.get("plan_version")
        if not (_is_pos_int(p_ver) and _is_pos_int(st_p_ver)) or p_ver != st_p_ver:
            return False, f"plan_version_mismatch_plan_vs_status:{aid}"
        expected_plan_ver_by_asg[aid] = p_ver
        for step in plan["steps"]:
            if not step.get("required", True):
                continue
            sid = step["step_id"]
            key = (aid, sid)
            if key in expected_keys:
                return False, f"duplicate_required_step:{aid}:{sid}"
            expected_keys.add(key)
            needed_checks_by_key[key] = set(policy_required_checks) | set(step.get("verification", {}).get("checks", []))

    if not expected_keys:
        return False, "no_required_steps_defined"

    # Condition 1: every required (assignment_id, step_id) has a passed, facts_verified result.yml matching raw SHA-256
    req_runs = st["current_result_set"]["required_runs"]
    runs_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    result_docs_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for r in req_runs:
        key = (r["assignment_id"], r["step_id"])
        if key in runs_by_key:
            return False, f"duplicate_required_run:{key[0]}:{key[1]}"
        runs_by_key[key] = r
        if r.get("run_status") != "passed" or r.get("facts_verified") is not True:
            return False, f"run_not_passed_or_unverified:{key[0]}:{key[1]}"
        rid = r["run_id"]
        res_path = troot / "runs" / rid / "result.yml"
        if not res_path.is_file():
            return False, f"missing_result_file:{rid}"
        res_doc = load_yaml_strict(res_path)
        res_errs = validate_result_doc(res_doc)
        if res_errs:
            return False, f"result_invalid:{rid}:{';'.join(res_errs)}"
        if (res_doc["task_id"], res_doc["request_version"], res_doc["assignment_id"], res_doc["step_id"], res_doc["run_id"]) != (
            task_id, req_ver, key[0], key[1], rid
        ):
            return False, f"result_attribution_mismatch:{rid}"
        if expected_tgr and res_doc.get("target_git_root") != expected_tgr:
            return False, f"result_target_git_root_mismatch:{rid}"
        if res_doc.get("plan_version") != expected_plan_ver_by_asg.get(key[0]):
            return False, f"plan_version_mismatch_result_vs_plan:{key[0]}:{rid}"
        if res_doc["facts"]["run_status"] != "passed" or res_doc["facts"]["facts_verified"] is not True:
            return False, f"result_doc_not_passed:{rid}"
        actual_res_sha = file_raw_sha256(res_path)
        if r["result_sha256"] != actual_res_sha:
            return False, f"raw_result_sha_mismatch:{rid}"
        result_docs_by_key[key] = res_doc

    rs_hash = compute_result_set_hash(req_runs, expected_required_keys=expected_keys)
    if rs_hash is None or rs_hash != st["current_result_set"]["result_set_hash"]:
        return False, "result_set_hash_mismatch"

    # Condition 3 (load gate3_latest early for 3-way check cross-verification)
    gl = gate3_override_status if gate3_override_status is not None else st.get("gate3_latest")
    if not gl or gl.get("overall_status") != "pass":
        return False, "gate3_latest_not_pass"
    if gl.get("request_version") != req_ver or gl.get("result_set_hash") != rs_hash:
        return False, "gate3_latest_version_or_hash_mismatch"

    g3_path = troot / "evidence" / f"gate3-{gl['evidence_id']}.json"
    if gate3_override_doc is not None:
        g3 = gate3_override_doc
    else:
        if not g3_path.is_file():
            return False, f"gate3_evidence_file_missing:{gl['evidence_id']}"
        g3 = json.loads(g3_path.read_text(encoding="utf-8"))

    if (
        g3.get("task_id") != task_id
        or g3.get("evidence_id") != gl["evidence_id"]
        or g3.get("request_version") != req_ver
        or g3.get("overall_status") != "pass"
        or g3.get("result_set_hash") != rs_hash
    ):
        return False, "gate3_doc_context_or_status_mismatch"

    s_req = {(r["assignment_id"], r["step_id"], r["run_id"], r["result_sha256"]) for r in req_runs}
    s_ev = {(r["assignment_id"], r["step_id"], r["run_id"], r["result_sha256"]) for r in g3.get("evaluated_runs", [])}
    if s_req != s_ev or compute_result_set_hash(g3["evaluated_runs"], expected_required_keys=expected_keys) != rs_hash:
        return False, "gate3_runs_or_hash_mismatch"

    # Condition 2: 3-way required checks verification (result.yml:check_refs <-> gate3:evaluated_checks <-> disk *.check.json)
    g3_checks_map: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    for c in g3.get("evaluated_checks", []):
        if drop_check_name and c.get("check_name") == drop_check_name:
            continue
        ck = (c["assignment_id"], c["step_id"], c["run_id"], c["check_name"])
        if ck in g3_checks_map:
            return False, f"duplicate_gate3_evaluated_check:{ck[0]}:{ck[1]}:{ck[2]}:{ck[3]}"
        g3_checks_map[ck] = c

    for key in sorted(expected_keys):
        aid, sid = key
        rid = runs_by_key[key]["run_id"]
        res_doc = result_docs_by_key[key]
        res_refs_map: Dict[str, Dict[str, Any]] = {}
        for ref in res_doc["facts"].get("check_refs", []):
            if drop_check_name and ref.get("check_name") == drop_check_name:
                continue
            cname = ref["check_name"]
            if cname in res_refs_map:
                return False, f"duplicate_result_check_ref:{aid}:{sid}:{cname}"
            res_refs_map[cname] = ref

        for chk_name in sorted(needed_checks_by_key[key]):
            # 1) Must exist in result.yml: facts.check_refs with status=pass
            ref_entry = res_refs_map.get(chk_name)
            if not ref_entry or ref_entry.get("status") != "pass":
                return False, f"missing_or_failed_result_check_ref:{aid}:{sid}:{chk_name}"
            # 2) Must exist in gate3_evidence: evaluated_checks with matching attribution & status=pass
            g3_entry = g3_checks_map.get((aid, sid, rid, chk_name))
            if not g3_entry or g3_entry.get("status") != "pass":
                return False, f"missing_or_failed_gate3_check:{aid}:{sid}:{chk_name}"
            if g3_entry.get("path") != ref_entry.get("path"):
                return False, f"check_path_mismatch_between_result_and_gate3:{aid}:{sid}:{chk_name}"
            # 3) Must exist on disk, pass check.schema.json, and match (task_id, req_ver, aid, sid, rid, chk_name)
            chk_path = fixture_root / ref_entry["path"]
            if not chk_path.is_file():
                return False, f"missing_check_file_on_disk:{ref_entry['path']}"
            try:
                cobj = json.loads(chk_path.read_text(encoding="utf-8"))
            except Exception:
                return False, f"invalid_check_json:{ref_entry['path']}"
            cerrs = validate_check_output(cobj, check_schema)
            if cerrs:
                return False, f"check_schema_invalid:{chk_name}:{';'.join(cerrs)}"
            if (
                cobj["task_id"], cobj["request_version"], cobj["assignment_id"],
                cobj["step_id"], cobj["run_id"], cobj["check_name"], cobj["status"]
            ) != (task_id, req_ver, aid, sid, rid, chk_name, "pass"):
                return False, f"check_attribution_or_status_mismatch:{aid}:{sid}:{chk_name}"
            if expected_tgr and cobj.get("target_git_root") != expected_tgr:
                return False, f"check_target_git_root_mismatch:{aid}:{sid}:{chk_name}"

    for ap in req["required_approvals"]:
        if ap.get("status") != "approved":
            return False, "approval_not_approved"

    # Condition 4: judgment matches task_id, request_version, result_set_hash, gate3_latest.evidence_id
    if (
        jdg.get("task_id") != task_id
        or jdg.get("decision") != "complete"
        or jdg.get("request_version") != req_ver
        or jdg.get("result_set_hash") != rs_hash
        or jdg.get("gate3_evidence_id") != gl["evidence_id"]
    ):
        return False, "judgment_mismatch"

    # Condition 5: complete command & judgment authority + command context/payload_ref match (SOL-S3-01)
    pl = st["pm_lease"]
    pl_tuple = (pl["lease_id"], pl["lease_epoch"], pl["holder_session_id"], pl["holder_client"])
    if cmd.get("task_id") != task_id or cmd.get("request_version") != req_ver:
        return False, "cmd_task_or_request_version_mismatch"
    if cmd.get("sender_role") != "pm" or cmd.get("action") != "request_complete":
        return False, "cmd_sender_role_or_action_invalid"
    expected_jdg_ref = f"{task_prefix}/judgment.yml"
    if cmd.get("payload_ref") != expected_jdg_ref:
        return False, "cmd_payload_ref_mismatch"
    if cmd.get("expected_result_set_hash") != rs_hash:
        return False, "cmd_result_set_hash_mismatch"
    if (cmd.get("lease_id"), cmd.get("lease_epoch"), cmd.get("sender_id"), cmd.get("sender_client")) != pl_tuple:
        return False, "cmd_lease_mismatch"
    if (jdg.get("lease_id"), jdg.get("lease_epoch"), jdg.get("sender_id"), jdg.get("sender_client")) != pl_tuple:
        return False, "jdg_lease_mismatch"

    # Condition 6: task-report saved for identical task_id, request_version, result_set_hash, gate3_latest.evidence_id
    if (
        rep.get("task_id") != task_id
        or rep.get("request_version") != req_ver
        or rep.get("result_set_hash") != rs_hash
        or rep.get("gate3_evidence_id") != gl["evidence_id"]
    ):
        return False, "task_report_mismatch"
    if evaluation_time is not None and evaluation_time < rep["reported_at"]:
        return False, "task_report_not_yet_saved_at_evaluation_time"

    return True, "ok"


def _emit_check_json(
    *,
    status: str,
    summary: str,
    checked_files: int,
    findings: List[Dict[str, Any]],
    duration_ms: int,
    selftest_mode: bool,
    task_id: str,
    request_version: int,
    assignment_id: str,
    step_id: str,
    run_id: str,
    target_git_root: str,
) -> Dict[str, Any]:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    prefix = "SELFTEST-CONTRACT" if selftest_mode else "CHK-CONTRACT"
    return {
        "schema_version": "1.0",
        "check_id": f"{prefix}-{int(time.time())}",
        "check_name": "contract_validator",
        "tool_id": "contract_validator",
        "tool_version": "1.0.0",
        "task_id": SELFTEST_SENTINEL_TASK_ID if selftest_mode else task_id,
        "request_version": 1 if selftest_mode else request_version,
        "assignment_id": "ASG-00" if selftest_mode else assignment_id,
        "step_id": "STEP-00" if selftest_mode else step_id,
        "run_id": "RUN-000" if selftest_mode else run_id,
        "target_git_root": target_git_root or ".",
        "executed_at": now,
        "status": status,
        "required": False if selftest_mode else True,
        "summary": summary,
        "metrics": {
            "duration_ms": duration_ms,
            "checked_files": checked_files,
            "errors": sum(1 for f in findings if f["severity"] == "error"),
            "warnings": sum(1 for f in findings if f["severity"] == "warning"),
        },
        "findings": findings,
    }


def run_selftest(repo_root: pathlib.Path, *, target_git_root: Optional[str] = None) -> Tuple[int, Dict[str, Any]]:
    t0 = time.monotonic()
    effective_tgr = target_git_root or str(al.load_adapter(repo_root).get("harness_rel") or ".")
    findings: List[Dict[str, Any]] = []
    checked = 0
    tdir = repo_root / "templates"
    check_schema = json.loads((tdir / "check.schema.json").read_text(encoding="utf-8"))

    for rel, fn in (
        ("templates/task-request.yml", lambda d: validate_task_request(d)),
        ("templates/task-plan.yml", validate_task_plan),
        ("templates/result.yml", validate_result_doc),
        ("templates/board.yml", validate_board_doc),
        ("templates/jev.yml", validate_jev_doc),
        ("templates/tool-manifest.yml", lambda d: validate_tool_manifest(d, repo_root=repo_root)),
    ):
        checked += 1
        doc = load_yaml_strict(repo_root / rel)
        for msg in fn(doc):
            findings.append({"severity": "error", "code": "CONTRACT_ERROR", "message": msg, "path": rel, "line": None})

    checked += 1
    for msg in validate_check_output(json.loads((tdir / "check.json").read_text(encoding="utf-8")), check_schema):
        findings.append({"severity": "error", "code": "SCHEMA_ERROR", "message": msg, "path": "templates/check.json", "line": None})

    # Verify runnable POS-01 fixture on disk
    scens = json.loads((repo_root / "tests" / "fixtures" / "contract_scenarios.json").read_text(encoding="utf-8"))
    pos = scens["positive_complete_scenario"]
    checked += 1
    ok, reason = verify_complete_transition(
        repo_root / pos["fixture_root"],
        pos["task_id"],
        pos["files"]["complete_command"],
        pos["policy_required_checks"],
        check_schema,
        evaluation_time="2026-12-06T00:30:05Z",
    )
    if not ok:
        findings.append({"severity": "error", "code": "POS01_FAILED", "message": reason, "path": pos["fixture_root"], "line": None})

    dur = max(0, int((time.monotonic() - t0) * 1000))
    status = "pass" if not findings else "fail"
    summary = "contract_validator selftest passed (non-operational sentinel context)" if status == "pass" else f"contract_validator selftest failed ({len(findings)} findings)"
    out = _emit_check_json(
        status=status, summary=summary, checked_files=checked, findings=findings, duration_ms=dur,
        selftest_mode=True, task_id=SELFTEST_SENTINEL_TASK_ID, request_version=1,
        assignment_id="ASG-00", step_id="STEP-00", run_id="RUN-000",
        target_git_root=effective_tgr,
    )
    return (0 if status == "pass" else 1), out


def run_operational_task_check(
    task_root: pathlib.Path,
    *,
    task_id: str,
    request_version: int,
    assignment_id: str,
    step_id: str,
    run_id: str,
    check_schema: Dict[str, Any],
    complete_command: Optional[str] = None,
    evaluation_time: Optional[str] = None,
    target_git_root: Optional[str] = None,
) -> Tuple[int, int, List[Dict[str, Any]]]:
    """Validate actual operational task files under <task_root>/.agents/.tasks/<task_id>/ (SOL-S3-03).

    NEVER falls back to templates/. Missing files or context mismatches ALWAYS fail.
    """
    findings: List[Dict[str, Any]] = []
    checked = 0
    troot = task_root / ".agents" / ".tasks" / task_id
    if not troot.is_dir():
        findings.append({
            "severity": "error",
            "code": "TASK_DIR_MISSING",
            "message": f"Operational task directory missing: {troot}",
            "path": f".agents/.tasks/{task_id}",
            "line": None,
        })
        return 1, checked, findings

    # If complete_command is supplied, run full 6-condition completion verification on actual task files
    if complete_command:
        checked += 1
        ok, reason = verify_complete_transition(
            task_root, task_id, complete_command, ["scope_and_lint"], check_schema,
            evaluation_time=evaluation_time,
        )
        if not ok:
            findings.append({"severity": "error", "code": "COMPLETE_VERIFICATION_FAILED", "message": reason, "path": complete_command, "line": None})
        return (0 if not findings else 1), checked, findings

    # 1. Actual task-request.yml
    req_path = troot / "task-request.yml"
    req_rel = f".agents/.tasks/{task_id}/task-request.yml"
    req_doc: Optional[Dict[str, Any]] = None
    checked += 1
    if not req_path.is_file():
        findings.append({"severity": "error", "code": "MISSING_TASK_REQUEST", "message": "Actual task-request.yml missing", "path": req_rel, "line": None})
    else:
        try:
            req_doc = load_yaml_strict(req_path)
            for msg in validate_task_request(req_doc):
                findings.append({"severity": "error", "code": "TASK_REQUEST_INVALID", "message": msg, "path": req_rel, "line": None})
            if req_doc.get("task_id") != task_id or req_doc.get("request_version") != request_version:
                findings.append({"severity": "error", "code": "TASK_REQUEST_CONTEXT_MISMATCH", "message": "task_id or request_version mismatch", "path": req_rel, "line": None})
            if target_git_root and req_doc.get("target_git_root") != target_git_root:
                findings.append({"severity": "error", "code": "TASK_REQUEST_TARGET_GIT_ROOT_MISMATCH", "message": f"task-request target_git_root '{req_doc.get('target_git_root')}' != '{target_git_root}'", "path": req_rel, "line": None})
        except Exception as exc:
            findings.append({"severity": "error", "code": "TASK_REQUEST_PARSE_ERROR", "message": str(exc), "path": req_rel, "line": None})

    # 2. Actual assignments/<assignment_id>/task-plan.yml
    plan_path = troot / "assignments" / assignment_id / "task-plan.yml"
    plan_rel = f".agents/.tasks/{task_id}/assignments/{assignment_id}/task-plan.yml"
    plan_doc: Optional[Dict[str, Any]] = None
    checked += 1
    if not plan_path.is_file():
        findings.append({"severity": "error", "code": "MISSING_TASK_PLAN", "message": "Actual task-plan.yml missing", "path": plan_rel, "line": None})
    else:
        try:
            plan_doc = load_yaml_strict(plan_path)
            for msg in validate_task_plan(plan_doc):
                findings.append({"severity": "error", "code": "TASK_PLAN_INVALID", "message": msg, "path": plan_rel, "line": None})
            if (plan_doc.get("task_id"), plan_doc.get("request_version"), plan_doc.get("assignment_id")) != (task_id, request_version, assignment_id):
                findings.append({"severity": "error", "code": "TASK_PLAN_CONTEXT_MISMATCH", "message": "task-plan context mismatch", "path": plan_rel, "line": None})
            if not any(isinstance(s, dict) and s.get("step_id") == step_id for s in plan_doc.get("steps", [])):
                findings.append({"severity": "error", "code": "TASK_PLAN_STEP_MISSING", "message": f"step_id '{step_id}' not found in task-plan.yml", "path": plan_rel, "line": None})
        except Exception as exc:
            findings.append({"severity": "error", "code": "TASK_PLAN_PARSE_ERROR", "message": str(exc), "path": plan_rel, "line": None})

    # 3. Actual runs/<run_id>/result.yml
    res_path = troot / "runs" / run_id / "result.yml"
    res_rel = f".agents/.tasks/{task_id}/runs/{run_id}/result.yml"
    checked += 1
    if not res_path.is_file():
        findings.append({"severity": "error", "code": "MISSING_RUN_RESULT", "message": f"Actual result.yml missing for {run_id}", "path": res_rel, "line": None})
    else:
        try:
            res_doc = load_yaml_strict(res_path)
            for msg in validate_result_doc(res_doc):
                findings.append({"severity": "error", "code": "RUN_RESULT_INVALID", "message": msg, "path": res_rel, "line": None})
            if (res_doc.get("task_id"), res_doc.get("request_version"), res_doc.get("assignment_id"), res_doc.get("step_id"), res_doc.get("run_id")) != (
                task_id, request_version, assignment_id, step_id, run_id
            ):
                findings.append({"severity": "error", "code": "RUN_RESULT_CONTEXT_MISMATCH", "message": "result.yml context does not match current run", "path": res_rel, "line": None})
            if not _is_pos_int(res_doc.get("plan_version")):
                findings.append({"severity": "error", "code": "RUN_RESULT_INVALID_PLAN_VERSION", "message": "result.yml plan_version must be integer >= 1", "path": res_rel, "line": None})
            if plan_doc is not None and res_doc.get("plan_version") != plan_doc.get("plan_version"):
                findings.append({"severity": "error", "code": "RUN_RESULT_PLAN_VERSION_MISMATCH", "message": "result.yml plan_version != task-plan.yml plan_version", "path": res_rel, "line": None})
            if target_git_root and res_doc.get("target_git_root") != target_git_root:
                findings.append({"severity": "error", "code": "RUN_RESULT_TARGET_GIT_ROOT_MISMATCH", "message": f"result.yml target_git_root '{res_doc.get('target_git_root')}' != '{target_git_root}'", "path": res_rel, "line": None})
        except Exception as exc:
            findings.append({"severity": "error", "code": "RUN_RESULT_PARSE_ERROR", "message": str(exc), "path": res_rel, "line": None})

    # 4. Actual status.yml (if present, must match context & plan_version)
    st_path = troot / "status.yml"
    st_rel = f".agents/.tasks/{task_id}/status.yml"
    checked += 1
    if not st_path.is_file():
        findings.append({"severity": "error", "code": "MISSING_STATUS_YML", "message": "Actual status.yml missing", "path": st_rel, "line": None})
    else:
        try:
            st_doc = load_yaml_strict(st_path)
            if st_doc.get("task_id") != task_id or st_doc.get("request_version") != request_version:
                findings.append({"severity": "error", "code": "STATUS_CONTEXT_MISMATCH", "message": "status.yml task_id or request_version mismatch", "path": st_rel, "line": None})
            st_asg = next((a for a in st_doc.get("assignments", []) if isinstance(a, dict) and a.get("assignment_id") == assignment_id), None)
            if st_asg is None:
                findings.append({"severity": "error", "code": "STATUS_ASSIGNMENT_MISSING", "message": f"assignment '{assignment_id}' missing in status.yml", "path": st_rel, "line": None})
            else:
                if not _is_pos_int(st_asg.get("plan_version")):
                    findings.append({"severity": "error", "code": "STATUS_INVALID_PLAN_VERSION", "message": "status.yml assignment plan_version must be integer >= 1", "path": st_rel, "line": None})
                if plan_doc is not None and st_asg.get("plan_version") != plan_doc.get("plan_version"):
                    findings.append({"severity": "error", "code": "STATUS_PLAN_VERSION_MISMATCH", "message": "status.yml assignment plan_version != task-plan.yml", "path": st_rel, "line": None})
        except Exception as exc:
            findings.append({"severity": "error", "code": "STATUS_PARSE_ERROR", "message": str(exc), "path": st_rel, "line": None})

    return (0 if not findings else 1), checked, findings


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="GCU3 AI Harness 1.0 contract validator")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--selftest", action="store_true", help="Run built-in selftest on templates/ (isolated, required=false)")
    mode.add_argument("--operational", action="store_true", help="Validate ACTUAL task files under --task-root (never falls back to templates/)")
    mode.add_argument("--verify-complete", action="store_true", help="Verify operational task completion in current task context")
    parser.add_argument("--repo-root", default=str(pathlib.Path(__file__).resolve().parent.parent))
    parser.add_argument("--task-root", default=None, help="Root containing actual .agents/.tasks/<task_id>/ files")
    parser.add_argument("--fixture-root", default=None, help="Alias for --task-root in --verify-complete mode")
    parser.add_argument("--task-id", default=None)
    parser.add_argument("--request-version", type=int, default=1)
    parser.add_argument("--assignment-id", default=None)
    parser.add_argument("--step-id", default=None)
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--complete-command", default=None)
    parser.add_argument("--evaluation-time", default=None)
    parser.add_argument("--target-git-root", default=None)
    args = parser.parse_args(argv)

    repo_root = pathlib.Path(args.repo_root).resolve()
    if args.selftest:
        code, out = run_selftest(repo_root, target_git_root=args.target_git_root)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return code

    if args.operational:
        if not all([args.task_root, args.task_id, args.assignment_id, args.step_id, args.run_id, args.target_git_root]):
            parser.error("--operational requires --task-root, --task-id, --assignment-id, --step-id, --run-id, and --target-git-root")
        t0 = time.monotonic()
        check_schema = json.loads((repo_root / "templates" / "check.schema.json").read_text(encoding="utf-8"))
        code, checked, findings = run_operational_task_check(
            pathlib.Path(args.task_root).resolve(),
            task_id=args.task_id,
            request_version=args.request_version,
            assignment_id=args.assignment_id,
            step_id=args.step_id,
            run_id=args.run_id,
            check_schema=check_schema,
            complete_command=args.complete_command,
            evaluation_time=args.evaluation_time,
            target_git_root=args.target_git_root,
        )
        dur = max(0, int((time.monotonic() - t0) * 1000))
        ok_all = code == 0
        out = _emit_check_json(
            status="pass" if ok_all else "fail",
            summary=f"operational contract validation passed on actual task files ({args.task_id}/{args.run_id})" if ok_all else f"operational contract validation failed ({len(findings)} findings)",
            checked_files=checked,
            findings=findings,
            duration_ms=dur,
            selftest_mode=False,
            task_id=args.task_id,
            request_version=args.request_version,
            assignment_id=args.assignment_id,
            step_id=args.step_id,
            run_id=args.run_id,
            target_git_root=args.target_git_root,
        )
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return code

    effective_root = args.task_root or args.fixture_root
    if not effective_root or not args.task_id or not args.complete_command or not args.assignment_id or not args.step_id or not args.run_id:
        parser.error("--verify-complete requires --task-root/--fixture-root, --task-id, --assignment-id, --step-id, --run-id, and --complete-command")
    t0 = time.monotonic()
    check_schema = json.loads((repo_root / "templates" / "check.schema.json").read_text(encoding="utf-8"))
    ok, reason = verify_complete_transition(
        pathlib.Path(effective_root).resolve(),
        args.task_id,
        args.complete_command,
        ["scope_and_lint"],
        check_schema,
        evaluation_time=args.evaluation_time,
    )
    vc_tgr = args.target_git_root
    if not vc_tgr:
        req_cand = pathlib.Path(effective_root).resolve() / ".agents" / ".tasks" / args.task_id / "task-request.yml"
        if req_cand.is_file():
            try:
                vc_tgr = str(load_yaml_strict(req_cand).get("target_git_root") or "")
            except Exception:
                vc_tgr = ""
        if not vc_tgr:
            vc_tgr = str(al.load_adapter(repo_root).get("harness_rel") or ".")
    dur = max(0, int((time.monotonic() - t0) * 1000))
    findings = [] if ok else [{"severity": "error", "code": "COMPLETE_VERIFICATION_FAILED", "message": reason, "path": args.complete_command, "line": None}]
    out = _emit_check_json(
        status="pass" if ok else "fail",
        summary="operational completion verification passed" if ok else f"operational completion verification failed: {reason}",
        checked_files=1,
        findings=findings,
        duration_ms=dur,
        selftest_mode=False,
        task_id=args.task_id,
        request_version=args.request_version,
        assignment_id=args.assignment_id,
        step_id=args.step_id,
        run_id=args.run_id,
        target_git_root=vc_tgr,
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
