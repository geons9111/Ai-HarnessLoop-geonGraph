#!/usr/bin/env python3
"""Project Adapter Loader for the Generic AI Harness Loop.

Resolves project-specific settings (submodule relative path, protected directory
prefixes, long-running build hints, post-build checks) cleanly from adapters/<id>/adapter.yml
without hardcoding project semantics in the core.
"""
from __future__ import annotations

import os
import pathlib
from typing import Any, Dict, List, Optional

import yaml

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
    """Load adapter definition merged over DEFAULT_ADAPTER; raises FileNotFoundError if unknown."""
    repo_root = repo_root.resolve()
    chosen = resolve_adapter_id(repo_root, adapter_id=adapter_id)
    apath = repo_root / "adapters" / chosen / "adapter.yml"
    if not apath.is_file():
        if chosen == "default":
            return dict(DEFAULT_ADAPTER)
        raise FileNotFoundError(f"Unknown harness adapter '{chosen}': missing {apath}")
    doc = yaml.safe_load(apath.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise ValueError(f"Adapter manifest must be a YAML mapping: {apath}")
    merged = dict(DEFAULT_ADAPTER)
    merged.update(doc)
    merged["adapter_id"] = str(merged.get("adapter_id") or chosen)
    return merged
