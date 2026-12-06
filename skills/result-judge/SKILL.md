---
name: result-judge
version: "1.0.0"
requires_tools:
  - tool_id: result_facts
    version_pin: "1.0.0"
  - tool_id: contract_validator
    version_pin: "1.0.0"
---

# Skill: `result-judge`（7.1 実行結果評価・割当内判断）

## 目的
実行単位の `result.yml` および必須検査 `*.check.json` を `result_facts` で機械検証した上で、`leader-judgment.yml`（`accept_assignment | retry_plan | escalate_to_pm`）を決定する。`handoff.yml` の主観申告のみでの合格認定は禁止。

## Leader 共通責務（7.7）
- `task-request.yml` の割当範囲内で専門 `task-plan.yml` を作成し、Member・登録済み Tool・Model・検証方法を決定する。
- `board.yml` の申告部・課題区画を更新する（`observed_actuals` 書込み禁止）。
- L1 ループ（初回1回＋再試行最大3回）内で計画調整・再検証・PM エスカレーションを管理する。
