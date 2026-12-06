#!/usr/bin/env bash
# 2.4 delegate-copilot.sh — Gate 1 + Isolated Execution + Gate 2 (4.4 result.yml integrated)
# Replaces legacy wrapper; establishes Hook-independent pre-execution confinement BEFORE
# invoking Copilot CLI Worker (architecture.md §2.1, HRN-REQ-018).
# Note: run-task.sh and make_result.py are NOT separate scripts (merged here + boundary_runner.py).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

TASK_ROOT=""
TASK_ID=""
ASSIGNMENT_ID=""
STEP_ID=""
RUN_ID=""
ATTEMPT_INDEX="1"
ISOLATION_DRIVER="auto"
JEV_FIXTURE=""
JEV_SCENARIO=""
WORKER_CMD=""

usage() {
  cat <<'EOF'
Usage: delegate-copilot.sh --task-root DIR --task-id HRN-... --assignment-id ASG-.. --step-id STEP-.. --run-id RUN-.. [--attempt-index N] [--isolation-driver auto|bwrap|mock-strict] [--jev-fixture PATH --jev-scenario NAME] [--worker-cmd CMD]
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --task-root) TASK_ROOT="$2"; shift 2 ;;
    --task-id) TASK_ID="$2"; shift 2 ;;
    --assignment-id) ASSIGNMENT_ID="$2"; shift 2 ;;
    --step-id) STEP_ID="$2"; shift 2 ;;
    --run-id) RUN_ID="$2"; shift 2 ;;
    --attempt-index) ATTEMPT_INDEX="$2"; shift 2 ;;
    --isolation-driver) ISOLATION_DRIVER="$2"; shift 2 ;;
    --jev-fixture) JEV_FIXTURE="$2"; shift 2 ;;
    --jev-scenario) JEV_SCENARIO="$2"; shift 2 ;;
    --worker-cmd) WORKER_CMD="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z "${TASK_ROOT}" || -z "${TASK_ID}" || -z "${ASSIGNMENT_ID}" || -z "${STEP_ID}" || -z "${RUN_ID}" ]]; then
  echo "Missing required arguments" >&2
  usage >&2
  exit 2
fi

TASK_ROOT_ABS="$(cd "${TASK_ROOT}" && pwd)"
RUN_DIR="${TASK_ROOT_ABS}/.agents/.tasks/${TASK_ID}/runs/${RUN_ID}"
mkdir -p "${RUN_DIR}"

# Submodule-scoped snapshot BEFORE delegating (C10: product git diff cannot see submodule files)
SNAPSHOT_REF="refs/harness/snapshots/${TASK_ID}/${RUN_ID}"
if command -v git >/dev/null 2>&1; then
  TOPLEVEL="$(git -C "${TASK_ROOT_ABS}" rev-parse --show-toplevel 2>/dev/null || echo "")"
  if [[ -n "${TOPLEVEL}" && "$(cd "${TOPLEVEL}" && pwd -P)" == "$(cd "${TASK_ROOT_ABS}" && pwd -P)" ]]; then
    HEAD_SHA="$(git -C "${TASK_ROOT_ABS}" rev-parse HEAD 2>/dev/null || echo "")"
    if [[ -n "${HEAD_SHA}" ]]; then
      git -C "${TASK_ROOT_ABS}" update-ref "${SNAPSHOT_REF}" "${HEAD_SHA}" || true
    fi
  fi
fi

# Delegate all Gate 1 pre-execution boundary checks, read-only run-context.json creation,
# isolated worker invocation, and Gate 2 result.yml/scope_and_lint.check.json emission
# to the trusted Python runner (fail-closed if OS isolation is absent).
CMD=(
  python3 "${SCRIPT_DIR}/boundary_runner.py"
  --repo-root "${REPO_ROOT}"
  --task-root "${TASK_ROOT_ABS}"
  --task-id "${TASK_ID}"
  --assignment-id "${ASSIGNMENT_ID}"
  --step-id "${STEP_ID}"
  --run-id "${RUN_ID}"
  --attempt-index "${ATTEMPT_INDEX}"
  --isolation-driver "${ISOLATION_DRIVER}"
)

if [[ -n "${JEV_FIXTURE}" ]]; then
  CMD+=(--jev-fixture "${JEV_FIXTURE}")
fi
if [[ -n "${JEV_SCENARIO}" ]]; then
  CMD+=(--jev-scenario "${JEV_SCENARIO}")
fi
if [[ -n "${WORKER_CMD}" ]]; then
  CMD+=(--worker-cmd "${WORKER_CMD}")
fi

exec "${CMD[@]}"
