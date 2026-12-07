#!/usr/bin/env python3
"""Project & Runtime Adapter Loader for the Generic AI Harness Loop.

Resolves and strictly validates project-specific settings, OS/runtime policies,
and optional doc_lint policies from adapters/<id>/adapter.yml. Rejects malformed
YAML, duplicate keys, unknown keys, malformed types, or unknown enum values
instead of silently falling back to defaults.
"""
from __future__ import annotations

import copy
import os
import pathlib
import posixpath
import re
from typing import Any, Dict, List, Mapping, Optional, Tuple

import yaml

ALLOWED_RUNTIME_OS = {"auto", "linux", "wsl", "windows"}
ALLOWED_CONFINEMENT_MODES = {"bwrap_required", "bwrap_if_available", "process_snapshot"}
ALLOWED_DAEMON_MANAGERS = {"manual", "systemd_user", "systemd_user_optional", "background_python"}
ALLOWED_SHELLS = {"sh", "bash", "powershell"}
ALLOWED_SYMLINK_STRATEGIES = {"direct_path", "posix_symlink"}
ALLOWED_EXTERNAL_LINT = {"off", "required"}

ALLOWED_CONFIG_ADAPTER_KEYS = {"schema_version", "active_adapter"}
ALLOWED_RUNTIME_KEYS = {"os", "confinement_mode", "daemon_manager", "shell", "symlink_strategy"}
ALLOWED_DOC_LINT_KEYS = {
    "doc_rules_enabled",
    "external_lint",
    "lint_runner_path",
    "lint_runner_sha256",
    "markdownlint_config",
    "timeout_sec",
    "formal_doc_prefixes",
    "task_ref_exempt_prefixes",
    "extra_doc_checks",
}
ALLOWED_ADAPTER_KEYS = {
    "schema_version",
    "adapter_id",
    "display_name",
    "product_repo_name",
    "harness_rel",
    "forbidden_product_prefixes",
    "approved_product_symlink_roots",
    "long_running_build_hints",
    "post_build_checks",
    "runtime",
    "doc_lint",
}

SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")

DEFAULT_RUNTIME: Dict[str, Any] = {
    "os": "auto",
    "confinement_mode": "bwrap_if_available",
    "daemon_manager": "manual",
    "shell": "sh",
    "symlink_strategy": "direct_path",
}

DEFAULT_DOC_LINT: Dict[str, Any] = {
    "doc_rules_enabled": True,
    "external_lint": "off",
    "lint_runner_path": None,
    "lint_runner_sha256": None,
    "markdownlint_config": None,
    "timeout_sec": 60,
    "formal_doc_prefixes": [],
    "task_ref_exempt_prefixes": [
        ".agents/",
        "templates/",
        "tests/fixtures/",
        "docs/",
        "skills/",
    ],
    "extra_doc_checks": [],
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
    "runtime": copy.deepcopy(DEFAULT_RUNTIME),
    "doc_lint": copy.deepcopy(DEFAULT_DOC_LINT),
}


class _UniqueKeySafeLoader(yaml.SafeLoader):
    """YAML SafeLoader that rejects duplicate mapping keys."""


def _construct_mapping_unique(
    loader: _UniqueKeySafeLoader, node: yaml.MappingNode, deep: bool = False
) -> Dict[Any, Any]:
    mapping: Dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ValueError(f"Duplicate YAML key: {key!r}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeySafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_mapping_unique,
)


def parse_yaml_bytes_strict(raw: bytes, *, path_label: str = "adapter.yml") -> Any:
    """Decode UTF-8 bytes and parse YAML strictly, normalizing errors to ValueError."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path_label}: invalid YAML: {exc}") from exc
    try:
        return yaml.load(text, Loader=_UniqueKeySafeLoader)
    except yaml.YAMLError as exc:
        raise ValueError(f"{path_label}: invalid YAML: {exc}") from exc
    except ValueError as exc:
        raise ValueError(f"{path_label}: invalid YAML: {exc}") from exc


def _is_strict_pos_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 1


def _validate_relative_path_str(val: Any, *, field_name: str, path_label: str) -> str:
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{path_label}: {field_name} must be a non-empty relative path string")
    raw = val.replace("\\", "/")
    if raw.startswith("/") or _DRIVE_PREFIX_RE.match(raw):
        raise ValueError(f"{path_label}: {field_name} must be a relative path, got {val!r}")
    segs = [s for s in raw.split("/") if s != ""]
    if any(s == ".." for s in segs):
        raise ValueError(f"{path_label}: {field_name} must not contain '..' segment, got {val!r}")
    norm = posixpath.normpath(raw)
    if norm in {"", ".."} or norm.startswith("../") or norm.startswith("/"):
        raise ValueError(f"{path_label}: {field_name} is invalid relative path: {val!r}")
    return norm


def _normalize_doc_prefix(val: Any, *, field_name: str, path_label: str) -> str:
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{path_label}: {field_name} entries must be non-empty strings")
    raw = val.replace("\\", "/")
    if raw.startswith("/") or _DRIVE_PREFIX_RE.match(raw):
        raise ValueError(f"{path_label}: {field_name} must not contain absolute path {val!r}")
    segs = [s for s in raw.split("/") if s != ""]
    if not segs or any(s == ".." for s in segs):
        raise ValueError(f"{path_label}: {field_name} must not contain '..' segment: {val!r}")
    norm = posixpath.normpath(raw)
    if norm in {"", ".", ".."} or norm.startswith("../") or norm.startswith("/"):
        raise ValueError(f"{path_label}: {field_name} invalid prefix: {val!r}")
    return norm


def _validate_prefix_list(val: Any, *, field_name: str, path_label: str) -> List[str]:
    if not isinstance(val, list):
        raise ValueError(f"{path_label}: {field_name} must be a list of strings")
    seen: set[str] = set()
    norms: List[str] = []
    for item in val:
        norm = _normalize_doc_prefix(item, field_name=field_name, path_label=path_label)
        if norm in seen:
            raise ValueError(f"{path_label}: {field_name} contains duplicate prefix {item!r} (normalized: {norm!r})")
        seen.add(norm)
        norms.append(norm)
    return norms


def validate_config_adapter_doc(doc: Any, *, path_label: str = "config/adapter.yml") -> None:
    """Strictly validate config/adapter.yml schema."""
    if not isinstance(doc, dict):
        raise ValueError(f"{path_label}: config/adapter.yml must be a YAML mapping")
    unknown = set(doc.keys()) - ALLOWED_CONFIG_ADAPTER_KEYS
    if unknown:
        raise ValueError(f"{path_label}: unknown keys in config/adapter.yml: {sorted(unknown)}")
    if doc.get("schema_version") != "1.0":
        raise ValueError(f"{path_label}: schema_version must be '1.0', got {doc.get('schema_version')!r}")
    active = doc.get("active_adapter")
    if active is not None:
        if not isinstance(active, str) or not active.strip():
            raise ValueError(f"{path_label}: active_adapter must be null or a non-empty string")
        _validate_adapter_id_token(active.strip(), path_label=path_label)


def _validate_adapter_id_token(aid: str, *, path_label: str = "adapter_id") -> str:
    if not isinstance(aid, str) or not aid.strip():
        raise ValueError(f"{path_label}: adapter_id must be a non-empty string")
    s = aid.strip()
    if "/" in s or "\\" in s or s in {".", ".."} or ".." in s:
        raise ValueError(f"{path_label}: invalid adapter_id {aid!r}")
    return s


def validate_doc_lint_section(
    dl: Any,
    *,
    path_label: str = "adapter.yml",
    merged_formal: Optional[List[str]] = None,
    merged_exempt: Optional[List[str]] = None,
) -> None:
    """Strictly validate the doc_lint mapping in an adapter manifest."""
    if not isinstance(dl, dict):
        raise ValueError(f"{path_label}: doc_lint must be a mapping, got {type(dl).__name__}")
    unknown = set(dl.keys()) - ALLOWED_DOC_LINT_KEYS
    if unknown:
        raise ValueError(f"{path_label}: unknown keys in doc_lint: {sorted(unknown)}")

    if "doc_rules_enabled" in dl and not isinstance(dl["doc_rules_enabled"], bool):
        raise ValueError(f"{path_label}: doc_lint.doc_rules_enabled must be bool")

    if "external_lint" in dl:
        ev = dl["external_lint"]
        if not isinstance(ev, str) or ev not in ALLOWED_EXTERNAL_LINT:
            raise ValueError(
                f"{path_label}: doc_lint.external_lint must be one of {sorted(ALLOWED_EXTERNAL_LINT)}, got {ev!r}"
            )

    if "lint_runner_path" in dl and dl["lint_runner_path"] is not None:
        _validate_relative_path_str(dl["lint_runner_path"], field_name="doc_lint.lint_runner_path", path_label=path_label)

    if "lint_runner_sha256" in dl and dl["lint_runner_sha256"] is not None:
        sv = dl["lint_runner_sha256"]
        if not isinstance(sv, str) or not SHA256_RE.match(sv):
            raise ValueError(f"{path_label}: doc_lint.lint_runner_sha256 must match ^sha256:[0-9a-f]{{64}}$")

    if "markdownlint_config" in dl and dl["markdownlint_config"] is not None:
        _validate_relative_path_str(
            dl["markdownlint_config"], field_name="doc_lint.markdownlint_config", path_label=path_label
        )

    if "timeout_sec" in dl and not _is_strict_pos_int(dl["timeout_sec"]):
        raise ValueError(f"{path_label}: doc_lint.timeout_sec must be a positive integer")

    formal_norms: List[str] = []
    if "formal_doc_prefixes" in dl:
        formal_norms = _validate_prefix_list(
            dl["formal_doc_prefixes"], field_name="doc_lint.formal_doc_prefixes", path_label=path_label
        )
    elif merged_formal is not None:
        formal_norms = _validate_prefix_list(
            merged_formal, field_name="doc_lint.formal_doc_prefixes", path_label=path_label
        )

    exempt_norms: List[str] = []
    if "task_ref_exempt_prefixes" in dl:
        exempt_norms = _validate_prefix_list(
            dl["task_ref_exempt_prefixes"], field_name="doc_lint.task_ref_exempt_prefixes", path_label=path_label
        )
    elif merged_exempt is not None:
        exempt_norms = _validate_prefix_list(
            merged_exempt, field_name="doc_lint.task_ref_exempt_prefixes", path_label=path_label
        )

    overlap = set(formal_norms) & set(exempt_norms)
    if overlap:
        raise ValueError(
            f"{path_label}: doc_lint.formal_doc_prefixes and task_ref_exempt_prefixes overlap: {sorted(overlap)}"
        )

    if "extra_doc_checks" in dl:
        ec = dl["extra_doc_checks"]
        if not isinstance(ec, list):
            raise ValueError(f"{path_label}: doc_lint.extra_doc_checks must be a list")
        if len(ec) > 0:
            raise ValueError("doc_lint_unapproved_extra_check")


def validate_adapter_doc(doc: Any, *, expected_adapter_id: Optional[str] = None, path_label: str = "adapter.yml") -> None:
    """Strictly validate adapter YAML types, unknown keys, runtime enums, and doc_lint policy."""
    if not isinstance(doc, dict):
        raise ValueError(f"Adapter manifest must be a YAML mapping: {path_label}")
    unknown_top = set(doc.keys()) - ALLOWED_ADAPTER_KEYS
    if unknown_top:
        raise ValueError(f"{path_label}: unknown top-level keys: {sorted(unknown_top)}")
    if doc.get("schema_version") != "1.0":
        raise ValueError(f"{path_label}: schema_version must be '1.0', got {doc.get('schema_version')!r}")
    aid = doc.get("adapter_id")
    if not isinstance(aid, str) or not aid.strip():
        raise ValueError(f"{path_label}: adapter_id must be a non-empty string")
    _validate_adapter_id_token(aid, path_label=path_label)
    if expected_adapter_id is not None and aid != expected_adapter_id:
        raise ValueError(f"{path_label}: adapter_id {aid!r} does not match directory {expected_adapter_id!r}")
    if "display_name" in doc and not isinstance(doc["display_name"], str):
        raise ValueError(f"{path_label}: display_name must be a string")
    hrel = doc.get("harness_rel")
    if not isinstance(hrel, str) or not hrel.strip():
        raise ValueError(f"{path_label}: harness_rel must be a non-empty string")
    hrel_raw = hrel.replace("\\", "/")
    if hrel_raw.startswith("/") or _DRIVE_PREFIX_RE.match(hrel_raw) or any(s == ".." for s in hrel_raw.split("/")):
        raise ValueError(f"{path_label}: harness_rel must be a safe relative path, got {hrel!r}")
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
        unknown_rt = set(rt.keys()) - ALLOWED_RUNTIME_KEYS
        if unknown_rt:
            raise ValueError(f"{path_label}: unknown keys in runtime: {sorted(unknown_rt)}")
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

    if "doc_lint" in doc:
        dl = doc["doc_lint"]
        merged_formal = (
            dl["formal_doc_prefixes"]
            if isinstance(dl, dict) and "formal_doc_prefixes" in dl
            else list(DEFAULT_DOC_LINT["formal_doc_prefixes"])
        )
        merged_exempt = (
            dl["task_ref_exempt_prefixes"]
            if isinstance(dl, dict) and "task_ref_exempt_prefixes" in dl
            else list(DEFAULT_DOC_LINT["task_ref_exempt_prefixes"])
        )
        validate_doc_lint_section(
            dl,
            path_label=path_label,
            merged_formal=merged_formal,
            merged_exempt=merged_exempt,
        )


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


def _read_policy_yaml(
    repo_root: pathlib.Path,
    rel_posix: str,
    *,
    policy_files_snapshot: Optional[Mapping[str, bytes]] = None,
) -> Tuple[Any, str]:
    if policy_files_snapshot is not None:
        if rel_posix not in policy_files_snapshot:
            raise FileNotFoundError(f"Missing policy file in snapshot: {rel_posix}")
        raw = policy_files_snapshot[rel_posix]
        if not isinstance(raw, (bytes, bytearray)):
            raise ValueError(f"{rel_posix}: snapshot value must be bytes")
        return parse_yaml_bytes_strict(bytes(raw), path_label=rel_posix), rel_posix
    full_path = repo_root.resolve() / rel_posix
    if not full_path.is_file():
        raise FileNotFoundError(f"Missing harness policy file: {full_path}")
    return parse_yaml_bytes_strict(full_path.read_bytes(), path_label=str(full_path)), str(full_path)


def resolve_adapter_id(
    repo_root: pathlib.Path,
    adapter_id: Optional[str] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    policy_files_snapshot: Optional[Mapping[str, bytes]] = None,
) -> str:
    """Resolve active adapter ID: explicit arg > HARNESS_ADAPTER env > config/adapter.yml > 'default'."""
    if adapter_id is not None:
        return _validate_adapter_id_token(adapter_id, path_label="adapter_id")
    env_map = os.environ if env is None else env
    env_val = str(env_map.get("HARNESS_ADAPTER") or "").strip()
    if env_val:
        return _validate_adapter_id_token(env_val, path_label="HARNESS_ADAPTER")

    cfg_rel = "config/adapter.yml"
    if policy_files_snapshot is not None:
        if cfg_rel in policy_files_snapshot:
            data = parse_yaml_bytes_strict(bytes(policy_files_snapshot[cfg_rel]), path_label=cfg_rel)
            validate_config_adapter_doc(data, path_label=cfg_rel)
            active = data.get("active_adapter")
            if active is not None:
                return active.strip()
        return "default"

    cfg_path = repo_root.resolve() / "config" / "adapter.yml"
    if cfg_path.exists():
        if not cfg_path.is_file():
            raise ValueError(f"{cfg_path}: config/adapter.yml must be a regular file")
        data = parse_yaml_bytes_strict(cfg_path.read_bytes(), path_label=str(cfg_path))
        validate_config_adapter_doc(data, path_label=str(cfg_path))
        active = data.get("active_adapter")
        if active is not None:
            return active.strip()
    return "default"


def load_adapter(
    repo_root: pathlib.Path,
    adapter_id: Optional[str] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    policy_files_snapshot: Optional[Mapping[str, bytes]] = None,
) -> Dict[str, Any]:
    """Load and strictly validate adapter definition merged over DEFAULT_ADAPTER.

    Always validates the chosen adapter first, then validates adapters/default/adapter.yml
    existence and schema when chosen != 'default' (without inheriting default/adapter.yml values).
    """
    repo_root = repo_root.resolve()
    chosen = resolve_adapter_id(
        repo_root,
        adapter_id=adapter_id,
        env=env,
        policy_files_snapshot=policy_files_snapshot,
    )
    chosen_rel = f"adapters/{chosen}/adapter.yml"
    doc, path_label = _read_policy_yaml(repo_root, chosen_rel, policy_files_snapshot=policy_files_snapshot)
    validate_adapter_doc(doc, expected_adapter_id=chosen, path_label=path_label)

    if chosen != "default":
        def_rel = "adapters/default/adapter.yml"
        def_doc, def_label = _read_policy_yaml(repo_root, def_rel, policy_files_snapshot=policy_files_snapshot)
        validate_adapter_doc(def_doc, expected_adapter_id="default", path_label=def_label)

    merged = copy.deepcopy(DEFAULT_ADAPTER)
    for k, v in doc.items():
        if k in {"runtime", "doc_lint"}:
            continue
        merged[k] = copy.deepcopy(v)

    rt = copy.deepcopy(DEFAULT_RUNTIME)
    if isinstance(doc.get("runtime"), dict):
        rt.update(copy.deepcopy(doc["runtime"]))
    merged["runtime"] = rt

    dl = copy.deepcopy(DEFAULT_DOC_LINT)
    if isinstance(doc.get("doc_lint"), dict):
        dl.update(copy.deepcopy(doc["doc_lint"]))
    merged["doc_lint"] = dl

    return copy.deepcopy(merged)


def resolve_doc_lint_policy(
    harness_root: pathlib.Path,
    adapter_id: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    cli_overrides: Optional[Mapping[str, Any]] = None,
    *,
    policy_files_snapshot: Optional[Mapping[str, bytes]] = None,
) -> Dict[str, Any]:
    """Resolve effective doc_lint policy with strict env/CLI validation and no-downgrade rule."""
    harness_root_res = harness_root.resolve()
    adapter = load_adapter(
        harness_root_res,
        adapter_id=adapter_id,
        env=env,
        policy_files_snapshot=policy_files_snapshot,
    )
    policy = copy.deepcopy(adapter["doc_lint"])

    env_map = os.environ if env is None else env
    if "HARNESS_EXTERNAL_LINT" in env_map:
        raw_env = env_map.get("HARNESS_EXTERNAL_LINT")
        if raw_env is not None and raw_env != "":
            if raw_env not in ALLOWED_EXTERNAL_LINT:
                raise ValueError(
                    f"HARNESS_EXTERNAL_LINT must be empty or one of {sorted(ALLOWED_EXTERNAL_LINT)}, got {raw_env!r}"
                )
            if policy["external_lint"] == "required" and raw_env == "off":
                raise ValueError("doc_lint_policy_downgrade_denied")
            policy["external_lint"] = raw_env

    if cli_overrides:
        unknown_cli = set(cli_overrides.keys()) - {"external_lint"}
        if unknown_cli:
            raise ValueError(f"Unsupported doc_lint cli_overrides keys: {sorted(unknown_cli)}")
        cli_ext = cli_overrides.get("external_lint")
        if cli_ext is not None:
            if not isinstance(cli_ext, str) or cli_ext not in ALLOWED_EXTERNAL_LINT:
                raise ValueError(
                    f"cli external_lint must be one of {sorted(ALLOWED_EXTERNAL_LINT)}, got {cli_ext!r}"
                )
            if policy["external_lint"] == "required" and cli_ext == "off":
                raise ValueError("doc_lint_policy_downgrade_denied")
            policy["external_lint"] = cli_ext

    for pkey in ("lint_runner_path", "markdownlint_config"):
        pval = policy.get(pkey)
        if pval is not None:
            rel_norm = _validate_relative_path_str(pval, field_name=f"doc_lint.{pkey}", path_label="doc_lint_policy")
            policy[pkey] = str((harness_root_res / rel_norm).resolve())

    return copy.deepcopy(policy)


def resolve_effective_harness_rel(
    *,
    root_kind: str,
    adapter: Mapping[str, Any],
    actual_harness_rel: Optional[str] = None,
) -> str:
    """Single canonical resolver for effective_harness_rel across Gate 2, Gate 4, and CLI."""
    if root_kind not in {"harness", "product"}:
        raise ValueError(f"Invalid root_kind: {root_kind!r}")
    raw_hrel = str(adapter.get("harness_rel") or "").replace("\\", "/").strip()
    if not raw_hrel or raw_hrel.startswith("/") or _DRIVE_PREFIX_RE.match(raw_hrel):
        raise ValueError(f"Invalid adapter harness_rel: {adapter.get('harness_rel')!r}")
    if any(seg == ".." for seg in raw_hrel.split("/")):
        raise ValueError(f"adapter harness_rel must not contain '..': {adapter.get('harness_rel')!r}")
    norm_hrel = posixpath.normpath(raw_hrel)
    if norm_hrel in {"", ".."} or norm_hrel.startswith("../") or norm_hrel.startswith("/"):
        raise ValueError(f"Invalid normalized adapter harness_rel: {norm_hrel!r}")

    if root_kind == "harness":
        return "."

    if norm_hrel == ".":
        raise ValueError("adapter_harness_rel_mismatch_for_product_root")
    if actual_harness_rel is not None:
        actual_raw = str(actual_harness_rel).replace("\\", "/").strip()
        if not actual_raw or actual_raw.startswith("/") or _DRIVE_PREFIX_RE.match(actual_raw) or any(
            seg == ".." for seg in actual_raw.split("/")
        ):
            raise ValueError(f"Invalid actual_harness_rel: {actual_harness_rel!r}")
        actual_norm = posixpath.normpath(actual_raw)
        if norm_hrel != actual_norm:
            raise ValueError("adapter_harness_rel_mismatch")
    return norm_hrel


def _longest_prefix_match_len(policy_rel: str, prefixes: List[str]) -> int:
    best = 0
    for pref in prefixes:
        pn = _normalize_doc_prefix(pref, field_name="doc_prefix", path_label="doc_lint")
        if policy_rel == pn or policy_rel.startswith(pn + "/"):
            if len(pn) > best:
                best = len(pn)
    return best


def normalize_doc_policy_target(
    rel_posix: str,
    *,
    root_kind: str,
    adapter: Mapping[str, Any],
    effective_harness_rel: str,
) -> Dict[str, Any]:
    """Classify target path into harness vs product region and determine DOC_TASK_RECORD_REF_FORBIDDEN applicability."""
    rel_norm = posixpath.normpath(str(rel_posix).replace("\\", "/"))
    while rel_norm.startswith("./"):
        rel_norm = rel_norm[2:]

    if root_kind == "harness":
        in_harness = True
        policy_rel = rel_norm
    elif root_kind == "product":
        h_prefix = f"{effective_harness_rel}/"
        if rel_norm.startswith(h_prefix):
            in_harness = True
            policy_rel = rel_norm[len(h_prefix):]
        else:
            in_harness = False
            policy_rel = rel_norm
    else:
        raise ValueError(f"Invalid root_kind: {root_kind!r}")

    adapter_dl = adapter.get("doc_lint") if isinstance(adapter.get("doc_lint"), dict) else DEFAULT_DOC_LINT
    adapter_formal = list(adapter_dl.get("formal_doc_prefixes", DEFAULT_DOC_LINT["formal_doc_prefixes"]))
    adapter_exempt = list(adapter_dl.get("task_ref_exempt_prefixes", DEFAULT_DOC_LINT["task_ref_exempt_prefixes"]))

    adapter_hrel = posixpath.normpath(str(adapter.get("harness_rel") or ".").replace("\\", "/"))
    if in_harness:
        if adapter_hrel != ".":
            formal_prefixes = list(DEFAULT_DOC_LINT["formal_doc_prefixes"])
            exempt_prefixes = list(DEFAULT_DOC_LINT["task_ref_exempt_prefixes"])
        else:
            formal_prefixes = adapter_formal
            exempt_prefixes = adapter_exempt
    else:
        formal_prefixes = adapter_formal
        exempt_prefixes = adapter_exempt

    if in_harness and policy_rel in {"README.md", "architecture.md"}:
        applicable = False
    else:
        best_formal = _longest_prefix_match_len(policy_rel, formal_prefixes)
        best_exempt = _longest_prefix_match_len(policy_rel, exempt_prefixes)
        if best_formal > 0 or best_exempt > 0:
            applicable = best_formal > best_exempt
        elif len(formal_prefixes) == 0:
            applicable = True
        else:
            applicable = False

    return {
        "in_harness": in_harness,
        "policy_rel": policy_rel,
        "task_ref_check_applicable": applicable,
        "formal_doc_prefixes": formal_prefixes,
        "task_ref_exempt_prefixes": exempt_prefixes,
    }
