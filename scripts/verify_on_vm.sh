#!/usr/bin/env bash
# Turnkey Linux / WSL / Azure VM Live Runtime Verification Script (Generic Core + Project Adapter)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HARNESS_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PRODUCT_ROOT=""
ADAPTER_ID="${HARNESS_ADAPTER:-}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --product-root) PRODUCT_ROOT="$2"; shift 2 ;;
    --adapter) ADAPTER_ID="$2"; shift 2 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "${ADAPTER_ID}" ]]; then
  ADAPTER_ID="$(python3 -c '
import pathlib, sys
sys.path.insert(0, sys.argv[1])
import adapter_loader as al
print(al.resolve_adapter_id(pathlib.Path(sys.argv[2])))
' "${SCRIPT_DIR}" "${HARNESS_ROOT}")"
fi

CONFINEMENT_MODE="$(python3 -c '
import pathlib, sys
sys.path.insert(0, sys.argv[1])
import adapter_loader as al
cfg = al.load_adapter(pathlib.Path(sys.argv[2]), adapter_id=sys.argv[3])
print(cfg.get("runtime", {}).get("confinement_mode", "bwrap_if_available"))
' "${SCRIPT_DIR}" "${HARNESS_ROOT}" "${ADAPTER_ID}")"

echo "=== [1/6] Full Python unittest suite (adapter=${ADAPTER_ID}, confinement=${CONFINEMENT_MODE}) ==="
cd "${HARNESS_ROOT}"
python3 -m unittest discover -s tests -v

echo "=== [2/6] Harness tool/skill self-diagnostics & Gate 4 pre-commit ==="
python3 scripts/check_team_harness.py --selftest
python3 .githooks/pre-commit --adapter "${ADAPTER_ID}"

echo "=== [3/6] Check OS confinement availability (${CONFINEMENT_MODE}) ==="
if [[ "${CONFINEMENT_MODE}" == "bwrap_required" ]]; then
  if ! command -v bwrap >/dev/null 2>&1; then
    echo "ERROR: bwrap is required under adapter=${ADAPTER_ID} (runtime.confinement_mode=bwrap_required)" >&2
    exit 3
  fi
  bwrap --version
elif [[ "${CONFINEMENT_MODE}" == "bwrap_if_available" ]]; then
  if command -v bwrap >/dev/null 2>&1; then
    bwrap --version
  else
    echo "WARN: bwrap not installed (continuing under adapter=${ADAPTER_ID}, confinement_mode=bwrap_if_available)"
  fi
else
  echo "INFO: confinement_mode=${CONFINEMENT_MODE}; skipping Linux bwrap check"
fi

echo "=== [4/6] systemd user unit syntax check (if available) ==="
if command -v systemd-analyze >/dev/null 2>&1; then
  systemd-analyze verify systemd/harness-pmo.service systemd/harness-board-watch.service systemd/harness-board-watch.timer || true
fi

if [[ -n "${PRODUCT_ROOT}" && -d "${PRODUCT_ROOT}" ]]; then
  echo "=== [5/6] Product symlink resolution check ==="
  for rel in ".github/agents" ".github/hooks" ".github/skills" ".agents/hooks.json" ".agents/rules"; do
    test -L "${PRODUCT_ROOT}/${rel}" || { echo "Missing symlink: ${rel}" >&2; exit 4; }
    test -e "${PRODUCT_ROOT}/${rel}" || { echo "Broken symlink target: ${rel}" >&2; exit 4; }
  done

  if [[ "${ADAPTER_ID}" == "gcu3" ]]; then
    echo "=== [6/6] GCU3 adapter Doxygen exclusion check ==="
    for cand in "build/doxygen" "docs/doxygen" "out/doxygen"; do
      if [[ -d "${PRODUCT_ROOT}/${cand}" ]]; then
        python3 adapters/gcu3/check_doxygen_exclusion.py --portal-root "${PRODUCT_ROOT}/${cand}"
      fi
    done
  else
    echo "=== [6/6] Adapter post-build checks (adapter=${ADAPTER_ID}: none) ==="
  fi
fi

echo "ALL VM CHECKS PASSED (adapter=${ADAPTER_ID})"
