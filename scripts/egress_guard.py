#!/usr/bin/env python3
"""6.4 egress_guard.py — Fail-Closed Outbound Egress & Confidentiality Guard (SOL-07, HRN-REQ-029).

Scans candidate payloads before ANY external JEV/Decision/MAI or Web tool acquisition call.
Blocks immediately (`allowed: false`) on:
- Credentials / tokens / private keys / connection strings / internal bearer secrets
- Product source code paths or proprietary identifiers (`00_input/`..`80_*`, `gcu3-platform`, proprietary C/H code blocks)
- Any PM free-text injection (`pm_free_text_included: true` or disallowed keys)
- Guard execution errors (fail-closed -> `status: blocked_guard_error`)
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Tuple

SENSITIVE_PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    ("PRIVATE_KEY_PEM", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("API_TOKEN_SECRET", re.compile(r"(?i)(?:\b(?:api[_-]?key|secret|token|password|passwd|bearer)\b\s*[:=]\s*['\"]?[A-Za-z0-9_\-\.]{8,}|\bbearer\s+[A-Za-z0-9._~+/=-]{8,}|\bapikey_[A-Za-z0-9_]{16,}\b)")),
    ("AZURE_CONNECTION_STRING", re.compile(r"(?i)(?:DefaultEndpointsProtocol=|AccountKey=|SharedAccessSignature=)")),
    ("PRODUCT_REPO_SOURCE_PATH", re.compile(r"\b(?:00_input|10_|20_|30_|40_|50_|60_|70_|80_)[A-Za-z0-9_/-]*")),
    ("PRODUCT_CODE_SNIPPET", re.compile(r"(?:^|\s)#include\s+[<\"][A-Za-z0-9_./-]+\.h[>\"]", re.MULTILINE)),
    ("INTERNAL_HOST_URI", re.compile(r"https?://[A-Za-z0-9.-]*\.(?:local|internal|corp|kubota)\b", re.IGNORECASE)),
]


def _scan_strings(obj: Any, path: str = "$") -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    if isinstance(obj, str):
        out.append((path, obj))
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            out.extend(_scan_strings(item, f"{path}[{i}]"))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and isinstance(v, (str, int, float)):
                out.append((f"{path}.{k}", f"{k}={v}"))
            out.extend(_scan_strings(v, f"{path}.{k}"))
    return out


def _has_forbidden_pm_text(obj: Any, path: str = "$") -> Optional[str]:
    if isinstance(obj, dict):
        if obj.get("pm_free_text_included") is True or "pm_free_text" in obj or "user_prompt" in obj:
            return path
        for k, v in obj.items():
            hit = _has_forbidden_pm_text(v, f"{path}.{k}")
            if hit:
                return hit
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            hit = _has_forbidden_pm_text(item, f"{path}[{i}]")
            if hit:
                return hit
    return None


def inspect_outbound_payload(payload: Any, *, enforce_no_pm_free_text: bool = True) -> Dict[str, Any]:
    """Inspect payload prior to outbound egress. Never raises; exceptions become blocked_guard_error."""
    checked_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        findings: List[Dict[str, str]] = []
        if payload is None:
            return {
                "checked_at": checked_at,
                "status": "blocked_guard_error",
                "blocked": True,
                "allowed": False,
                "findings": [{"code": "EMPTY_PAYLOAD", "path": "$", "message": "Payload is None (fail-closed)"}],
            }
        if enforce_no_pm_free_text:
            pm_hit = _has_forbidden_pm_text(payload)
            if pm_hit:
                findings.append({"code": "PM_FREE_TEXT_FORBIDDEN", "path": pm_hit, "message": "PM/user free text prohibited in JEV egress"})

        for jpath, text in _scan_strings(payload):
            for code, rx in SENSITIVE_PATTERNS:
                if rx.search(text):
                    findings.append({"code": code, "path": jpath, "message": f"Matched restricted egress pattern: {code}"})

        if findings:
            return {
                "checked_at": checked_at,
                "status": "blocked_sensitive",
                "blocked": True,
                "allowed": False,
                "findings": findings,
            }
        return {
            "checked_at": checked_at,
            "status": "pass",
            "blocked": False,
            "allowed": True,
            "findings": [],
        }
    except Exception as exc:
        return {
            "checked_at": checked_at,
            "status": "blocked_guard_error",
            "blocked": True,
            "allowed": False,
            "findings": [{"code": "GUARD_INTERNAL_ERROR", "path": "$", "message": str(exc)}],
        }


def main() -> int:
    raw = sys.stdin.read().strip()
    try:
        obj = json.loads(raw) if raw else None
    except Exception:
        res = inspect_outbound_payload(None)
        print(json.dumps(res, indent=2))
        return 2
    res = inspect_outbound_payload(obj)
    print(json.dumps(res, indent=2))
    return 0 if res["allowed"] else 2


if __name__ == "__main__":
    sys.exit(main())
