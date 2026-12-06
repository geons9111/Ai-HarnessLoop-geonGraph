#!/usr/bin/env bash
# 2.2 pmo.sh — Operator / PM Entrypoint (submit / wait / handover)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

SUBCMD="${1:-}"
if [[ -z "${SUBCMD}" ]]; then
  echo "Usage: pmo.sh <submit|wait|handover> [options]" >&2
  exit 2
fi
shift

TASK_ROOT="${REPO_ROOT}"
TASK_ID=""
SESSION_ID="session-001"
CLIENT="antigravity"
LEASE_ID=""

case "${SUBCMD}" in
  submit)
    CMD_FILE=""
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --task-root) TASK_ROOT="$2"; shift 2 ;;
        --task-id) TASK_ID="$2"; shift 2 ;;
        --command-file) CMD_FILE="$2"; shift 2 ;;
        *) echo "Unknown arg: $1" >&2; exit 2 ;;
      esac
    done
    if [[ -z "${TASK_ID}" || -z "${CMD_FILE}" ]]; then
      echo "submit requires --task-id and --command-file" >&2; exit 2
    fi
    INBOX_DIR="${TASK_ROOT}/.agents/.tasks/${TASK_ID}/inbox"
    mkdir -p "${INBOX_DIR}"
    BASENAME="$(basename "${CMD_FILE}")"
    if [[ -e "${INBOX_DIR}/${BASENAME}" ]]; then
      echo "Refusing overwrite of existing inbox command: ${BASENAME}" >&2; exit 3
    fi
    cp "${CMD_FILE}" "${INBOX_DIR}/${BASENAME}"
    exec python3 "${SCRIPT_DIR}/pmo.py" tick --repo-root "${REPO_ROOT}" --task-root "${TASK_ROOT}" --task-id "${TASK_ID}"
    ;;
  wait)
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --task-root) TASK_ROOT="$2"; shift 2 ;;
        --task-id) TASK_ID="$2"; shift 2 ;;
        --session-id) SESSION_ID="$2"; shift 2 ;;
        *) echo "Unknown arg: $1" >&2; exit 2 ;;
      esac
    done
    if [[ -z "${TASK_ID}" ]]; then
      echo "wait requires --task-id" >&2; exit 2
    fi
    exec python3 "${SCRIPT_DIR}/pmo.py" wait --repo-root "${REPO_ROOT}" --task-root "${TASK_ROOT}" --task-id "${TASK_ID}" --session-id "${SESSION_ID}"
    ;;
  handover)
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --task-root) TASK_ROOT="$2"; shift 2 ;;
        --task-id) TASK_ID="$2"; shift 2 ;;
        --client) CLIENT="$2"; shift 2 ;;
        --session-id) SESSION_ID="$2"; shift 2 ;;
        --lease-id) LEASE_ID="$2"; shift 2 ;;
        *) echo "Unknown arg: $1" >&2; exit 2 ;;
      esac
    done
    if [[ -z "${TASK_ID}" ]]; then
      echo "handover requires --task-id" >&2; exit 2
    fi
    TS="$(date -u +%Y%m%dT%H%M%SZ)"
    SESS_SLUG="$(printf '%s' "${SESSION_ID}" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9')"
    while [[ ${#SESS_SLUG} -lt 4 ]]; do SESS_SLUG="${SESS_SLUG}0"; done
    if [[ -z "${LEASE_ID}" ]]; then
      LEASE_ID="LEASE-${TS}-${SESS_SLUG}"
    fi
    CMD_ID="CMD-${TS}-handover-${SESS_SLUG}"
    INBOX_FILE="${TASK_ROOT}/.agents/.tasks/${TASK_ID}/inbox/${CMD_ID}.yml"
    if [[ -e "${INBOX_FILE}" ]]; then
      echo "Refusing overwrite of existing handover command: ${INBOX_FILE}" >&2; exit 3
    fi
    mkdir -p "$(dirname "${INBOX_FILE}")"
    cat > "${INBOX_FILE}" <<EOF
schema_version: "1.0"
command_id: "${CMD_ID}"
task_id: "${TASK_ID}"
created_at: "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
sender_role: "pm"
sender_id: "${SESSION_ID}"
sender_client: "${CLIENT}"
lease_id: "${LEASE_ID}"
lease_epoch: 0
action: "handover"
request_version: 1
target_assignment_id: null
target_step_id: null
expected_result_set_hash: null
payload_ref: null
EOF
    exec python3 "${SCRIPT_DIR}/pmo.py" tick --repo-root "${REPO_ROOT}" --task-root "${TASK_ROOT}" --task-id "${TASK_ID}"
    ;;
  *)
    echo "Unknown subcommand: ${SUBCMD}" >&2
    exit 2
    ;;
esac
