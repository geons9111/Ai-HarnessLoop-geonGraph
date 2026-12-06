#!/usr/bin/env python3
"""Project & Runtime Adapter Loader for the Generic AI Harness Loop.

Resolves and strictly validates project-specific settings and OS/runtime policies
from adapters/<id>/adapter.yml. Rejects malformed types or unknown enum values
instead of silently falling back to defaults.
"""
from __future__ import annotations

import os
import pathlib
from typing import Any, Dict, List, Optional

import yaml

ALLOWED_RUNTIME_OS = {"auto", "linux", "wsl", "windows"}
ALLOWED_CONFINEMENT_MODES = {"bwrap_required", "bwrap_if_available", "process_snapshot"}
ALLOWED_DAEMON_MANAGERS = {"manual", "systemd_user", "systemd_user_optional", "background_python"}
ALLOWED_SHELLS = {"sh", "bash", "powershell"}
ALLOWED_SYMLINK_STRATEGIES = {"direct_path", "posix_symlink"}

DEFAULT_RUNTIME: Dict[str, Any] = {
    "os": "auto",
    "confinement_mode": "bwrap_if_available",
    "daemon_manager": "manual",
    "shell": "sh",
    "symlink_strategy": "direct_path",
}

DEFAULT_ADAPTER: Dict[str, Any] = {
    "schema_version": "1.0",
    "adapter_id": "default",
    "display_name": "Generic AI Harness Loop",
    "product_repo_name": None,
    "harness_rel": ".",
    "forbidden_product_prefixes": [],
    "approved_product_symlink_roots": [
        ".github/agents",
        ".github/hooks",
        ".github/skills",
        ".agents",
        "AGENTS.md",
    ],
    "long_running_build_hints": [],
    "post_build_checks": [],
    "runtime": dict(DEFAULT_RUNTIME),
}


def validate_adapter_doc(doc: Any, *, expected_adapter_id: Optional[str] = None, path_label: str = "adapter.yml") -> None:
    """Strictly validate adapter YAML types and runtime policy enums."""
    if not isinstance(doc, dict):
        raise ValueError(f"Adapter manifest must be a YAML mapping: {path_label}")
    if doc.get("schema_version") != "1.0":
        raise ValueError(f"{path_label}: schema_version must be '1.0', got {doc.get('schema_version')!r}")
    aid = doc.get("adapter_id")
    if not isinstance(aid, str) or not aid.strip():
        raise ValueError(f"{path_label}: adapter_id must be a non-empty string")
    if expected_adapter_id is not None and aid != expected_adapter_id:
        raise ValueError(f"{path_label}: adapter_id {aid!r} does not match directory {expected_adapter_id!r}")
    hrel = doc.get("harness_rel")
    if not isinstance(hrel, str) or not hrel.strip():
        raise ValueError(f"{path_label}: harness_rel must be a non-empty string")
    prn = doc.get("product_repo_name")
    if prn is not None and not isinstance(prn, str):
        raise ValueError(f"{path_label}: product_repo_name must be string or null")

    for lkey in ("forbidden_product_prefixes", "approved_product_symlink_roots", "long_running_build_hints", "post_build_checks"):
        if lkey in doc:
            val = doc[lkey]
            if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                raise ValueError(f"{path_label}: {lkey} must be a list of strings")

    if "runtime" in doc:
        rt = doc["runtime"]
        if not isinstance(rt, dict):
            raise ValueError(f"{path_label}: runtime must be a mapping, got {type(rt).__name__}")
        enum_checks = (
            ("os", ALLOWED_RUNTIME_OS),
            ("confinement_mode", ALLOWED_CONFINEMENT_MODES),
            ("daemon_manager", ALLOWED_DAEMON_MANAGERS),
            ("shell", ALLOWED_SHELLS),
            ("symlink_strategy", ALLOWED_SYMLINK_STRATEGIES),
        )
        for rk, allowed in enum_checks:
            if rk in rt:
                rv = rt[rk]
                if not isinstance(rv, str) or rv not in allowed:
                    raise ValueError(f"{path_label}: runtime.{rk} must be one of {sorted(allowed)}, got {rv!r}")


def list_adapters(repo_root: pathlib.Path) -> List[str]:
    """Return sorted adapter IDs discovered under <repo_root>/adapters/."""
    adir = repo_root.resolve() / "adapters"
    if not adir.is_dir():
        return []
    found: List[str] = []
    for sub in sorted(adir.iterdir()):
        if sub.is_dir() and (sub / "adapter.yml").is_file():
            found.append(sub.name)
    return found


def resolve_adapter_id(repo_root: pathlib.Path, adapter_id: Optional[str] = None) -> str:
    """Resolve active adapter ID: explicit arg > HARNESS_ADAPTER env > config/adapter.yml > 'default'."""
    if adapter_id is not None:
        if not isinstance(adapter_id, str) or not adapter_id.strip():
            raise ValueError("Explicit adapter_id must be a non-empty string")
        return adapter_id.strip()
    env_val = os.environ.get("HARNESS_ADAPTER", "").strip()
    if env_val:
        return env_val
    cfg_path = repo_root.resolve() / "config" / "adapter.yml"
    if cfg_path.is_file():
        data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"{cfg_path}: config/adapter.yml must be a YAML mapping")
        active = data.get("active_adapter")
        if active is not None:
            if not isinstance(active, str) or not active.strip():
                raise ValueError(f"{cfg_path}: active_adapter must be a non-empty string")
            return active.strip()
    return "default"


def load_adapter(repo_root: pathlib.Path, adapter_id: Optional[str] = None) -> Dict[str, Any]:
    """Load and strictly validate adapter definition merged over DEFAULT_ADAPTER."""
    repo_root = repo_root.resolve()
    chosen = resolve_adapter_id(repo_root, adapter_id=adapter_id)
    apath = repo_root / "adapters" / chosen / "adapter.yml"
    if not apath.is_file():
        raise FileNotFoundError(f"Unknown harness adapter '{chosen}': missing {apath}")
    doc = yaml.safe_load(apath.read_text(encoding="utf-8"))
    validate_adapter_doc(doc, expected_adapter_id=chosen, path_label=str(apath))
    merged = dict(DEFAULT_ADAPTER)
    merged.update(doc)
    rt = dict(DEFAULT_RUNTIME)
    if isinstance(doc.get("runtime"), dict):
        rt.update(doc["runtime"])
    merged["runtime"] = rt
    return merged
