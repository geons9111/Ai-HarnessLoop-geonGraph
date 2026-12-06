---
name: status-report
version: "1.0.0"
requires_tools:
  - tool_id: status_report
    version_pin: "1.0.0"
  - tool_id: check_team_harness
    version_pin: "1.0.0"
---

# Skill: `status-report`（7.5 状況集約確認）

## 目的
PMO 管理下の `status.yml`・`events.jsonl`・`board.yml` 間の不整合を `status_report` で確認し、PM 交代・再接続後の正確な現状報告を支援する。

## Leader 共通責務（7.7）
- `task-request.yml` の割当範囲内で専門 `task-plan.yml` を作成し、Member・登録済み Tool・Model・検証方法を決定する。
- `board.yml` の申告部・課題区画を更新する（`observed_actuals` 書込み禁止）。
- L1 ループ（初回1回＋再試行最大3回）内で計画調整・再検証・PM エスカレーションを管理する。
