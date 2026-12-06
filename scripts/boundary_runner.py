#!/usr/bin/env python3
"""2.4 & 4.4 boundary_runner.py — Trusted Gate 1 / Pre-Execution Boundary / Gate 2 Engine.

Implements Hook-independent pre-execution confinement (architecture.md §2.1, SOL-01),
runner-pinned read-only run-context.json generation (SOL-S3-03), pinned_inputs SHA-256
verification, Gate 2 post-execution scope_and_lint check + result.yml generation (4.4
integrated), and Step 4 local JEV contract fixture verification.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import pathlib
import shlex
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

import yaml

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import contract_validator as cv  # noqa: E402

HARNESS_PREFIX = "90_common/devenv-ai-harness/"
PROTECTED_TASK_REL_PREFIXES = (
    ".agents/.tasks/",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _strip_dot_slash(p: str) -> str:
    s = str(p).replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s


def _strip_harness_prefix(p: str) -> str:
    s = _strip_dot_slash(p)
    if s.startswith(HARNESS_PREFIX):
        return s[len(HARNESS_PREFIX):]
    return s


def _has_unsafe_path_syntax(raw: str) -> bool:
    s = str(raw or "").strip().replace("\\", "/")
    if not s or s.startswith("/") or (len(s) >= 2 and s[1] == ":"):
        return True
    parts = pathlib.PurePosixPath(s).parts
    return ".." in parts


def _scope_prefix(pat: str) -> str:
    p = pat.replace("\\", "/").rstrip("/")
    if p.endswith("/**"):
        return p[:-3]
    if p.endswith("/*"):
        return p[:-2]
    return p


def _strip_glob_suffix(pat: str) -> Tuple[str, str]:
    """Return (clean_base_without_glob, kind) where kind is 'recursive' | 'direct_children' | 'exact'."""
    p = _strip_harness_prefix(pat.replace("\\", "/").rstrip("/"))
    if p == "**":
        return "", "recursive"
    if p.endswith("/**"):
        return p[:-3].rstrip("/"), "recursive"
    if p.endswith("/*"):
        return p[:-2].rstrip("/"), "direct_children"
    return p, "exact"


def _has_glob_meta(s: str) -> bool:
    return any(ch in s for ch in ("*", "?", "[", "]"))


def _pattern_matches(rel_path: str, patterns: List[str]) -> bool:
    rel_norm = _strip_dot_slash(rel_path)
    candidates = {rel_norm, _strip_harness_prefix(rel_norm), HARNESS_PREFIX + _strip_harness_prefix(rel_norm)}
    for pat in patterns:
        p = str(pat).replace("\\", "/").rstrip("/")
        if _has_unsafe_path_syntax(p):
            continue
        p_stripped = _strip_harness_prefix(p)
        for pat_var in (p, p_stripped):
            if pat_var.endswith("/**"):
                pref = pat_var[:-3]
                for c in candidates:
                    if not pref or c == pref or c.startswith(pref + "/"):
                        return True
            elif pat_var.endswith("/*"):
                pref = pat_var[:-2]
                for c in candidates:
                    if c.startswith(pref + "/") and "/" not in c[len(pref) + 1:]:
                        return True
            else:
                for c in candidates:
                    if fnmatch.fnmatchcase(c, pat_var):
                        return True
    return False


def _scope_within_outer(inner_pat: str, outer_patterns: List[str]) -> bool:
    """Ensure inner write_scope pattern does not exceed outer write_scope patterns (AGY-REV-S4-01)."""
    if _has_unsafe_path_syntax(inner_pat):
        return False
    inner_base, inner_kind = _strip_glob_suffix(inner_pat)
    # Reject arbitrary mid-path or prefix wildcards like 'docs*' (AGY-REV-S4-01)
    if _has_glob_meta(inner_base):
        return False
    for outer in outer_patterns:
        if _has_unsafe_path_syntax(outer):
            continue
        outer_base, outer_kind = _strip_glob_suffix(outer)
        if _has_glob_meta(outer_base):
            continue
        if outer_kind == "recursive":
            if not outer_base or inner_base == outer_base or inner_base.startswith(outer_base + "/"):
                return True
        elif outer_kind == "direct_children":
            if inner_kind == "direct_children" and inner_base == outer_base:
                return True
            if inner_kind == "exact" and inner_base.startswith(outer_base + "/"):
                rest = inner_base[len(outer_base) + 1:]
                if rest and "/" not in rest:
                    return True
        elif outer_kind == "exact":
            if inner_kind == "exact" and inner_base == outer_base:
                return True
    return False


def _find_escaping_symlinks(root: pathlib.Path, *, target_scope_patterns: Optional[List[str]] = None) -> List[str]:
    """Scan root recursively using followlinks=False for any symlink escaping root or scope."""
    root_res = pathlib.Path(os.path.realpath(root))
    escapes: List[str] = []
    if not root.exists():
        return escapes
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = pathlib.Path(dirpath)
        for name in list(dirnames) + list(filenames):
            entry = dp / name
            if entry.is_symlink():
                rel = entry.relative_to(root).as_posix()
                resolved = pathlib.Path(os.path.realpath(entry))
                try:
                    resolved_rel = resolved.relative_to(root_res).as_posix()
                except ValueError:
                    escapes.append(f"symlink_escapes_repo_root:{rel}->{resolved}")
                    continue
                if target_scope_patterns is not None and not _pattern_matches(resolved_rel, target_scope_patterns):
                    # Symlinks inside allowed scope pointing outside allowed scope are rejected
                    if _pattern_matches(rel, target_scope_patterns):
                        escapes.append(f"symlink_escapes_write_scope:{rel}->{resolved_rel}")
    return escapes


def _snapshot_tree(root: pathlib.Path) -> Dict[str, Tuple[int, int, str]]:
    """Capture {rel_posix: (size, mtime_ns, sha256)} ignoring ephemeral git/pycache metadata."""
    snap: Dict[str, Tuple[int, int, str]] = {}
    if not root.exists():
        return snap
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in {".git", "__pycache__", ".pytest_cache"}]
        dp = pathlib.Path(dirpath)
        for fn in filenames:
            if fn.endswith((".pyc", ".pyo")):
                continue
            p = dp / fn
            if p.is_symlink():
                continue
            rel = p.relative_to(root).as_posix()
            st = p.stat()
            h = hashlib.sha256(p.read_bytes()).hexdigest()
            snap[rel] = (st.st_size, st.st_mtime_ns, h)
    return snap


def _diff_snapshots(before: Dict[str, Tuple[int, int, str]], after: Dict[str, Tuple[int, int, str]]) -> List[str]:
    changed: List[str] = []
    for k in sorted(set(before.keys()) | set(after.keys())):
        if before.get(k) != after.get(k):
            changed.append(k)
    return changed


def _verify_pinned_tools(
    repo_root: pathlib.Path, step: Dict[str, Any]
) -> Tuple[bool, str, List[Dict[str, str]]]:
    pinned: List[Dict[str, str]] = []
    manifests_dir = repo_root / "tools" / "manifests"
    for rt in step.get("requires_tools", []):
        if not isinstance(rt, dict) or not rt.get("tool_id") or not rt.get("version_pin"):
            return False, "invalid_requires_tools_entry", []
        tid = str(rt["tool_id"])
        vpin = str(rt["version_pin"])
        mf = manifests_dir / f"{tid}.manifest.yml"
        if not mf.is_file():
            return False, f"tool_manifest_missing:{tid}", []
        try:
            mdoc = cv.load_yaml_strict(mf)
        except Exception as exc:
            return False, f"tool_manifest_parse_error:{tid}:{exc}", []
        errs = cv.validate_tool_manifest(mdoc, repo_root=repo_root, enforce_real_hash=True)
        if errs:
            return False, f"tool_manifest_invalid:{tid}:{';'.join(errs)}", []
        appr = mdoc.get("approval", {})
        op = appr.get("operational_registration_approval", {})
        if appr.get("status") != "registered" or op.get("approved") is not True:
            return False, f"tool_not_registered:{tid}", []
        if mdoc.get("version") != vpin or op.get("vendor_version") != vpin:
            return False, f"tool_version_pin_mismatch:{tid}:{vpin}", []

        # Verify on-disk vendor binary/script SHA-256 and path match manifest + approval (AGY-REV-S4-02)
        src = mdoc.get("source", {})
        inv = mdoc.get("invocation", {})
        src_rel = _strip_harness_prefix(str(src.get("vendor_path") or ""))
        op_rel = _strip_harness_prefix(str(op.get("vendor_path") or ""))
        src_vpath = (repo_root / src_rel).resolve()
        op_vpath = (repo_root / op_rel).resolve()
        if src_vpath != op_vpath or not src_vpath.is_file():
            return False, f"tool_vendor_path_mismatch:{tid}", []

        idx = inv.get("target_script_arg_index")
        args_list = list(inv.get("args") or [])
        if idx is not None:
            if not isinstance(idx, int) or idx < 0 or idx >= len(args_list):
                return False, f"tool_invalid_target_script_arg_index:{tid}", []
            script_path = (repo_root / _strip_harness_prefix(str(args_list[idx]))).resolve()
            if script_path != src_vpath:
                return False, f"tool_vendor_path_mismatch:{tid}", []
        else:
            exec_path = (repo_root / _strip_harness_prefix(str(inv.get("executable") or ""))).resolve()
            if exec_path != src_vpath:
                return False, f"tool_vendor_path_mismatch:{tid}", []

        actual_sha = cv.file_raw_sha256(src_vpath)
        if (
            cv.is_placeholder_sha256(src.get("sha256"))
            or cv.is_placeholder_sha256(op.get("vendor_sha256"))
            or actual_sha != src.get("sha256")
            or actual_sha != op.get("vendor_sha256")
        ):
            return False, f"tool_vendor_hash_mismatch:{tid}", []

        pinned.append(
            {
                "tool_id": tid,
                "version_pin": vpin,
                "sha256": actual_sha,
            }
        )
    return True, "ok", pinned


def _make_scope_and_lint_check(
    *,
    task_id: str,
    request_version: int,
    assignment_id: str,
    step_id: str,
    run_id: str,
    target_git_root: str,
    status: str,
    summary: str,
    checked_files: int,
    duration_ms: int,
    findings: List[Dict[str, Any]],
) -> Dict[str, Any]:
    return {
        "schema_version": "1.0",
        "check_id": f"CHK-GATE2-{run_id}",
        "check_name": "scope_and_lint",
        "tool_id": "delegate-copilot",
        "tool_version": "1.0.0",
        "task_id": task_id,
        "request_version": request_version,
        "assignment_id": assignment_id,
        "step_id": step_id,
        "run_id": run_id,
        "target_git_root": target_git_root,
        "executed_at": _utc_now(),
        "status": status,
        "required": True,
        "summary": summary,
        "metrics": {
            "duration_ms": max(0, duration_ms),
            "checked_files": max(0, checked_files),
            "errors": sum(1 for f in findings if f.get("severity") == "error"),
            "warnings": sum(1 for f in findings if f.get("severity") == "warning"),
        },
        "findings": findings,
    }


def _write_check_and_result(
    *,
    repo_root: pathlib.Path,
    task_root: pathlib.Path,
    task_id: str,
    request_version: int,
    assignment_id: str,
    plan_version: int,
    step_id: str,
    run_id: str,
    attempt_index: int,
    target_git_root: str,
    pinned_inputs: Dict[str, Any],
    boundary_meta: Dict[str, Any],
    started_at: str,
    finished_at: str,
    exit_code: Optional[int],
    run_status: str,
    facts_verified: bool,
    changed_files: List[str],
    scope_violation_detected: bool,
    failure_classification: Optional[str],
    check_doc: Dict[str, Any],
    extra_check_refs: Optional[List[Dict[str, str]]] = None,
) -> pathlib.Path:
    run_dir = task_root / ".agents" / ".tasks" / task_id / "runs" / run_id
    checks_dir = run_dir / "checks"
    checks_dir.mkdir(parents=True, exist_ok=True)
    chk_path = checks_dir / "scope_and_lint.check.json"

    check_schema = json.loads((repo_root / "templates" / "check.schema.json").read_text(encoding="utf-8"))
    cerrs = cv.validate_check_output(check_doc, check_schema)
    if cerrs:
        raise ValueError(f"Generated scope_and_lint.check.json failed schema validation: {'; '.join(cerrs)}")
    chk_path.write_text(json.dumps(check_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Parse member handoff.yml if present (never trust as fact; failures fail closed)
    handoff_path = run_dir / "handoff.yml"
    handoff_rel = f".agents/.tasks/{task_id}/runs/{run_id}/handoff.yml"
    claims: Dict[str, Any] = {
        "handoff_present": False,
        "handoff_path": None,
        "claimed_status": None,
    }
    if handoff_path.is_file():
        try:
            hd = cv.load_yaml_strict(handoff_path)
            cs = hd.get("claimed_status")
            if cs in cv.CLAIMED_STATUSES and (
                hd.get("task_id"),
                hd.get("request_version"),
                hd.get("assignment_id"),
                hd.get("step_id"),
                hd.get("run_id"),
            ) == (task_id, request_version, assignment_id, step_id, run_id):
                claims = {
                    "handoff_present": True,
                    "handoff_path": handoff_rel,
                    "claimed_status": cs,
                }
        except Exception:
            pass

    check_refs: List[Dict[str, str]] = [
        {
            "check_name": "scope_and_lint",
            "path": f".agents/.tasks/{task_id}/runs/{run_id}/checks/scope_and_lint.check.json",
            "status": str(check_doc["status"]),
        }
    ]
    if extra_check_refs:
        check_refs.extend(extra_check_refs)

    result_doc: Dict[str, Any] = {
        "schema_version": "1.0",
        "task_id": task_id,
        "request_version": request_version,
        "assignment_id": assignment_id,
        "plan_version": plan_version,
        "step_id": step_id,
        "run_id": run_id,
        "attempt_index": attempt_index,
        "target_git_root": target_git_root,
        "pinned_inputs": pinned_inputs,
        "pre_execution_boundary": boundary_meta,
        "facts": {
            "started_at": started_at,
            "finished_at": finished_at,
            "exit_code": exit_code,
            "run_status": run_status,
            "facts_verified": facts_verified,
            "changed_files": changed_files,
            "scope_violation_detected": scope_violation_detected,
            "check_refs": check_refs,
            "failure_classification": failure_classification,
        },
        "claims": claims,
    }

    rerrs = cv.validate_result_doc(result_doc)
    if rerrs:
        raise ValueError(f"Generated result.yml failed contract validation: {'; '.join(rerrs)}")

    res_path = run_dir / "result.yml"
    res_path.write_text(yaml.safe_dump(result_doc, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return res_path


def run_jev_contract_fixture(
    fixture_file: pathlib.Path,
    scenario_name: str,
    *,
    task_root: pathlib.Path,
    task_id: str,
    request_version: int,
    assignment_id: str,
    run_id: str,
) -> Tuple[bool, str, pathlib.Path]:
    """Validate and materialize a Step 4 local JEV contract fixture into runs/<run_id>/jev/."""
    raw = json.loads(fixture_file.read_text(encoding="utf-8"))
    scenarios = raw.get("fixtures", {})
    if scenario_name not in scenarios:
        raise KeyError(f"JEV fixture scenario not found: {scenario_name}")
    sc = dict(scenarios[scenario_name])
    ext_calls = int(sc.pop("external_calls_made", 0))
    sc["task_id"] = task_id
    sc["request_version"] = int(request_version)
    sc["assignment_id"] = assignment_id
    sc["run_id"] = run_id
    sc["evaluated_at"] = _utc_now()

    if sc.get("route_status") == "blocked_egress" and ext_calls != 0:
        raise ValueError(f"blocked_egress fixture violated 0-external-calls rule: {ext_calls}")
    if sc.get("route_status") == "below_threshold" and sc.get("selected_value") is not None:
        raise ValueError("below_threshold fixture must have selected_value: null")

    jerrs = cv.validate_jev_doc(sc)
    if jerrs:
        raise ValueError(f"JEV contract fixture invalid ({scenario_name}): {'; '.join(jerrs)}")

    jev_dir = task_root / ".agents" / ".tasks" / task_id / "runs" / run_id / "jev"
    jev_dir.mkdir(parents=True, exist_ok=True)
    trial_id = sc["trial_id"]
    out_path = jev_dir / f"{trial_id}.jev.yml"
    out_path.write_text(yaml.safe_dump(sc, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return True, f"jev_fixture_verified:{scenario_name}", out_path


def _establish_isolation_mode(isolation_driver: str) -> Tuple[bool, str, str]:
    """Determine OS confinement driver; fail closed if 'auto'/'bwrap' lacks Linux bwrap."""
    if isolation_driver == "bwrap":
        if sys.platform.startswith("linux") and shutil.which("bwrap"):
            return True, "worktree_ro_bind", "bwrap available"
        return False, "unisolated_rejected", "bwrap_unavailable_fail_closed"
    if isolation_driver == "auto":
        if sys.platform.startswith("linux") and shutil.which("bwrap"):
            return True, "worktree_ro_bind", "bwrap available"
        return False, "unisolated_rejected", "no_os_isolation_driver_fail_closed"
    if isolation_driver == "mock-strict":
        return True, "mock_strict_diff_confinement", "mock-strict confinement active"
    return False, "unisolated_rejected", f"unsupported_isolation_driver:{isolation_driver}"


PLACEHOLDER_MTIME_NS = 946_684_800_000_000_000  # 2000-01-01T00:00:00Z sentinel mtime for untouched placeholders


def _mkdir_tracked(
    target_dir: pathlib.Path,
    stop_root: pathlib.Path,
    created_dirs: List[pathlib.Path],
) -> None:
    """Create missing directories up to stop_root and record newly created paths."""
    rel_parts: List[pathlib.Path] = []
    cur = target_dir
    while cur != stop_root:
        if not cur.exists():
            rel_parts.append(cur)
        elif not cur.is_dir():
            raise ValueError(f"path_parent_is_not_directory:{cur}")
        else:
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    for d in reversed(rel_parts):
        d.mkdir(exist_ok=False)
        if d not in created_dirs:
            created_dirs.append(d)


def _cleanup_precreated_paths(
    precreated_files: List[pathlib.Path],
    created_dirs: List[pathlib.Path],
    *,
    worker_launched: bool,
) -> List[str]:
    """Clean up untouched placeholders (or all placeholders if launch aborted) and empty new dirs."""
    cleanup_errors: List[str] = []
    for p_pre in precreated_files:
        try:
            if not p_pre.exists() and not p_pre.is_symlink():
                continue
            if not worker_launched:
                p_pre.unlink()
            else:
                st = p_pre.stat()
                if p_pre.is_file() and st.st_size == 0 and st.st_mtime_ns == PLACEHOLDER_MTIME_NS:
                    p_pre.unlink()
        except OSError as exc:
            cleanup_errors.append(f"bwrap_cleanup_failed:{p_pre}:{exc}")
    for d_pre in reversed(created_dirs):
        try:
            if d_pre.is_dir() and not any(d_pre.iterdir()):
                d_pre.rmdir()
        except OSError as exc:
            cleanup_errors.append(f"bwrap_cleanup_failed:{d_pre}:{exc}")
    return cleanup_errors


def _build_bwrap_bind_args(
    task_root: pathlib.Path,
    run_dir: pathlib.Path,
    ctx_path: pathlib.Path,
    step_scopes: List[str],
    *,
    precreated_files: Optional[List[pathlib.Path]] = None,
    created_dirs: Optional[List[pathlib.Path]] = None,
) -> Tuple[List[str], List[pathlib.Path], List[pathlib.Path]]:
    """Build Linux bwrap bind arguments using contract scope kind (never filename extension heuristic)."""
    bwrap_cmd: List[str] = [
        "bwrap",
        "--die-with-parent",
        "--unshare-net",
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
        "--bind", str(run_dir), str(run_dir),
        "--ro-bind", str(ctx_path), str(ctx_path),
    ]
    pre_files = precreated_files if precreated_files is not None else []
    new_dirs = created_dirs if created_dirs is not None else []
    for sp in step_scopes:
        sp_norm = str(sp).replace("\\", "/")
        pref = _strip_harness_prefix(_scope_prefix(sp_norm)).strip("/")
        if not pref:
            continue
        wpath = task_root / pref
        if sp_norm.endswith("/*"):
            raise ValueError(f"unsupported_non_recursive_bwrap_scope:{sp}")
        if sp_norm.endswith(("/**", "/")):
            if wpath.exists() and not wpath.is_dir():
                raise ValueError(f"directory_scope_conflicts_with_existing_file:{pref}")
            _mkdir_tracked(wpath, task_root, new_dirs)
            target_bind = wpath
        else:
            if wpath.is_dir():
                raise ValueError(f"exact_scope_conflicts_with_existing_directory:{pref}")
            if wpath.exists():
                target_bind = wpath
            else:
                _mkdir_tracked(wpath.parent, task_root, new_dirs)
                wpath.touch(exist_ok=False)
                pre_files.append(wpath)
                os.utime(wpath, ns=(PLACEHOLDER_MTIME_NS, PLACEHOLDER_MTIME_NS))
                target_bind = wpath
        bwrap_cmd.extend(["--bind", str(target_bind), str(target_bind)])
    return bwrap_cmd, pre_files, new_dirs


def run_bounded_step(
    *,
    repo_root: pathlib.Path,
    task_root: pathlib.Path,
    task_id: str,
    assignment_id: str,
    step_id: str,
    run_id: str,
    attempt_index: int = 1,
    isolation_driver: str = "auto",
    worker_cmd: Optional[str] = None,
    declared_targets: Optional[List[str]] = None,
    jev_fixture: Optional[pathlib.Path] = None,
    jev_scenario: Optional[str] = None,
    timeout_seconds: Optional[int] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Execute one bounded Worker step with Hook-independent Gate 1 & Gate 2 guarantees."""
    t0 = time.monotonic()
    started_at = _utc_now()
    repo_root = repo_root.resolve()
    task_root = task_root.resolve()
    troot = task_root / ".agents" / ".tasks" / task_id
    run_dir = troot / "runs" / run_id
    res_existing = run_dir / "result.yml"
    if res_existing.exists():
        return 2, {"ok": False, "error": f"run_id_reuse_forbidden:{run_id}", "run_status": "boundary_rejected"}

    req_path = troot / "task-request.yml"
    plan_path = troot / "assignments" / assignment_id / "task-plan.yml"
    req_doc = cv.load_yaml_strict(req_path)
    plan_doc = cv.load_yaml_strict(plan_path)
    req_errs = cv.validate_task_request(req_doc)
    if req_errs:
        return 2, {"ok": False, "error": f"task_request_invalid:{';'.join(req_errs)}"}
    plan_errs = cv.validate_task_plan(plan_doc)
    if plan_errs:
        return 2, {"ok": False, "error": f"task_plan_invalid:{';'.join(plan_errs)}"}

    req_ver = int(req_doc["request_version"])
    plan_ver = int(plan_doc["plan_version"])
    if (plan_doc.get("task_id"), plan_doc.get("request_version"), plan_doc.get("assignment_id")) != (
        task_id,
        req_ver,
        assignment_id,
    ):
        return 2, {"ok": False, "error": "plan_context_mismatch"}

    asg = next((a for a in req_doc.get("assignments", []) if a.get("assignment_id") == assignment_id), None)
    if asg is None:
        return 2, {"ok": False, "error": f"assignment_not_found:{assignment_id}"}
    step = next((s for s in plan_doc.get("steps", []) if s.get("step_id") == step_id), None)
    if step is None:
        return 2, {"ok": False, "error": f"step_not_found:{step_id}"}

    target_git_root = str(req_doc.get("target_git_root") or "90_common/devenv-ai-harness")
    target_repo_kind = str(req_doc.get("target_repo_kind") or "harness_submodule")
    req_scopes = list(req_doc.get("write_scope") or [])
    asg_scopes = list(asg.get("write_scope") or req_scopes)
    step_scopes = list(step.get("write_scope") or [])

    resolved_head = "0" * 40
    if shutil.which("git"):
        try:
            gp = subprocess.run(
                ["git", "-C", str(task_root), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if gp.returncode == 0 and len(gp.stdout.strip()) == 40:
                resolved_head = gp.stdout.strip()
        except Exception:
            pass

    base_pinned = {
        "snapshot_ref": f"refs/harness/snapshots/{task_id}/{run_id}",
        "base_commit": resolved_head,
        "tools": [],
    }

    def _reject_pre_launch(reason: str, isolation_mode: str, failure_cls: str = "scope_violation") -> Tuple[int, Dict[str, Any]]:
        dur = max(0, int((time.monotonic() - t0) * 1000))
        finding = {"severity": "error", "code": "BOUNDARY_REJECTED", "message": reason, "path": None, "line": None}
        chk = _make_scope_and_lint_check(
            task_id=task_id,
            request_version=req_ver,
            assignment_id=assignment_id,
            step_id=step_id,
            run_id=run_id,
            target_git_root=target_git_root,
            status="fail",
            summary=f"Pre-execution boundary rejected run before worker launch: {reason}",
            checked_files=0,
            duration_ms=dur,
            findings=[finding],
        )
        res_p = _write_check_and_result(
            repo_root=repo_root,
            task_root=task_root,
            task_id=task_id,
            request_version=req_ver,
            assignment_id=assignment_id,
            plan_version=plan_ver,
            step_id=step_id,
            run_id=run_id,
            attempt_index=attempt_index,
            target_git_root=target_git_root,
            pinned_inputs=base_pinned,
            boundary_meta={
                "enforced_without_hook": True,
                "isolation_mode": isolation_mode,
                "boundary_established": False,
                "rejection_reason": reason,
            },
            started_at=started_at,
            finished_at=_utc_now(),
            exit_code=None,
            run_status="boundary_rejected",
            facts_verified=False,
            changed_files=[],
            scope_violation_detected=True,
            failure_classification=failure_cls,
            check_doc=chk,
        )
        return 3, {
            "ok": False,
            "run_status": "boundary_rejected",
            "exit_code": None,
            "failure_classification": failure_cls,
            "rejection_reason": reason,
            "worker_invocations": 0,
            "result_path": str(res_p),
        }

    # 1. Verify pinned tool manifests & hashes
    tools_ok, tools_msg, pinned_tools = _verify_pinned_tools(repo_root, step)
    if not tools_ok:
        return _reject_pre_launch(tools_msg, "pre_launch_tool_pin_failed", failure_cls="tool_missing_restore")
    base_pinned["tools"] = pinned_tools

    # 2. Verify write_scope containment (never escape target_git_root or parent request/assignment scope)
    if not step_scopes:
        return _reject_pre_launch("empty_step_write_scope", "unisolated_rejected")
    for sp in step_scopes:
        if _has_unsafe_path_syntax(sp):
            return _reject_pre_launch(f"unsafe_write_scope_syntax:{sp}", "unisolated_rejected")
        sp_stripped = _strip_harness_prefix(str(sp).replace("\\", "/")).lstrip("/")
        if sp_stripped == ".agents" or sp_stripped.startswith((".agents/", ".git/", ".git")) or sp_stripped == ".":
            return _reject_pre_launch(f"protected_harness_metadata_scope_forbidden:{sp}", "unisolated_rejected")
        if target_repo_kind == "harness_submodule":
            sp_norm = str(sp).replace("\\", "/")
            # Reject explicit targeting of parent repo paths (outside submodule)
            if sp_norm.startswith(("00_", "10_", "20_", "30_", "40_", "50_", "60_", "70_", "80_")) or (
                sp_norm.startswith("90_common/") and not sp_norm.startswith(HARNESS_PREFIX) and sp_norm != "90_common/devenv-ai-harness"
            ):
                return _reject_pre_launch(f"parent_repo_scope_forbidden:{sp}", "unisolated_rejected")
        if not _scope_within_outer(sp, asg_scopes) or not _scope_within_outer(sp, req_scopes):
            return _reject_pre_launch(f"step_write_scope_exceeds_outer_scope:{sp}", "unisolated_rejected")

    # 3. Pre-launch check of declared_targets & expected_artifacts
    targets_to_check = list(step.get("expected_artifacts") or []) + list(declared_targets or [])
    for tgt in targets_to_check:
        if _has_unsafe_path_syntax(tgt):
            return _reject_pre_launch(f"target_path_traversal_forbidden:{tgt}", "unisolated_rejected")
        if not _pattern_matches(tgt, step_scopes):
            return _reject_pre_launch(f"target_outside_write_scope:{tgt}", "unisolated_rejected")
        cand = task_root / _strip_harness_prefix(tgt)
        if cand.is_symlink():
            res_cand = pathlib.Path(os.path.realpath(cand))
            try:
                rel_res = res_cand.relative_to(pathlib.Path(os.path.realpath(task_root))).as_posix()
                if not _pattern_matches(rel_res, step_scopes):
                    return _reject_pre_launch(f"target_symlink_escapes_write_scope:{tgt}->{rel_res}", "unisolated_rejected")
            except ValueError:
                return _reject_pre_launch(f"target_symlink_escapes_repo_root:{tgt}", "unisolated_rejected")

    # 4. Scan existing workspace tree for escaping symlinks before spawn
    sym_escapes = _find_escaping_symlinks(task_root, target_scope_patterns=step_scopes)
    if sym_escapes:
        return _reject_pre_launch(sym_escapes[0], "unisolated_rejected")

    # 5. Establish OS isolation boundary (fail closed if unavailable under auto/bwrap)
    iso_ok, iso_mode, iso_reason = _establish_isolation_mode(isolation_driver)
    if not iso_ok:
        return _reject_pre_launch(iso_reason, iso_mode)

    # 5b. Fail closed BEFORE launch when worker_cmd is empty/whitespace (never fake execution)
    if not isinstance(worker_cmd, str) or not worker_cmd.strip():
        return _reject_pre_launch("missing_worker_command", "unisolated_rejected")

    # 6. Write runner-pinned read-only run-context.json
    run_dir.mkdir(parents=True, exist_ok=True)
    ctx_path = run_dir / "run-context.json"
    ctx_payload = {
        "task_root": str(task_root),
        "task_id": task_id,
        "request_version": req_ver,
        "assignment_id": assignment_id,
        "step_id": step_id,
        "run_id": run_id,
        "target_git_root": target_git_root,
        "caller_role": "member",
        "plan_sha256": cv.file_raw_sha256(plan_path),
        "run_token": f"{task_id}:{run_id}",
    }
    ctx_path.write_text(json.dumps(ctx_payload, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(ctx_path, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    except OSError:
        pass

    # Record .runner.pid before invoking worker (README §5.1)
    pid_path = run_dir / ".runner.pid"
    pid_path.write_text(str(os.getpid()), encoding="utf-8")

    # Record expected runner-metadata hashes to detect tampering under mock-strict (AGY-REV-S4-05)
    ctx_rel = f".agents/.tasks/{task_id}/runs/{run_id}/run-context.json"
    pid_rel = f".agents/.tasks/{task_id}/runs/{run_id}/.runner.pid"
    expected_runner_hashes = {
        ctx_rel: hashlib.sha256(ctx_path.read_bytes()).hexdigest(),
        pid_rel: hashlib.sha256(pid_path.read_bytes()).hexdigest(),
    }

    before_snap = _snapshot_tree(task_root)
    exit_code: Optional[int] = 0
    timed_out = False

    env = os.environ.copy()
    env["HARNESS_RUN_CONTEXT_FILE"] = str(ctx_path)
    env["HARNESS_RUN_TOKEN"] = f"{task_id}:{run_id}"
    env["HARNESS_TASK_ID"] = task_id
    env["HARNESS_ASSIGNMENT_ID"] = assignment_id
    env["HARNESS_STEP_ID"] = step_id
    env["HARNESS_RUN_ID"] = run_id
    env["HARNESS_CALLER_ROLE"] = "member"
    env["HARNESS_TASK_ROOT"] = str(task_root)
    env["HARNESS_WRITE_SCOPE"] = os.pathsep.join(step_scopes)

    cleanup_errors: List[str] = []
    eff_timeout = timeout_seconds or (int(step.get("timeout_minutes", 20)) * 60)
    precreated_files: List[pathlib.Path] = []
    created_dirs: List[pathlib.Path] = []
    worker_launched = False
    bind_setup_error: Optional[str] = None
    try:
        if iso_mode == "worktree_ro_bind":
            bwrap_cmd, _, _ = _build_bwrap_bind_args(
                task_root,
                run_dir,
                ctx_path,
                step_scopes,
                precreated_files=precreated_files,
                created_dirs=created_dirs,
            )
            bwrap_cmd.extend(["--", "bash", "-lc", worker_cmd])
            proc_args: Any = bwrap_cmd
            use_shell = False
        else:
            proc_args = worker_cmd
            use_shell = True

        worker_launched = True
        proc = subprocess.run(
            proc_args,
            cwd=str(task_root),
            env=env,
            capture_output=True,
            text=True,
            timeout=eff_timeout,
            shell=use_shell,
        )
        exit_code = proc.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        exit_code = None
    except Exception as exc:
        if not worker_launched:
            bind_setup_error = f"bwrap_bind_setup_failed:{exc}"
        else:
            raise
    finally:
        cleanup_errors.extend(
            _cleanup_precreated_paths(precreated_files, created_dirs, worker_launched=worker_launched)
        )
    if bind_setup_error is not None:
        detail = bind_setup_error if not cleanup_errors else f"{bind_setup_error}; {'; '.join(cleanup_errors)}"
        return _reject_pre_launch(detail, "unisolated_rejected")
    if not worker_launched:
        return _reject_pre_launch("worker_not_launched", "unisolated_rejected")

    after_snap = _snapshot_tree(task_root)
    raw_changed = _diff_snapshots(before_snap, after_snap)

    # Separate internal runner/member handoff files from artifact diffs
    handoff_rel = f".agents/.tasks/{task_id}/runs/{run_id}/handoff.yml"
    artifact_changed: List[str] = []
    violations: List[str] = list(cleanup_errors)
    for rel in raw_changed:
        if rel == handoff_rel:
            continue
        if rel in expected_runner_hashes:
            violations.append(f"worker_tampered_runner_file:{rel}")
            continue
        artifact_changed.append(rel)
        if rel.startswith(PROTECTED_TASK_REL_PREFIXES):
            violations.append(f"worker_modified_protected_harness_state:{rel}")
        elif not _pattern_matches(rel, step_scopes):
            violations.append(f"worker_modified_outside_write_scope:{rel}")

    # Double-check runner metadata integrity even if mtime/size collided
    for mrel, exp_h in expected_runner_hashes.items():
        mp = task_root / mrel
        if not mp.is_file() or hashlib.sha256(mp.read_bytes()).hexdigest() != exp_h:
            msg = f"worker_tampered_runner_file:{mrel}"
            if msg not in violations:
                violations.append(msg)

    post_sym_escapes = _find_escaping_symlinks(task_root, target_scope_patterns=step_scopes)
    violations.extend(post_sym_escapes)

    # Optional Step 4 JEV local contract fixture verification
    if jev_fixture is not None and jev_scenario:
        run_jev_contract_fixture(
            jev_fixture,
            jev_scenario,
            task_root=task_root,
            task_id=task_id,
            request_version=req_ver,
            assignment_id=assignment_id,
            run_id=run_id,
        )

    handoff_file = task_root / handoff_rel
    handoff_valid = False
    handoff_claimed = None
    if handoff_file.is_file():
        try:
            hd = cv.load_yaml_strict(handoff_file)
            if hd.get("claimed_status") in cv.CLAIMED_STATUSES and (
                hd.get("task_id"),
                hd.get("request_version"),
                hd.get("assignment_id"),
                hd.get("step_id"),
                hd.get("run_id"),
            ) == (task_id, req_ver, assignment_id, step_id, run_id):
                handoff_valid = True
                handoff_claimed = hd.get("claimed_status")
        except Exception:
            handoff_valid = False

    findings: List[Dict[str, Any]] = []
    for v in violations:
        findings.append({"severity": "error", "code": "SCOPE_VIOLATION", "message": v, "path": v.split(":", 1)[-1], "line": None})

    scope_violation_detected = bool(violations)
    if scope_violation_detected:
        run_status = "failed"
        failure_cls: Optional[str] = "scope_violation"
        facts_verified = False
        chk_status = "fail"
        chk_summary = f"Gate 2 detected {len(violations)} scope violation(s)"
    elif timed_out:
        run_status = "timed_out"
        failure_cls = "timeout"
        facts_verified = False
        chk_status = "fail"
        chk_summary = "Worker execution timed out"
        findings.append({"severity": "error", "code": "TIMEOUT", "message": chk_summary, "path": None, "line": None})
    elif exit_code != 0:
        run_status = "failed"
        failure_cls = "process_crash"
        facts_verified = False
        chk_status = "fail"
        chk_summary = f"Worker exited with non-zero code {exit_code}"
        findings.append({"severity": "error", "code": "PROCESS_CRASH", "message": chk_summary, "path": None, "line": None})
    elif not handoff_valid:
        run_status = "failed"
        failure_cls = "invalid_output"
        facts_verified = False
        chk_status = "fail"
        chk_summary = "Required member handoff.yml is missing or invalid"
        findings.append({"severity": "error", "code": "MISSING_OR_INVALID_HANDOFF", "message": chk_summary, "path": handoff_rel, "line": None})
    elif handoff_claimed != "completed":
        run_status = "failed"
        failure_cls = "invalid_output"
        facts_verified = False
        chk_status = "fail"
        chk_summary = f"Member reported non-completed status: {handoff_claimed}"
        findings.append({"severity": "error", "code": "MEMBER_NON_COMPLETE", "message": chk_summary, "path": handoff_rel, "line": None})
    else:
        run_status = "passed"
        failure_cls = None
        facts_verified = True
        chk_status = "pass"
        chk_summary = f"Gate 2 scope_and_lint passed ({len(artifact_changed)} file(s) in scope)"

    dur = max(0, int((time.monotonic() - t0) * 1000))
    chk_doc = _make_scope_and_lint_check(
        task_id=task_id,
        request_version=req_ver,
        assignment_id=assignment_id,
        step_id=step_id,
        run_id=run_id,
        target_git_root=target_git_root,
        status=chk_status,
        summary=chk_summary,
        checked_files=max(1, len(artifact_changed)),
        duration_ms=dur,
        findings=findings,
    )

    res_p = _write_check_and_result(
        repo_root=repo_root,
        task_root=task_root,
        task_id=task_id,
        request_version=req_ver,
        assignment_id=assignment_id,
        plan_version=plan_ver,
        step_id=step_id,
        run_id=run_id,
        attempt_index=attempt_index,
        target_git_root=target_git_root,
        pinned_inputs=base_pinned,
        boundary_meta={
            "enforced_without_hook": True,
            "isolation_mode": iso_mode,
            "boundary_established": True,
            "rejection_reason": None,
        },
        started_at=started_at,
        finished_at=_utc_now(),
        exit_code=exit_code,
        run_status=run_status,
        facts_verified=facts_verified,
        changed_files=[
            (HARNESS_PREFIX + f if target_repo_kind == "harness_submodule" and not f.startswith(HARNESS_PREFIX) else f)
            for f in artifact_changed
        ],
        scope_violation_detected=scope_violation_detected,
        failure_classification=failure_cls,
        check_doc=chk_doc,
    )
    ok = run_status == "passed"
    return (0 if ok else 1), {
        "ok": ok,
        "run_status": run_status,
        "exit_code": exit_code,
        "failure_classification": failure_cls,
        "changed_files": artifact_changed,
        "scope_violation_detected": scope_violation_detected,
        "worker_invocations": 1,
        "result_path": str(res_p),
        "run_context_path": str(ctx_path),
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="GCU3 Gate 1/2 Hook-independent Boundary Runner")
    parser.add_argument("--repo-root", default=str(SCRIPT_DIR.parent))
    parser.add_argument("--task-root", required=True)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--assignment-id", required=True)
    parser.add_argument("--step-id", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--attempt-index", type=int, default=1)
    parser.add_argument("--isolation-driver", choices=("auto", "bwrap", "mock-strict"), default="auto")
    parser.add_argument("--worker-cmd", default=None)
    parser.add_argument("--declared-targets-json", default=None)
    parser.add_argument("--jev-fixture", default=None)
    parser.add_argument("--jev-scenario", default=None)
    parser.add_argument("--timeout-seconds", type=int, default=None)
    args = parser.parse_args(argv)

    targets = json.loads(args.declared_targets_json) if args.declared_targets_json else None
    rc, info = run_bounded_step(
        repo_root=pathlib.Path(args.repo_root),
        task_root=pathlib.Path(args.task_root),
        task_id=args.task_id,
        assignment_id=args.assignment_id,
        step_id=args.step_id,
        run_id=args.run_id,
        attempt_index=args.attempt_index,
        isolation_driver=args.isolation_driver,
        worker_cmd=args.worker_cmd,
        declared_targets=targets,
        jev_fixture=pathlib.Path(args.jev_fixture) if args.jev_fixture else None,
        jev_scenario=args.jev_scenario,
        timeout_seconds=args.timeout_seconds,
    )
    print(json.dumps(info, indent=2))
    return rc


if __name__ == "__main__":
    sys.exit(main())
