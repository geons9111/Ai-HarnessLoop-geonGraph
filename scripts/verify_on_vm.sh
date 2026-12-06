#!/usr/bin/env bash
# Pre-Check / Dry-Run Verification Script for Linux / WSL / Azure VM (NOT a cutover approval).
# Explicitly tracks PASS / FAIL / NOT_RUN per check and never masks skipped or failed checks as PASS.
set -uo pipefail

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

set +e
ADAPTER_META="$(python3 -c '
import pathlib, sys
sys.path.insert(0, sys.argv[1])
import adapter_loader as al
aid = al.resolve_adapter_id(pathlib.Path(sys.argv[2]), adapter_id=sys.argv[3] or None)
cfg = al.load_adapter(pathlib.Path(sys.argv[2]), adapter_id=aid)
print(aid)
print(cfg.get("runtime", {}).get("confinement_mode", ""))
' "${SCRIPT_DIR}" "${HARNESS_ROOT}" "${ADAPTER_ID}" 2>&1)"
ADAPTER_RC=$?
set -e
if [[ "${ADAPTER_RC}" -ne 0 ]]; then
  echo "ERROR: failed to load harness adapter (exit=${ADAPTER_RC}): ${ADAPTER_META}" >&2
  echo ""
  echo "=== PRE-CHECK SUMMARY (adapter=${ADAPTER_ID:-<auto>}) — NOT A CUTOVER APPROVAL ==="
  echo "  FAIL | 0_adapter_load | ${ADAPTER_META}"
  echo "Counts: PASS=0 FAIL=1 NOT_RUN=0"
  echo "PRE-CHECK RESULT: FAIL"
  exit 4
fi
ADAPTER_ID="$(printf '%s\n' "${ADAPTER_META}" | sed -n '1p')"
CONFINEMENT_MODE="$(printf '%s\n' "${ADAPTER_META}" | sed -n '2p')"
if [[ -z "${ADAPTER_ID}" || -z "${CONFINEMENT_MODE}" ]]; then
  echo "ERROR: adapter metadata resolved empty" >&2
  echo "PRE-CHECK RESULT: FAIL"
  exit 4
fi

PASS_COUNT=0
FAIL_COUNT=0
NOT_RUN_COUNT=0
SUMMARY_LINES=()

record_result() {
  local name="$1"
  local status="$2"
  local detail="$3"
  SUMMARY_LINES+=("${status} | ${name} | ${detail}")
  case "${status}" in
    PASS) ((PASS_COUNT+=1)) ;;
    FAIL) ((FAIL_COUNT+=1)) ;;
    NOT_RUN) ((NOT_RUN_COUNT+=1)) ;;
  esac
}

echo "=== [1/6] Full Python unittest suite (adapter=${ADAPTER_ID}, confinement=${CONFINEMENT_MODE}) ==="
cd "${HARNESS_ROOT}"
if python3 -m unittest discover -s tests -v; then
  record_result "1_unittest" "PASS" "unittest discover -s tests passed"
else
  record_result "1_unittest" "FAIL" "unittest suite returned non-zero"
fi

echo "=== [2/6] Harness tool/skill self-diagnostics & Gate 4 pre-commit ==="
if python3 scripts/check_team_harness.py --selftest && python3 .githooks/pre-commit --adapter "${ADAPTER_ID}"; then
  record_result "2_selftest_and_gate4" "PASS" "check_team_harness --selftest & gate4 --adapter ${ADAPTER_ID}"
else
  record_result "2_selftest_and_gate4" "FAIL" "selftest or gate4 pre-commit failed"
fi

echo "=== [3/6] Check OS confinement availability (${CONFINEMENT_MODE}) ==="
if [[ "${CONFINEMENT_MODE}" == "bwrap_required" ]]; then
  if command -v bwrap >/dev/null 2>&1; then
    record_result "3_os_confinement" "PASS" "$(bwrap --version 2>&1 | head -n 1)"
  else
    echo "ERROR: bwrap is required under adapter=${ADAPTER_ID} (runtime.confinement_mode=bwrap_required)" >&2
    record_result "3_os_confinement" "FAIL" "bwrap missing under bwrap_required"
  fi
elif [[ "${CONFINEMENT_MODE}" == "bwrap_if_available" ]]; then
  if command -v bwrap >/dev/null 2>&1; then
    record_result "3_os_confinement" "PASS" "$(bwrap --version 2>&1 | head -n 1)"
  else
    echo "WARN: bwrap not installed (recorded as NOT_RUN under adapter=${ADAPTER_ID})"
    record_result "3_os_confinement" "NOT_RUN" "bwrap absent (confinement_mode=bwrap_if_available)"
  fi
else
  record_result "3_os_confinement" "NOT_RUN" "confinement_mode=${CONFINEMENT_MODE} skips bwrap"
fi

echo "=== [4/6] systemd user unit syntax check ==="
if command -v systemd-analyze >/dev/null 2>&1; then
  if systemd-analyze verify systemd/harness-pmo.service systemd/harness-board-watch.service systemd/harness-board-watch.timer; then
    record_result "4_systemd_verify" "PASS" "systemd-analyze verify passed cleanly"
  else
    record_result "4_systemd_verify" "FAIL" "systemd-analyze verify reported errors"
  fi
else
  record_result "4_systemd_verify" "NOT_RUN" "systemd-analyze command not found"
fi

if [[ -n "${PRODUCT_ROOT}" && -d "${PRODUCT_ROOT}" ]]; then
  echo "=== [5/6] Product symlink resolution check ==="
  SYM_OK="true"
  for rel in ".github/agents" ".github/hooks" ".github/skills" ".agents/hooks.json" ".agents/rules"; do
    if [[ ! -L "${PRODUCT_ROOT}/${rel}" || ! -e "${PRODUCT_ROOT}/${rel}" ]]; then
      echo "Missing or broken symlink: ${rel}" >&2
      SYM_OK="false"
    fi
  done
  if [[ "${SYM_OK}" == "true" ]]; then
    record_result "5_product_symlinks" "PASS" "all 5 product symlinks exist and resolve (CLI live read check required separately)"
  else
    record_result "5_product_symlinks" "FAIL" "missing or broken symlink under ${PRODUCT_ROOT}"
  fi

  if [[ "${ADAPTER_ID}" == "gcu3" ]]; then
    echo "=== [6/6] GCU3 adapter Doxygen exclusion check ==="
    DOXY_FOUND="false"
    DOXY_OK="true"
    for cand in "build/doxygen" "docs/doxygen" "out/doxygen"; do
      if [[ -d "${PRODUCT_ROOT}/${cand}" ]]; then
        DOXY_FOUND="true"
        if ! python3 adapters/gcu3/check_doxygen_exclusion.py --portal-root "${PRODUCT_ROOT}/${cand}"; then
          DOXY_OK="false"
        fi
      fi
    done
    if [[ "${DOXY_FOUND}" == "false" ]]; then
      record_result "6_doxygen_exclusion" "NOT_RUN" "no generated Doxygen directory found under ${PRODUCT_ROOT}"
    elif [[ "${DOXY_OK}" == "true" ]]; then
      record_result "6_doxygen_exclusion" "PASS" "zero leaks in generated Doxygen directory"
    else
      record_result "6_doxygen_exclusion" "FAIL" "Doxygen exclusion check found leaks"
    fi
  else
    record_result "6_doxygen_exclusion" "NOT_RUN" "not applicable for adapter=${ADAPTER_ID}"
  fi
else
  record_result "5_product_symlinks" "NOT_RUN" "--product-root not supplied or missing"
  record_result "6_doxygen_exclusion" "NOT_RUN" "--product-root not supplied or missing"
fi

echo ""
echo "=== PRE-CHECK SUMMARY (adapter=${ADAPTER_ID}) — NOT A CUTOVER APPROVAL ==="
for line in "${SUMMARY_LINES[@]}"; do
  echo "  ${line}"
done
echo "Counts: PASS=${PASS_COUNT} FAIL=${FAIL_COUNT} NOT_RUN=${NOT_RUN_COUNT}"

if [[ "${FAIL_COUNT}" -gt 0 ]]; then
  echo "PRE-CHECK RESULT: FAIL" >&2
  exit 3
elif [[ "${NOT_RUN_COUNT}" -gt 0 ]]; then
  echo "PRE-CHECK RESULT: PARTIAL_PASS_WITH_NOT_RUN (cannot be used as cutover PASS)"
  exit 0
else
  echo "PRE-CHECK RESULT: ALL_PRECHECKS_PASS (runtime CLI/worker/daemon SC & PM approval still govern cutover)"
  exit 0
fi
