#!/usr/bin/env bash
# 7.6 install_symlinks.sh — Non-destructive, ownership-verified installation of product-repo symlink entrypoints.
# Respects C10: product repo hosts symlinks only; performs full pre-flight collision/ownership checks before any write/delete.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
SCRIPT_REPO_REAL="$(cd "${REPO_ROOT}" && pwd -P)"

PRODUCT_ROOT=""
HARNESS_REL="90_common/devenv-ai-harness"
HARNESS_REL_SET="false"
ADAPTER_ID=""
REMOVE_MODE="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --product-root) PRODUCT_ROOT="$2"; shift 2 ;;
    --harness-rel) HARNESS_REL="$2"; HARNESS_REL_SET="true"; shift 2 ;;
    --adapter) ADAPTER_ID="$2"; shift 2 ;;
    --remove) REMOVE_MODE="true"; shift ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "${PRODUCT_ROOT}" ]]; then
  echo "Usage: install_symlinks.sh --product-root DIR [--adapter ID] [--harness-rel REL] [--remove]" >&2
  exit 2
fi

if [[ "${HARNESS_REL_SET}" == "false" && -n "${ADAPTER_ID}" ]]; then
  HARNESS_REL="$(python3 -c '
import pathlib, sys
sys.path.insert(0, sys.argv[1])
import adapter_loader as al
cfg = al.load_adapter(pathlib.Path(sys.argv[2]), adapter_id=sys.argv[3])
print(cfg.get("harness_rel") or ".")
' "${SCRIPT_DIR}" "${REPO_ROOT}" "${ADAPTER_ID}")"
fi

if [[ "${HARNESS_REL}" == "." ]]; then
  echo "Standalone layout (harness_rel='.'): skipping product-repo symlinks unless --harness-rel is specified"
  exit 0
fi

PROD_ABS="$(cd "${PRODUCT_ROOT}" && pwd)"
PROD_REAL="$(cd "${PRODUCT_ROOT}" && pwd -P)"
HARNESS_ABS="${PROD_ABS}/${HARNESS_REL}"
if [[ ! -d "${HARNESS_ABS}" ]]; then
  echo "Harness directory not found: ${HARNESS_ABS}" >&2
  exit 1
fi
HARNESS_REAL="$(cd "${HARNESS_ABS}" && pwd -P)"
if [[ "${HARNESS_REAL}" != "${PROD_REAL}/"* ]]; then
  echo "Refusing: harness path escapes approved product checkout (${HARNESS_REAL} not inside ${PROD_REAL})" >&2
  exit 3
fi
if [[ "${HARNESS_REAL}" != "${SCRIPT_REPO_REAL}" ]]; then
  echo "Refusing: target harness path (${HARNESS_REAL}) does not match approved executing submodule (${SCRIPT_REPO_REAL})" >&2
  exit 3
fi

LINK_TARGETS=(
  ".github/agents:agents"
  ".github/hooks:hooks"
  ".github/skills:skills"
  ".agents/hooks.json:.agents/hooks.json"
  ".agents/rules:.agents/rules"
)

is_managed_target() {
  local cur="$1"
  local expected="$2"
  [[ "${cur}" == "${expected}" ]]
}

# Pre-flight validation across ALL 5 targets BEFORE any mutation or removal
for pair in "${LINK_TARGETS[@]}"; do
  LINK_REL="${pair%%:*}"
  SRC_REL="${pair##*:}"
  LINK_ABS="${PROD_ABS}/${LINK_REL}"
  PARENT_DIR="$(dirname "${LINK_ABS}")"
  SRC_ABS="${HARNESS_ABS}/${SRC_REL}"
  TARGET_REL="../${HARNESS_REL}/${SRC_REL}"

  if [[ "${REMOVE_MODE}" != "true" ]]; then
    if [[ ! -e "${SRC_ABS}" ]]; then
      echo "Refusing: source target missing inside approved harness: ${SRC_ABS}" >&2
      exit 3
    fi
    SRC_REAL="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "${SRC_ABS}")"
    if [[ "${SRC_REAL}" != "${HARNESS_REAL}/"* ]]; then
      echo "Refusing: source target escapes approved harness (${SRC_ABS} -> ${SRC_REAL})" >&2
      exit 3
    fi
  fi

  if [[ -L "${PARENT_DIR}" ]]; then
    echo "Refusing: symlink parent directory not permitted: ${PARENT_DIR} -> $(readlink "${PARENT_DIR}")" >&2
    exit 3
  elif [[ -e "${PARENT_DIR}" ]]; then
    if [[ ! -d "${PARENT_DIR}" ]]; then
      echo "Refusing: parent path is not a directory: ${PARENT_DIR}" >&2
      exit 3
    fi
    PARENT_REAL="$(cd "${PARENT_DIR}" && pwd -P)"
    if [[ "${PARENT_REAL}" != "${PROD_REAL}/"* ]]; then
      echo "Refusing: parent directory escapes product checkout: ${PARENT_REAL}" >&2
      exit 3
    fi
  fi

  if [[ "${REMOVE_MODE}" == "true" ]]; then
    if [[ -L "${LINK_ABS}" ]]; then
      CUR_TARGET="$(readlink "${LINK_ABS}")"
      if ! is_managed_target "${CUR_TARGET}" "${TARGET_REL}"; then
        echo "Refusing to remove foreign symlink not managed by this installer: ${LINK_REL} -> ${CUR_TARGET}" >&2
        exit 3
      fi
    elif [[ -e "${LINK_ABS}" ]]; then
      echo "Refusing to remove non-symlink existing path: ${LINK_ABS}" >&2
      exit 3
    fi
  else
    if [[ -L "${LINK_ABS}" ]]; then
      CUR_TARGET="$(readlink "${LINK_ABS}")"
      if ! is_managed_target "${CUR_TARGET}" "${TARGET_REL}"; then
        echo "Refusing to overwrite foreign symlink: ${LINK_REL} -> ${CUR_TARGET}" >&2
        exit 3
      fi
    elif [[ -e "${LINK_ABS}" ]]; then
      echo "Refusing to overwrite non-symlink existing path: ${LINK_ABS}" >&2
      exit 3
    fi
  fi
done

# Apply validated changes atomically per entry
for pair in "${LINK_TARGETS[@]}"; do
  LINK_REL="${pair%%:*}"
  SRC_REL="${pair##*:}"
  LINK_ABS="${PROD_ABS}/${LINK_REL}"
  TARGET_REL="../${HARNESS_REL}/${SRC_REL}"

  if [[ "${REMOVE_MODE}" == "true" ]]; then
    if [[ -L "${LINK_ABS}" ]]; then
      rm "${LINK_ABS}"
      echo "Removed symlink: ${LINK_REL}"
    fi
  else
    mkdir -p "$(dirname "${LINK_ABS}")"
    if [[ -L "${LINK_ABS}" ]]; then
      ln -sfn "${TARGET_REL}" "${LINK_ABS}"
    else
      ln -s "${TARGET_REL}" "${LINK_ABS}"
    fi
    echo "Installed symlink: ${LINK_REL} -> ${TARGET_REL}"
  fi
done
