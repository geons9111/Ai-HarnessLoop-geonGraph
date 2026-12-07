#!/usr/bin/env bash
# 2.2 pmo.sh — Thin Compatibility Wrapper forwarding to python3 scripts/pmo.py
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

die_usage() {
  echo "$1" >&2
  exit 2
}

require_value() {
  local opt="$1"
  local remaining="$2"
  if [[ "${remaining}" -lt 2 ]]; then
    die_usage "Missing value for option: ${opt}"
  fi
}

check_dup() {
  local opt="$1"
  local seen="$2"
  if [[ "${seen}" -ne 0 ]]; then
    die_usage "Duplicate option: ${opt}"
  fi
}

SUBCMD="${1:-}"
if [[ -z "${SUBCMD}" ]]; then
  die_usage "Usage: pmo.sh <submit|wait|handover> [options]"
fi
shift

TASK_ROOT="${REPO_ROOT}"
TASK_ID=""
SESSION_ID="session-001"
CLIENT="antigravity"
LEASE_ID=""

SEEN_TASK_ROOT=0
SEEN_TASK_ID=0
SEEN_CMD_FILE=0
SEEN_ADAPTER=0
SEEN_ISO=0
SEEN_WORKER_CMD=0
SEEN_NO_TICK=0
SEEN_SESSION_ID=0
SEEN_CLIENT=0
SEEN_LEASE_ID=0

case "${SUBCMD}" in
  submit)
    CMD_FILE=""
    ADAPTER=""
    ISOLATION_DRIVER=""
    WORKER_CMD=""
    NO_TICK=0
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --task-root)
          require_value "$1" "$#"
          check_dup "$1" "${SEEN_TASK_ROOT}"
          TASK_ROOT="$2"
          SEEN_TASK_ROOT=1
          shift 2
          ;;
        --task-id)
          require_value "$1" "$#"
          check_dup "$1" "${SEEN_TASK_ID}"
          TASK_ID="$2"
          SEEN_TASK_ID=1
          shift 2
          ;;
        --command-file)
          require_value "$1" "$#"
          check_dup "$1" "${SEEN_CMD_FILE}"
          CMD_FILE="$2"
          SEEN_CMD_FILE=1
          shift 2
          ;;
        --adapter)
          require_value "$1" "$#"
          check_dup "$1" "${SEEN_ADAPTER}"
          ADAPTER="$2"
          SEEN_ADAPTER=1
          shift 2
          ;;
        --isolation-driver)
          require_value "$1" "$#"
          check_dup "$1" "${SEEN_ISO}"
          ISOLATION_DRIVER="$2"
          SEEN_ISO=1
          shift 2
          ;;
        --worker-cmd)
          require_value "$1" "$#"
          check_dup "$1" "${SEEN_WORKER_CMD}"
          WORKER_CMD="$2"
          SEEN_WORKER_CMD=1
          shift 2
          ;;
        --no-tick)
          check_dup "$1" "${SEEN_NO_TICK}"
          NO_TICK=1
          SEEN_NO_TICK=1
          shift
          ;;
        *)
          die_usage "Unknown arg for submit: $1"
          ;;
      esac
    done
    if [[ -z "${TASK_ID}" || -z "${CMD_FILE}" ]]; then
      die_usage "submit requires --task-id and --command-file"
    fi
    ARGS=(
      submit
      --repo-root "${REPO_ROOT}"
      --task-root "${TASK_ROOT}"
      --task-id "${TASK_ID}"
      --command-file "${CMD_FILE}"
    )
    if [[ "${SEEN_ADAPTER}" -ne 0 ]]; then
      ARGS+=(--adapter "${ADAPTER}")
    fi
    if [[ "${SEEN_ISO}" -ne 0 ]]; then
      ARGS+=(--isolation-driver "${ISOLATION_DRIVER}")
    fi
    if [[ "${SEEN_WORKER_CMD}" -ne 0 ]]; then
      ARGS+=(--worker-cmd "${WORKER_CMD}")
    fi
    if [[ "${NO_TICK}" -ne 0 ]]; then
      ARGS+=(--no-tick)
    fi
    exec python3 "${SCRIPT_DIR}/pmo.py" "${ARGS[@]}"
    ;;

  wait)
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --task-root)
          require_value "$1" "$#"
          check_dup "$1" "${SEEN_TASK_ROOT}"
          TASK_ROOT="$2"
          SEEN_TASK_ROOT=1
          shift 2
          ;;
        --task-id)
          require_value "$1" "$#"
          check_dup "$1" "${SEEN_TASK_ID}"
          TASK_ID="$2"
          SEEN_TASK_ID=1
          shift 2
          ;;
        --session-id)
          require_value "$1" "$#"
          check_dup "$1" "${SEEN_SESSION_ID}"
          SESSION_ID="$2"
          SEEN_SESSION_ID=1
          shift 2
          ;;
        *)
          die_usage "Unknown arg for wait: $1"
          ;;
      esac
    done
    if [[ -z "${TASK_ID}" ]]; then
      die_usage "wait requires --task-id"
    fi
    exec python3 "${SCRIPT_DIR}/pmo.py" wait \
      --repo-root "${REPO_ROOT}" \
      --task-root "${TASK_ROOT}" \
      --task-id "${TASK_ID}" \
      --session-id "${SESSION_ID}"
    ;;

  handover)
    NO_TICK=0
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --task-root)
          require_value "$1" "$#"
          check_dup "$1" "${SEEN_TASK_ROOT}"
          TASK_ROOT="$2"
          SEEN_TASK_ROOT=1
          shift 2
          ;;
        --task-id)
          require_value "$1" "$#"
          check_dup "$1" "${SEEN_TASK_ID}"
          TASK_ID="$2"
          SEEN_TASK_ID=1
          shift 2
          ;;
        --client)
          require_value "$1" "$#"
          check_dup "$1" "${SEEN_CLIENT}"
          CLIENT="$2"
          SEEN_CLIENT=1
          shift 2
          ;;
        --session-id)
          require_value "$1" "$#"
          check_dup "$1" "${SEEN_SESSION_ID}"
          SESSION_ID="$2"
          SEEN_SESSION_ID=1
          shift 2
          ;;
        --lease-id)
          require_value "$1" "$#"
          check_dup "$1" "${SEEN_LEASE_ID}"
          LEASE_ID="$2"
          SEEN_LEASE_ID=1
          shift 2
          ;;
        --no-tick)
          check_dup "$1" "${SEEN_NO_TICK}"
          NO_TICK=1
          SEEN_NO_TICK=1
          shift
          ;;
        *)
          die_usage "Unknown arg for handover: $1"
          ;;
      esac
    done
    if [[ -z "${TASK_ID}" ]]; then
      die_usage "handover requires --task-id"
    fi
    ARGS=(
      handover
      --repo-root "${REPO_ROOT}"
      --task-root "${TASK_ROOT}"
      --task-id "${TASK_ID}"
      --client "${CLIENT}"
      --session-id "${SESSION_ID}"
    )
    if [[ "${SEEN_LEASE_ID}" -ne 0 ]]; then
      ARGS+=(--lease-id "${LEASE_ID}")
    fi
    if [[ "${NO_TICK}" -ne 0 ]]; then
      ARGS+=(--no-tick)
    fi
    exec python3 "${SCRIPT_DIR}/pmo.py" "${ARGS[@]}"
    ;;

  *)
    die_usage "Unknown subcommand: ${SUBCMD}"
    ;;
esac
