#!/usr/bin/env bash
# 7.6 install_symlinks.sh — Non-destructive installation of product-repo symlink entrypoints to submodule.
# Respects C10: product repo hosts symlinks only; real files live inside 90_common/devenv-ai-harness/.
set -euo pipefail

PRODUCT_ROOT=""
HARNESS_REL="90_common/devenv-ai-harness"
REMOVE_MODE="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --product-root) PRODUCT_ROOT="$2"; shift 2 ;;
    --harness-rel) HARNESS_REL="$2"; shift 2 ;;
    --remove) REMOVE_MODE="true"; shift ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "${PRODUCT_ROOT}" ]]; then
  echo "Usage: install_symlinks.sh --product-root DIR [--harness-rel 90_common/devenv-ai-harness] [--remove]" >&2
  exit 2
fi

PROD_ABS="$(cd "${PRODUCT_ROOT}" && pwd)"
HARNESS_ABS="${PROD_ABS}/${HARNESS_REL}"
if [[ ! -d "${HARNESS_ABS}" ]]; then
  echo "Harness directory not found: ${HARNESS_ABS}" >&2
  exit 1
fi

LINK_TARGETS=(
  ".github/agents:agents"
  ".github/hooks:hooks"
  ".github/skills:skills"
)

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
    continue
  fi

  mkdir -p "$(dirname "${LINK_ABS}")"
  if [[ -L "${LINK_ABS}" ]]; then
    ln -sfn "${TARGET_REL}" "${LINK_ABS}"
  elif [[ -e "${LINK_ABS}" ]]; then
    echo "Refusing to overwrite non-symlink existing path: ${LINK_ABS}" >&2
    exit 3
  else
    ln -s "${TARGET_REL}" "${LINK_ABS}"
  fi
  echo "Installed symlink: ${LINK_REL} -> ${TARGET_REL}"
done

# .agents/{hooks.json, rules} non-destructive symlinks (do not clobber existing .agents/.tasks)
if [[ "${REMOVE_MODE}" == "true" ]]; then
  for sub in "hooks.json" "rules"; do
    [[ -L "${PROD_ABS}/.agents/${sub}" ]] && rm "${PROD_ABS}/.agents/${sub}" && echo "Removed symlink: .agents/${sub}"
  done
else
  mkdir -p "${PROD_ABS}/.agents"
  for sub in "hooks.json" "rules"; do
    LA="${PROD_ABS}/.agents/${sub}"
    TR="../${HARNESS_REL}/.agents/${sub}"
    if [[ -L "${LA}" ]]; then
      ln -sfn "${TR}" "${LA}"
    elif [[ -e "${LA}" ]]; then
      echo "Refusing to overwrite non-symlink existing path: ${LA}" >&2
      exit 3
    else
      ln -s "${TR}" "${LA}"
    fi
    echo "Installed symlink: .agents/${sub} -> ${TR}"
  done
fi
