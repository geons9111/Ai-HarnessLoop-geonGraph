---
name: contract-check
version: "1.0.0"
requires_tools:
  - tool_id: check_team_harness
    version_pin: "1.0.0"
  - tool_id: contract_validator
    version_pin: "1.0.0"
---

# Skill: `contract-check`（契約・ツール台帳整合確認）

## 目的
ハーネスのデータ契約正本（`README.md` v4.1）、共通テンプレート、ツール登録台帳、および作業状況板の整合性を、登録済みローカルツール経由で決定的に検証する。

## Leader 共通責務（7.7）
- `task-request.yml` の割当範囲内で専門 `task-plan.yml` を作成し、Member・登録済み Tool・Model・検証方法を決定する（判定専用モデルの流用禁止）。
- `board.yml` の申告部・課題区画を更新する（絶対規則参照および PMO 管理の実測部には直接書込みしない）。
- 割当単位で初回1回＋改善再試行最大3回（計最大4 `run_id`）の L1 Skill 内部ループを管理し、上限超過・範囲拡大・他 Skill 影響・権限外操作は PM へエスカレーションする。

## 実行手順（MCP なしローカルツール呼出し）
1. `harness tool list` で登録済みツールを確認する。
2. `harness tool describe check_team_harness` および `harness tool describe contract_validator` で入出力スキーマ・権限・版を確認する。
3. 以下の順序でツールを実行し、`templates/check.schema.json` に合格する `check.json` 出力を取得する：
   - `python scripts/harness.py tool run check_team_harness --role skill_leader --version-pin 1.0.0 --input-json '{"selftest": true}'`
   - `python scripts/harness.py tool run contract_validator --role skill_leader --version-pin 1.0.0 --input-json '{"selftest": true}'`
4. 未登録ツールの事実推測・必須検査省略は禁止。失敗時は `failure_classification` を記録して L1 計画調整または PM エスカレーションを行う。
