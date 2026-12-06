# AI Harness Loop スキル・ツール登録台帳（索引正本、5.1）

本書はハーネス配下の全登録ローカルツールおよび Skill の用途・入口を管理する正本索引である。各ツールの機械可読仕様は `tools/manifests/<tool_id>.manifest.yml` に配置し、`harness tool list / describe / run`（互換別名：`gcu3`）を共通入口とする。

## 登録ツール一覧

| `tool_id` | 版 | 用途 | 入口（manifest） | 承認状態 | 出力スキーマ |
|---|---|---|---|---|---|
| `check_team_harness` | `1.0.0` | ハーネス文書・ツール台帳・manifest ハッシュ・Skill `requires_tools` の整合診断（5.2） | [check_team_harness.manifest.yml](../tools/manifests/check_team_harness.manifest.yml) | `registered` | `templates/check.schema.json` |
| `contract_validator` | `1.0.0` | 1.0 契約正本（v4.1）の単体検査・ファイル間完了/lease/起動条件検証（順序3） | [contract_validator.manifest.yml](../tools/manifests/contract_validator.manifest.yml) | `registered` | `templates/check.schema.json` |
| `plan_check` | `1.0.0` | 専門 `task-plan.yml` の範囲・DAG・ツール版・モデル流用検査（5.3） | [plan_check.manifest.yml](../tools/manifests/plan_check.manifest.yml) | `registered` | `templates/check.schema.json` |
| `result_facts` | `1.0.0` | 実行単位 `result.yml` の事実・Hook非依存境界・必須検査整合検査（5.4） | [result_facts.manifest.yml](../tools/manifests/result_facts.manifest.yml) | `registered` | `templates/check.schema.json` |
| `direction_facts` | `1.0.0` | 要求方針・禁止境界・製品ディレクトリ非越境の整合検査（5.5） | [direction_facts.manifest.yml](../tools/manifests/direction_facts.manifest.yml) | `registered` | `templates/check.schema.json` |
| `trace_check` | `1.0.0` | 要求・計画・実行・検査・JEV・最終報告のトレーサビリティ検査（5.5） | [trace_check.manifest.yml](../tools/manifests/trace_check.manifest.yml) | `registered` | `templates/check.schema.json` |
| `status_report` | `1.0.0` | `status.yml`・`board.yml`・`events.jsonl` の集約状態整合検査（5.5） | [status_report.manifest.yml](../tools/manifests/status_report.manifest.yml) | `registered` | `templates/check.schema.json` |

## 登録 Skill 一覧

| `skill_name` | 役割 | `requires_tools` | 定義ファイル |
|---|---|---|---|
| `contract-check` | 契約・ツール台帳の整合確認（順序3 最初の検証 Skill） | `check_team_harness`, `contract_validator` | [skills/contract-check/SKILL.md](../skills/contract-check/SKILL.md) |
| `jev-typed-judgment` | 判定系列（Jev → Decision → MAI Code 2）の型付き判定実行・記録（6.1） | `contract_validator`, `trace_check` | [skills/jev-typed-judgment/SKILL.md](../skills/jev-typed-judgment/SKILL.md) |
| `result-judge` | 実行結果の事実検証と継続/再試行/エスカレーション判定（7.1） | `result_facts`, `contract_validator` | [skills/result-judge/SKILL.md](../skills/result-judge/SKILL.md) |
| `plan-review` | 専門 `task-plan.yml` の網羅・ツール固定・境界検証（7.2） | `plan_check`, `contract_validator` | [skills/plan-review/SKILL.md](../skills/plan-review/SKILL.md) |
| `direction-check` | 目的・制約・製品非変更境界からの逸脱監視（7.3） | `direction_facts`, `contract_validator` | [skills/direction-check/SKILL.md](../skills/direction-check/SKILL.md) |
| `trace-check` | 要求〜JEV〜関門3〜最終報告の追跡検証（7.4） | `trace_check`, `contract_validator` | [skills/trace-check/SKILL.md](../skills/trace-check/SKILL.md) |
| `status-report` | PMO 状態・状況板・イベントに基づく定常報告集約（7.5） | `status_report`, `check_team_harness` | [skills/status-report/SKILL.md](../skills/status-report/SKILL.md) |
| `tool-acquire` | Web ツール候補探索・隔離検証・2段階承認登録・L3 適用（7.8） | `check_team_harness`, `contract_validator` | [skills/tool-acquire/SKILL.md](../skills/tool-acquire/SKILL.md) |
