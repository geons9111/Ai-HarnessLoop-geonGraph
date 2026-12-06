#!/usr/bin/env python3
"""Project & Runtime Adapter Loader for the Generic AI Harness Loop.

Resolves project-specific settings and OS/runtime policies (submodule relative path,
protected directory prefixes, bwrap confinement policy, daemon manager, shell,
long-running build hints, post-build checks) cleanly from adapters/<id>/adapter.yml
without hardcoding environment assumptions in the core.
"""
from __future__ import annotations

import os
import pathlib
from typing import Any, Dict, List, Optional

import yaml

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
    if adapter_id and isinstance(adapter_id, str) and adapter_id.strip():
        return adapter_id.strip()
    env_val = os.environ.get("HARNESS_ADAPTER", "").strip()
    if env_val:
        return env_val
    cfg_path = repo_root.resolve() / "config" / "adapter.yml"
    if cfg_path.is_file():
        data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            active = data.get("active_adapter")
            if isinstance(active, str) and active.strip():
                return active.strip()
    return "default"


def load_adapter(repo_root: pathlib.Path, adapter_id: Optional[str] = None) -> Dict[str, Any]:
    """Load adapter definition merged over DEFAULT_ADAPTER (including runtime defaults)."""
    repo_root = repo_root.resolve()
    chosen = resolve_adapter_id(repo_root, adapter_id=adapter_id)
    apath = repo_root / "adapters" / chosen / "adapter.yml"
    if not apath.is_file():
        if chosen == "default":
            out = dict(DEFAULT_ADAPTER)
            out["runtime"] = dict(DEFAULT_RUNTIME)
            return out
        raise FileNotFoundError(f"Unknown harness adapter '{chosen}': missing {apath}")
    doc = yaml.safe_load(apath.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise ValueError(f"Adapter manifest must be a YAML mapping: {apath}")
    merged = dict(DEFAULT_ADAPTER)
    merged.update(doc)
    rt = dict(DEFAULT_RUNTIME)
    if isinstance(doc.get("runtime"), dict):
        rt.update(doc["runtime"])
    merged["runtime"] = rt
    merged["adapter_id"] = str(merged.get("adapter_id") or chosen)
    return merged
