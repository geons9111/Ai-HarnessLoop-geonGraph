---
name: jev-typed-judgment
version: "1.0.0"
requires_tools:
  - tool_id: contract_validator
    version_pin: "1.0.0"
  - tool_id: trace_check
    version_pin: "1.0.0"
---

# Skill: `jev-typed-judgment`（6.1 / C8 判定系列）

## 判定系列（固定順序）
| 順 | `method` | モデル | 基準充足条件 | `calibrated` |
|---:|---|---|---|---|
| 1 | `jev` | Jev（TypeSafe AI 公式 endpoint） | 確信度 `>= 0.70` かつ上位2候補差 `>= 0.15` | `true`（根拠確認済み版のみ。未確認時 `"unverified"`） |
| 2 | `decision` | Microsoft-Decision-1.1（Foundry） | 同上 | `true`（同上） |
| 3 | `ensemble` | MAI Code 2（VM GitHub Copilot CLI、同一入力3回） | `3/3` 一致（`vote_agreement` 記録、確率と分離） | `false` |

## 規則
- 外部送信前に必ず `scripts/egress_guard.py` を通し、失敗時は即 `route_status: blocked_egress`・`selected_value: null`・`model_judgment_held: true`（外部呼出し 0 回・fail-closed）。
- `below_threshold` 時は `selected_value: null` 固定とし、他経路への無断切替を禁止する（代替検討最大 3 案は `judgment.yml` に記録）。
- 上記 3 モデルは判定専用とし、通常実装タスク（`task-plan.yml: steps[].model`）への流用を禁止する。
- 全系列利用不能時は `all_unavailable` / `model_judgment_held: true` として証跡記録し、作業全体を自動停止せず PM へエスカレーションする。

## Leader 共通責務（7.7）
- `task-request.yml` の割当範囲内で専門 `task-plan.yml` を作成し、Member・登録済み Tool・Model・検証方法を決定する。
- `board.yml` の申告部（`declared_plan`）・課題区画（`issues`）のみを更新し、実測部（`observed_actuals`）は PMO に委ねる。
- L1 Skill 内部ループ（初回1回＋改善再試行最大3回＝計4 `run_id`）を管理し、上限・予算・権限超過は PM へエスカレーションする。
