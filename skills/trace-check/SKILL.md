---
name: trace-check
version: "1.0.0"
requires_tools:
  - tool_id: trace_check
    version_pin: "1.0.0"
  - tool_id: contract_validator
    version_pin: "1.0.0"
---

# Skill: `trace-check`（7.4 トレーサビリティ確認）

## 目的
`task-request.yml` → `task-plan.yml` → `result.yml` → `*.check.json` → `*.jev.yml` → `task-report.yml` の追跡リンク整合を `trace_check` で検証する（C9・C10 準拠、製品 A-SPICE 体系非混入）。

## Leader 共通責務（7.7）
- `task-request.yml` の割当範囲内で専門 `task-plan.yml` を作成し、Member・登録済み Tool・Model・検証方法を決定する。
- `board.yml` の申告部・課題区画を更新する（`observed_actuals` 書込み禁止）。
- L1 ループ（初回1回＋再試行最大3回）内で計画調整・再検証・PM エスカレーションを管理する。
