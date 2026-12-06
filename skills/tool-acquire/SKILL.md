---
name: tool-acquire
version: "1.0.0"
requires_tools:
  - tool_id: check_team_harness
    version_pin: "1.0.0"
  - tool_id: contract_validator
    version_pin: "1.0.0"
---

# Skill: `tool-acquire`（7.8 / 第11章 Web ツール獲得・L3 改善連携）

## 2段階承認フロー（`HRN-REQ-035`）
1. **候補記録**：`source.origin_kind: web_acquired`, `url`, `license`, `version`, 期待 `sha256` を記録（`approval.status: discovered`）。
2. **第1段階承認（隔離試験実行承認）**：利用者の承認取得後、製品コード・資格情報非提供、NW・書込み制限下で `scripts/tool_acquire.py` 隔離検証を実行しハッシュ一致を確認（`sandbox_approved` / 不一致・不許可時は `sandbox_failed` 拒否）。
3. **第2段階承認（PM 運用登録承認）**：アダプタ・回帰試験結果をもとに `approval.status: registered`・`vendor/` 固定・`tools/manifests/` 登録を確定し、元作業で新しい `run_id` を発行して既存受入条件を再通過する。

## Leader 共通責務（7.7）
- `task-request.yml` 範囲内で専門 `task-plan.yml`・`board.yml` 申告部を管理し、2段階承認・L3 採否判断は必ず PM へエスカレーションする。
