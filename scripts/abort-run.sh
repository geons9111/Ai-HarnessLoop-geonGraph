#!/usr/bin/env bash
# 2.5 abort-run.sh — Terminate a timed-out or aborted worker run and record failure evidence.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

TASK_ROOT=""
TASK_ID=""
RUN_ID=""
REASON="timeout"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --task-root) TASK_ROOT="$2"; shift 2 ;;
    --task-id) TASK_ID="$2"; shift 2 ;;
    --run-id) RUN_ID="$2"; shift 2 ;;
    --reason) REASON="$2"; shift 2 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "${TASK_ROOT}" || -z "${TASK_ID}" || -z "${RUN_ID}" ]]; then
  echo "Usage: abort-run.sh --task-root DIR --task-id HRN-... --run-id RUN-... [--reason timeout|abort]" >&2
  exit 2
fi

TASK_ROOT_ABS="$(cd "${TASK_ROOT}" && pwd)"
PID_FILE="${TASK_ROOT_ABS}/.agents/.tasks/${TASK_ID}/runs/${RUN_ID}/.runner.pid"

if [[ -f "${PID_FILE}" ]]; then
  TARGET_PID="$(cat "${PID_FILE}" 2>/dev/null || echo "")"
  if [[ -n "${TARGET_PID}" ]] && kill -0 "${TARGET_PID}" 2>/dev/null; then
    kill -TERM -- "-${TARGET_PID}" 2>/dev/null || kill -TERM "${TARGET_PID}" 2>/dev/null || true
    sleep 2
    kill -KILL "${TARGET_PID}" 2>/dev/null || true
  fi
fi

exec python3 "${SCRIPT_DIR}/pmo.py" abort-run \
  --repo-root "${REPO_ROOT}" \
  --task-root "${TASK_ROOT_ABS}" \
  --task-id "${TASK_ID}" \
  --run-id "${RUN_ID}" \
  --reason "${REASON}"
