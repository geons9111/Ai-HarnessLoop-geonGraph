---
name: direction-check
version: "1.0.0"
requires_tools:
  - tool_id: direction_facts
    version_pin: "1.0.0"
  - tool_id: contract_validator
    version_pin: "1.0.0"
---

# Skill: `direction-check`（7.3 目的・境界監視）

## 目的
実行結果および変更ファイル一覧を `direction_facts` で検査し、製品ディレクトリ（`00_input/`〜`80_*`）や要求外の親リポジトリ変更へのドリフトを機械的に検出・阻止する。

## Leader 共通責務（7.7）
- `task-request.yml` の割当範囲内で専門 `task-plan.yml` を作成し、Member・登録済み Tool・Model・検証方法を決定する。
- `board.yml` の申告部・課題区画を更新する（`observed_actuals` 書込み禁止）。
- L1 ループ（初回1回＋再試行最大3回）内で計画調整・再検証・PM エスカレーションを管理する。
