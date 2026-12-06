---
name: plan-review
version: "1.0.0"
requires_tools:
  - tool_id: plan_check
    version_pin: "1.0.0"
  - tool_id: contract_validator
    version_pin: "1.0.0"
---

# Skill: `plan-review`（7.2 専門計画検査）

## 目的
`plan_template.py` 骨格から作成された専門 `task-plan.yml` を `plan_check` で検査し、`write_scope` 逸脱・`requires_tools[].version_pin` 不整合・Step DAG 循環・判定専用モデル流用を事前遮断する。

## Leader 共通責務（7.7）
- `task-request.yml` の割当範囲内で専門 `task-plan.yml` を作成し、Member・登録済み Tool・Model・検証方法を決定する。
- `board.yml` の申告部・課題区画を更新する（`observed_actuals` 書込み禁止）。
- L1 ループ（初回1回＋再試行最大3回）内で計画調整・再検証・PM エスカレーションを管理する。
