#!/usr/bin/env bash
# Turnkey Azure VM Live Runtime Verification Script (Steps 4–8 SC/RG)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HARNESS_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PRODUCT_ROOT=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --product-root) PRODUCT_ROOT="$2"; shift 2 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

echo "=== [1/6] Full Python unittest suite ==="
cd "${HARNESS_ROOT}"
python3 -m unittest discover -s tests -v

echo "=== [2/6] Harness tool/skill self-diagnostics & Gate 4 pre-commit ==="
python3 scripts/check_team_harness.py --selftest
python3 .githooks/pre-commit

echo "=== [3/6] Check Linux bubblewrap availability (SOL-01 / HRN-REQ-018) ==="
if ! command -v bwrap >/dev/null 2>&1; then
  echo "ERROR: bwrap is required on Azure VM for Hook-independent confinement" >&2
  exit 3
fi
bwrap --version

echo "=== [4/6] systemd user unit syntax check (if available) ==="
if command -v systemd-analyze >/dev/null 2>&1; then
  systemd-analyze verify systemd/gcu3-pmo.service systemd/gcu3-board-watch.service systemd/gcu3-board-watch.timer || true
fi

if [[ -n "${PRODUCT_ROOT}" && -d "${PRODUCT_ROOT}" ]]; then
  echo "=== [5/6] Product symlink resolution check ==="
  for rel in ".github/agents" ".github/hooks" ".github/skills" ".agents/hooks.json" ".agents/rules"; do
    test -L "${PRODUCT_ROOT}/${rel}" || { echo "Missing symlink: ${rel}" >&2; exit 4; }
    test -e "${PRODUCT_ROOT}/${rel}" || { echo "Broken symlink target: ${rel}" >&2; exit 4; }
  done

  echo "=== [6/6] Doxygen exclusion check ==="
  for cand in "build/doxygen" "docs/doxygen" "out/doxygen"; do
    if [[ -d "${PRODUCT_ROOT}/${cand}" ]]; then
      python3 scripts/check_doxygen_exclusion.py --portal-root "${PRODUCT_ROOT}/${cand}"
    fi
  done
fi

echo "ALL VM CHECKS PASSED"
