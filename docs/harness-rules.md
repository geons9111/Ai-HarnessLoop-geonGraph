# 8.3 AI Harness Loop 規則文書（製品 AGENTS.md からの参照先・第5節 A 案移管済み）

本書はハーネス本体内の汎用規則正本であり、プロジェクト固有の配置・保護規約は `adapters/<project>/adapter.yml`（例：`adapters/gcu3/adapter.yml`）で定義する。製品側 `AGENTS.md` は本書への最小参照のみを保持する（C10）。

## 第5節「判断」改訂（A 案・旧 00_作成目録 §6 より移管完了）

| 条件 | 実施事項 |
|---|---|
| 選択を伴う判断 | 複数案は `jev-typed-judgment`（`jev_eval.py`）で確率（MAI 時は投票一致率）付き判定を取得し、質問・選択肢・結果・記録パスを `jev_records` に記録する |
| 最終判断者 | 有効 lease を保持する PM。JEV 結果は判断材料であり関門 FAIL・未承認・実行結果を代替しない |
| 基準未達（`top1 < 0.70` または `margin < 0.15`） | 依頼者の選択を待たず異なる方法を検討し最大 3 案試行可能。1 案以上の結果に基づき PM が判断する |
| 人への判断要求 | 必要時は試行前後を問わず判断要求（選択肢・推奨・試行記録付き）を出し、回答を `task-request.yml: answers` に記録する |
| 報告・復旧 | PMO が `events.jsonl` へ自動記録し、`pmo.sh wait` が切断中の未確認イベントを含めチャットへ表示する |
| 障害（全経路不可） | ツール不備（`all_unavailable` / `blocked_egress`）として記録し作業全体を自動停止せず PM が保留または別案判断を行う |

## 作業記録・関門3 実行主体（C5）
- **記録場所**：`.agents/.tasks/<task_id>/`
- **関門3（`stop_gate.py`）**：実行および `evidence/gate3-<evidence_id>.json` 保存は **PMO** が機械的に実行し、最終完了判断（`judgment.yml`）は **PM** が行う（旧「PL が手動実行」を改訂）。

## 製品 `AGENTS.md` 用最小参照スニペット（C10 設置点のみ）
```markdown
## AI Harness 規則参照（詳細正本は submodule 内）
- 本リポジトリの AI Harness（作業記録 `.agents/.tasks/`、4関門、JEV 判定系列、PM/Leader/PMO 役割分離）の正本規則は `90_common/devenv-ai-harness/docs/harness-rules.md` および `90_common/devenv-ai-harness/README.md` に従う。製品コードおよび製品 ID 体系（SYS/SWE/SUP）とは分離する。
```
