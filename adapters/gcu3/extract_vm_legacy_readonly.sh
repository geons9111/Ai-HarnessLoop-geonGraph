#!/usr/bin/env bash
# GCU3 Adapter: Parallel VM Extraction Helper (read-only) — extracts function & capability inventory
# from legacy harness scripts on the Azure VM for reconciliation with 00_作成目録 §10.
set -euo pipefail

PRODUCT_ROOT="${1:-$(pwd)}"
OUT_FILE="${2:-vm_legacy_inventory.md}"

cat > "${OUT_FILE}" <<EOF
# VM Legacy Harness Read-Only Feature Extraction
- Target Product Root: ${PRODUCT_ROOT}
- Extracted At (UTC): $(date -u +%Y-%m-%dT%H:%M:%SZ)
EOF

TARGETS=(
  ".github/hooks/pre_tool_use.py"
  "90_common/README.md"
  "AGENTS.md"
)

for rel in "${TARGETS[@]}"; do
  P="${PRODUCT_ROOT}/${rel}"
  {
    echo ""
    echo "## File: \`${rel}\`"
    if [[ -f "${P}" ]]; then
      echo "- Status: PRESENT ($(wc -l < "${P}") lines)"
      grep -nE '^(def |function |#|\s*-\s|`)' "${P}" | head -n 40 || true
    else
      echo "- Status: MISSING"
    fi
  } >> "${OUT_FILE}"
done

# Locate legacy scripts matching known entrypoints without modifying anything
{
  echo ""
  echo "## Located Legacy Entrypoints"
  find "${PRODUCT_ROOT}" -maxdepth 4 \( -name 'delegate-copilot.sh' -o -name 'stop_gate.py' -o -name 'check_team_harness.py' -o -path '*jev-typed-judgment*' \) 2>/dev/null || true
} >> "${OUT_FILE}"

echo "Wrote read-only legacy inventory to ${OUT_FILE}"
