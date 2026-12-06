#!/usr/bin/env python3
"""11.1–11.4 tool_acquire.py — Web Tool Discovery, Egress/SSRF-Checked Sandbox Verification, 2-Stage Approval & Offline Continuation.

Fixes AGY-REV-S7-01, S7-03, S7-04, S7-05:
- Stage 2 promotion strictly re-verifies Stage 1 sandbox_execution_approval, isolation_verified,
  product_code_provided==False, credentials_provided==False, license, and SHA-256 on disk.
- Stage 1 validates safe tool_id/version identifiers (no traversal), HTTPS-only external URLs
  (blocking loopback/link-local/private IPs & file://), egress_guard, license, SHA-256, and
  executes optional trial_fn / AST syntax check inside sandbox_dir before setting sandbox_approved.
- --offline-check parses actual manifest approval.status == "registered" and approved == True.
"""
from __future__ import annotations

import ast
import hashlib
import ipaddress
import json
import pathlib
import re
import sys
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import yaml

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import contract_validator as cv  # noqa: E402
import egress_guard as eg  # noqa: E402

ALLOWED_OPEN_LICENSES = {"MIT", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "ISC", "PSF-2.0", "internal"}
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_safe_ident(val: str, field: str) -> None:
    if not isinstance(val, str) or not SAFE_ID_RE.match(val) or ".." in val or "/" in val or "\\" in val:
        raise ValueError(f"Unsafe or invalid {field}: {val!r}")


def _validate_nonempty_str(val: Any) -> bool:
    return isinstance(val, str) and len(val.strip()) > 0


def _validate_remote_https_url(url: str) -> Tuple[bool, str]:
    """Fail-closed URL validation: HTTPS only, disallow file://, localhost, loopback, link-local, and private IPs."""
    try:
        parsed = urllib.parse.urlparse(str(url or "").strip())
    except Exception:
        return False, "url_parse_error"
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return False, f"disallowed_url_scheme_or_host:{parsed.scheme}"
    host = parsed.hostname.lower().rstrip(".")
    if host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal", ".corp", ".kubota")):
        return False, f"disallowed_internal_host:{host}"
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or ip.is_link_local or ip.is_private or ip.is_unspecified or ip.is_reserved or ip.is_multicast:
            return False, f"disallowed_non_public_ip:{host}"
    except ValueError:
        pass
    return True, "ok"


def load_ledger(ledger_path: pathlib.Path) -> Dict[str, Any]:
    if not ledger_path.is_file():
        return {"schema_version": "1.0", "candidates": {}}
    data = cv.load_yaml_strict(ledger_path)
    data.setdefault("candidates", {})
    return data


def save_ledger(ledger_path: pathlib.Path, data: Dict[str, Any]) -> None:
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


def record_candidate(
    ledger_path: pathlib.Path,
    *,
    tool_id: str,
    version: str,
    source_url: str,
    license_name: str,
    expected_sha256: str,
) -> Dict[str, Any]:
    """11.1 Record a newly discovered web tool candidate (status: discovered)."""
    _validate_safe_ident(tool_id, "tool_id")
    _validate_safe_ident(version, "version")
    if not cv.SHA256_RE.match(expected_sha256) or cv.is_placeholder_sha256(expected_sha256):
        raise ValueError(f"Expected non-placeholder sha256:<64hex>, got {expected_sha256!r}")
    ledger = load_ledger(ledger_path)
    cand_id = f"CAND-{tool_id}-{version}"
    entry = {
        "candidate_id": cand_id,
        "tool_id": tool_id,
        "version": version,
        "source": {
            "origin_kind": "web_acquired",
            "url": source_url,
            "license": license_name,
            "expected_sha256": expected_sha256,
        },
        "approval": {
            "status": "discovered",
            "sandbox_execution_approval": {"approved": False, "approved_by": None, "approved_at": None},
            "pm_registration_approval": {"approved": False, "approved_by": None, "approved_at": None},
        },
        "sandbox_evidence": None,
        "vendor_path": None,
    }
    ledger["candidates"][cand_id] = entry
    save_ledger(ledger_path, ledger)
    return entry


def verify_candidate_in_sandbox(
    ledger_path: pathlib.Path,
    *,
    candidate_id: str,
    trial_approval: Dict[str, Any],
    sandbox_dir: pathlib.Path,
    fetch_fn: Optional[Callable[[str], bytes]] = None,
    trial_fn: Optional[Callable[[pathlib.Path], bool]] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Stage 1 Gate + 11.2 Isolated Trial: requires Stage-1 approval, HTTPS/egress pass, license check, SHA-256 match, and trial pass."""
    ledger = load_ledger(ledger_path)
    if candidate_id not in ledger["candidates"]:
        return False, f"candidate_not_found:{candidate_id}", {}
    cand = ledger["candidates"][candidate_id]

    try:
        _validate_safe_ident(str(cand.get("tool_id") or ""), "tool_id")
        _validate_safe_ident(str(cand.get("version") or ""), "version")
    except ValueError as exc:
        cand["approval"]["status"] = "rejected"
        save_ledger(ledger_path, ledger)
        return False, str(exc), cand

    if not isinstance(trial_approval, dict) or trial_approval.get("approved") is not True or not _validate_nonempty_str(trial_approval.get("approved_by")):
        return False, "stage1_trial_approval_required", cand

    lic = str(cand["source"].get("license") or "")
    if lic not in ALLOWED_OPEN_LICENSES:
        cand["approval"]["status"] = "rejected"
        save_ledger(ledger_path, ledger)
        return False, f"disallowed_license:{lic}", cand

    url = str(cand["source"].get("url") or "")
    url_ok, url_reason = _validate_remote_https_url(url)
    if not url_ok:
        return False, f"egress_blocked_url:{url_reason}", cand

    eg_res = eg.inspect_outbound_payload({"candidate_id": candidate_id, "url": url}, enforce_no_pm_free_text=True)
    if not eg_res["allowed"]:
        return False, f"egress_blocked_before_fetch:{eg_res['status']}", cand

    if fetch_fn is None:
        return False, "offline_fetch_unavailable", cand

    try:
        raw_bytes = fetch_fn(url)
    except Exception as exc:
        cand["approval"]["status"] = "sandbox_failed"
        save_ledger(ledger_path, ledger)
        return False, f"fetch_failed:{exc}", cand

    actual_sha = "sha256:" + hashlib.sha256(raw_bytes).hexdigest()
    expected_sha = cand["source"]["expected_sha256"]
    if actual_sha != expected_sha:
        cand["approval"]["status"] = "sandbox_failed"
        cand["sandbox_evidence"] = {"actual_sha256": actual_sha, "expected_sha256": expected_sha, "verified": False}
        save_ledger(ledger_path, ledger)
        return False, f"candidate_sha256_mismatch:expected={expected_sha},actual={actual_sha}", cand

    sandbox_dir_res = sandbox_dir.resolve()
    sandbox_dir_res.mkdir(parents=True, exist_ok=True)
    cand_file = (sandbox_dir_res / f"{cand['tool_id']}-{cand['version']}.py").resolve()
    if cand_file.parent != sandbox_dir_res:
        cand["approval"]["status"] = "rejected"
        save_ledger(ledger_path, ledger)
        return False, "sandbox_path_escape_rejected", cand
    cand_file.write_bytes(raw_bytes)

    # Execute isolated trial (syntax check alone NEVER proves OS isolation!)
    if trial_fn is None:
        try:
            ast.parse(raw_bytes.decode("utf-8"))
            syntax_err: Optional[str] = None
        except Exception as exc:
            syntax_err = str(exc)
        cand["approval"]["status"] = "sandbox_syntax_only" if syntax_err is None else "sandbox_failed"
        cand["sandbox_evidence"] = {
            "sandbox_path": str(cand_file),
            "actual_sha256": actual_sha,
            "syntax_verified": syntax_err is None,
            "isolation_verified": False,
            "product_code_provided": False,
            "credentials_provided": False,
            **({"trial_error": syntax_err} if syntax_err else {}),
        }
        save_ledger(ledger_path, ledger)
        reason = "real_os_isolation_evidence_required" if syntax_err is None else f"sandbox_syntax_error:{syntax_err}"
        return False, reason, cand

    try:
        trial_res = trial_fn(cand_file)
    except Exception as exc:
        cand["approval"]["status"] = "sandbox_failed"
        cand["sandbox_evidence"] = {
            "sandbox_path": str(cand_file),
            "actual_sha256": actual_sha,
            "syntax_verified": False,
            "isolation_verified": False,
            "trial_error": str(exc),
        }
        save_ledger(ledger_path, ledger)
        return False, f"sandbox_trial_exception:{exc}", cand

    def _validate_persisted_isolation_report(
        raw_ev_path: Any,
        *,
        sb_dir_res: pathlib.Path,
        expected_cand_sha: str,
    ) -> Tuple[bool, Optional[Dict[str, Any]], Optional[pathlib.Path], Optional[str]]:
        if not isinstance(raw_ev_path, str) or not raw_ev_path.strip():
            return False, None, None, None
        ev_raw = pathlib.Path(raw_ev_path.strip())
        if ev_raw.is_symlink():
            return False, None, None, None
        ev_res = ev_raw.resolve()
        try:
            ev_res.relative_to(sb_dir_res)
        except ValueError:
            return False, None, None, None
        if not ev_res.is_file():
            return False, None, None, None
        ev_bytes = ev_res.read_bytes()
        ev_sha = "sha256:" + hashlib.sha256(ev_bytes).hexdigest()
        try:
            ev_doc = yaml.safe_load(ev_bytes.decode("utf-8"))
        except Exception:
            return False, None, None, None
        valid_drivers = {"bwrap", "container", "vm"}
        if not isinstance(ev_doc, dict):
            return False, None, None, None
        ok_fields = (
            ev_doc.get("ok") is True
            and ev_doc.get("isolation_driver") in valid_drivers
            and ev_doc.get("candidate_sha256") == expected_cand_sha
            and ev_doc.get("network_isolated") is True
            and ev_doc.get("product_code_provided") is False
            and ev_doc.get("credentials_provided") is False
            and _validate_nonempty_str(ev_doc.get("runner_id"))
            and _validate_nonempty_str(ev_doc.get("executed_at"))
        )
        return bool(ok_fields), ev_doc, ev_res, ev_sha

    report_ok = False
    ev_doc = None
    ev_res = None
    ev_sha = None
    if isinstance(trial_res, dict) and trial_res.get("ok") is True:
        report_ok, ev_doc, ev_res, ev_sha = _validate_persisted_isolation_report(
            trial_res.get("evidence_path"), sb_dir_res=sandbox_dir_res, expected_cand_sha=actual_sha
        )
        if report_ok and ev_doc is not None and trial_res.get("isolation_driver") != ev_doc.get("isolation_driver"):
            report_ok = False
        if report_ok and ev_doc is not None and trial_res.get("candidate_sha256") != ev_doc.get("candidate_sha256"):
            report_ok = False

    if not report_ok or ev_doc is None or ev_res is None or ev_sha is None:
        cand["approval"]["status"] = "sandbox_failed"
        cand["sandbox_evidence"] = {
            "sandbox_path": str(cand_file),
            "actual_sha256": actual_sha,
            "syntax_verified": False,
            "isolation_verified": False,
            "trial_result": trial_res if isinstance(trial_res, (dict, bool, str)) else type(trial_res).__name__,
        }
        save_ledger(ledger_path, ledger)
        return False, "invalid_or_unverified_isolation_evidence", cand

    cand["approval"]["status"] = "sandbox_approved"
    cand["approval"]["sandbox_execution_approval"] = {
        "approved": True,
        "approved_by": str(trial_approval["approved_by"]).strip(),
        "approved_at": str(trial_approval.get("approved_at") or _utc_now()),
    }
    cand["sandbox_evidence"] = {
        "sandbox_path": str(cand_file),
        "actual_sha256": actual_sha,
        "evidence_path": str(ev_res),
        "evidence_sha256": ev_sha,
        "runner_id": str(ev_doc["runner_id"]).strip(),
        "executed_at": str(ev_doc["executed_at"]).strip(),
        "isolation_driver": str(ev_doc["isolation_driver"]),
        "syntax_verified": True,
        "isolation_verified": True,
        "network_isolated": True,
        "product_code_provided": False,
        "credentials_provided": False,
    }
    save_ledger(ledger_path, ledger)
    return True, "sandbox_approved", cand


def promote_candidate_to_registered(
    ledger_path: pathlib.Path,
    *,
    repo_root: pathlib.Path,
    candidate_id: str,
    pm_approval: Dict[str, Any],
    regression_evidence_ref: str,
    allow_manifest_write: bool = True,
) -> Tuple[bool, str, Optional[pathlib.Path]]:
    """Stage 2 Gate + 11.3–11.4: promote sandbox_approved tool into vendor/ & tools/manifests/."""
    if not allow_manifest_write:
        return False, "manifest_write_disabled_cannot_register", None
    ledger = load_ledger(ledger_path)
    if candidate_id not in ledger["candidates"]:
        return False, f"candidate_not_found:{candidate_id}", None
    cand = ledger["candidates"][candidate_id]

    appr = cand.get("approval") or {}
    if appr.get("status") != "sandbox_approved":
        return False, f"stage1_sandbox_not_approved:{appr.get('status')}", None

    # AGY-REV-S7-01: re-verify Stage 1 approval, license, isolation_verified, & clean isolation flags
    s1 = appr.get("sandbox_execution_approval") or {}
    if s1.get("approved") is not True or not _validate_nonempty_str(s1.get("approved_by")):
        return False, "stage1_approval_record_invalid_or_missing", None
    if str(cand.get("source", {}).get("license") or "") not in ALLOWED_OPEN_LICENSES:
        return False, f"disallowed_license:{cand.get('source', {}).get('license')}", None
    ev = cand.get("sandbox_evidence") or {}
    if (
        ev.get("isolation_verified") is not True
        or ev.get("isolation_driver") not in {"bwrap", "container", "vm"}
        or ev.get("network_isolated") is not True
        or ev.get("actual_sha256") != cand.get("source", {}).get("expected_sha256")
        or ev.get("product_code_provided") is not False
        or ev.get("credentials_provided") is not False
    ):
        return False, "stage1_isolation_evidence_failed_or_unverified", None

    if not isinstance(pm_approval, dict) or pm_approval.get("approved") is not True or not _validate_nonempty_str(pm_approval.get("approved_by")):
        return False, "stage2_pm_registration_approval_required", None
    if not _validate_nonempty_str(regression_evidence_ref):
        return False, "missing_regression_evidence_ref", None

    tid = str(cand["tool_id"])
    ver = str(cand["version"])
    _validate_safe_ident(tid, "tool_id")
    _validate_safe_ident(ver, "version")

    sb_path = pathlib.Path(str(ev.get("sandbox_path") or ""))
    if not sb_path.is_file():
        return False, f"sandbox_artifact_missing:{sb_path}", None

    raw_bytes = sb_path.read_bytes()
    actual_sha = "sha256:" + hashlib.sha256(raw_bytes).hexdigest()
    if actual_sha != cand["source"]["expected_sha256"] or actual_sha != ev.get("actual_sha256"):
        return False, "sandbox_artifact_tampered_sha256_mismatch", None

    # Stage 2 MUST re-verify persisted runner evidence file & its SHA-256 directly on disk
    ev_path_str = ev.get("evidence_path")
    ev_sha_recorded = ev.get("evidence_sha256")
    if not _validate_nonempty_str(ev_path_str) or not _validate_nonempty_str(ev_sha_recorded):
        return False, "stage1_isolation_evidence_file_missing", None
    ev_file_raw = pathlib.Path(str(ev_path_str).strip())
    if ev_file_raw.is_symlink() or not ev_file_raw.is_file():
        return False, "stage1_isolation_evidence_file_missing", None
    ev_file_res = ev_file_raw.resolve()
    try:
        ev_file_res.relative_to(sb_path.parent.resolve())
    except ValueError:
        return False, "stage1_isolation_evidence_outside_sandbox", None
    ev_disk_bytes = ev_file_res.read_bytes()
    ev_disk_sha = "sha256:" + hashlib.sha256(ev_disk_bytes).hexdigest()
    if ev_disk_sha != ev_sha_recorded:
        return False, "stage1_isolation_evidence_tampered", None
    try:
        ev_disk_doc = yaml.safe_load(ev_disk_bytes.decode("utf-8"))
    except Exception:
        return False, "stage1_isolation_evidence_corrupt", None
    if not isinstance(ev_disk_doc, dict) or (
        ev_disk_doc.get("ok") is not True
        or ev_disk_doc.get("isolation_driver") not in {"bwrap", "container", "vm"}
        or ev_disk_doc.get("candidate_sha256") != actual_sha
        or ev_disk_doc.get("network_isolated") is not True
        or ev_disk_doc.get("product_code_provided") is not False
        or ev_disk_doc.get("credentials_provided") is not False
        or not _validate_nonempty_str(ev_disk_doc.get("runner_id"))
        or not _validate_nonempty_str(ev_disk_doc.get("executed_at"))
    ):
        return False, "stage1_isolation_evidence_failed_or_unverified", None

    repo_root = repo_root.resolve()
    vendor_rel = f"vendor/{tid}/{ver}/{tid}.py"
    vendor_abs = repo_root / vendor_rel
    vendor_abs.parent.mkdir(parents=True, exist_ok=True)
    vendor_abs.write_bytes(raw_bytes)

    manifest_doc = {
        "schema_version": "1.0",
        "tool_id": tid,
        "display_name": f"{tid} (Web Acquired)",
        "version": ver,
        "index_ref": f"90_common/devenv-ai-harness/docs/tool-index.md#{tid}",
        "source": {
            "origin_kind": "web_acquired",
            "url": cand["source"]["url"],
            "license": cand["source"]["license"],
            "vendor_path": f"90_common/devenv-ai-harness/{vendor_rel}",
            "sha256": actual_sha,
        },
        "approval": {
            "status": "registered",
            "sandbox_execution_approval": {
                "approved": True,
                "approved_by": str(s1["approved_by"]).strip(),
                "approved_at": s1["approved_at"],
                "candidate_id": candidate_id,
                "candidate_version": ver,
                "candidate_sha256": actual_sha,
                "isolation_verified": True,
                "isolation_evidence_ref": str(sb_path.name),
            },
            "operational_registration_approval": {
                "approved": True,
                "approved_by": str(pm_approval["approved_by"]).strip(),
                "approved_at": str(pm_approval.get("approved_at") or _utc_now()),
                "vendor_path": f"90_common/devenv-ai-harness/{vendor_rel}",
                "vendor_version": ver,
                "vendor_sha256": actual_sha,
                "regression_evidence_ref": str(regression_evidence_ref).strip(),
            },
        },
        "invocation": {
            "executable": "python3",
            "args": [f"90_common/devenv-ai-harness/{vendor_rel}"],
            "target_script_arg_index": 0,
            "input_schema_ref": "templates/tool-input.schema.json",
            "output_schema_ref": "templates/check.schema.json",
            "default_input_owner": "gcu3_tool_runner",
            "arg_mapping": {
                "selftest": {"when_true_append_args": ["--selftest"], "when_false_append_args": ["--operational"]}
            },
            "permissions": {"network_access": False, "filesystem_write": False, "side_effects": "none"},
            "allowed_roles": ["pmo", "skill_leader", "member"],
        },
    }
    m_path = repo_root / "tools" / "manifests" / f"{tid}.manifest.yml"
    m_path.parent.mkdir(parents=True, exist_ok=True)
    m_path.write_text(yaml.safe_dump(manifest_doc, sort_keys=False, allow_unicode=True), encoding="utf-8")

    cand["approval"]["status"] = "registered"
    cand["approval"]["pm_registration_approval"] = {
        "approved": True,
        "approved_by": str(pm_approval["approved_by"]).strip(),
        "approved_at": str(pm_approval.get("approved_at") or _utc_now()),
    }
    cand["vendor_path"] = vendor_rel
    save_ledger(ledger_path, ledger)
    return True, "registered", m_path


def list_registered_tool_ids(repo_root: pathlib.Path) -> List[str]:
    """Return ONLY tool_ids whose manifest has approval.status=='registered' & approved==True (AGY-REV-S7-03)."""
    mdir = repo_root.resolve() / "tools" / "manifests"
    out: List[str] = []
    if not mdir.is_dir():
        return out
    for mf in sorted(mdir.glob("*.manifest.yml")):
        try:
            doc = cv.load_yaml_strict(mf)
        except Exception:
            continue
        appr = doc.get("approval") or {}
        op = appr.get("operational_registration_approval") or {}
        if appr.get("status") == "registered" and op.get("approved") is True and isinstance(doc.get("tool_id"), str):
            out.append(doc["tool_id"])
    return out


def resolve_offline_continuation(
    required_tools: List[str],
    registered_local_tools: List[str],
    optional_web_tools: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Evaluate offline local-only continuation per HRN-REQ-034 (never omit required checks)."""
    reg = set(registered_local_tools)
    missing_req = [t for t in required_tools if t not in reg]
    missing_opt = [t for t in (optional_web_tools or []) if t not in reg]
    if missing_req:
        return {
            "mode": "offline_blocked",
            "can_continue_partially": False,
            "missing_required_tools": missing_req,
            "missing_optional_tools": missing_opt,
            "rule": "Mandatory checks cannot be omitted; escalate or wait for approval.",
        }
    return {
        "mode": "offline_local_continuation",
        "can_continue_partially": True,
        "missing_required_tools": [],
        "missing_optional_tools": missing_opt,
        "rule": "Continue using registered local tools only; hold unacquired web tool enhancements.",
    }


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    p = argparse.ArgumentParser(description="11.1-11.4 tool_acquire.py")
    p.add_argument("--offline-check", nargs="*", default=None)
    p.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT))
    args = p.parse_args(argv)
    if args.offline_check is not None:
        rr = pathlib.Path(args.repo_root).resolve()
        reg = list_registered_tool_ids(rr)
        res = resolve_offline_continuation(args.offline_check, reg)
        print(json.dumps(res, indent=2))
        return 0 if res["can_continue_partially"] else 2
    p.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
