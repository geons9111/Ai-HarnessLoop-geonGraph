#!/usr/bin/env bash
# 7.6 install_symlinks.sh — Non-destructive installation of product-repo symlink entrypoints to harness submodule.
# Respects C10: product repo hosts symlinks only; real files live inside the harness repository.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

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
