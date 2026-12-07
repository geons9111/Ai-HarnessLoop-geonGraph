# 8.1 PM プロトコル（`pm-protocol.md` — 汎用コア）

## 1. PM の責任と単一有効 lease（`HRN-REQ-021`, `022`）

- PM（Antigravity または GitHub Copilot）は **L2 PM ループ**の責任者であり、`task-request.yml`（目的・受入条件・Skill 割当・依存・予算）・`judgment.yml`・`task-report.yml` の単一 writer とする。
- **専門 `task-plan.yml` は作成しない**（Skill Leader 専権・C11）。
- 有効な `pm_lease`（`status.yml: pm_lease`）を保持する単一 PM セッションのみが要求改訂・完了判断・再実行承認・再開命令を発行できる。セッション交代時は必ず `python3 scripts/pmo.py handover`（または互換ラッパー `scripts/pmo.sh handover` / `adapters/windows/pmo.ps1 handover`）を実行し、`lease_epoch + 1` を確定させて旧セッションを即時無効化する。

## 2. PMO 連携・関門3分離・完了遷移（C5）

- 定常監視・状態遷移・関門3（`stop_gate.py`）実行・証跡保存は VM 常駐 PMO（`scripts/pmo.py`）が行う。PM が直接 `status.yml` を編集してはならない。
- `execute_gate3` は関門3 PASS 証跡（`gate3_latest`）を確定するだけであり、`completed` への遷移には `request_complete` コマンドおよび全6条件（`README.md` §6.2）の PMO ロック内検証を必須とする。

### 2.1 PM 命令投入経路と終了コード契約

PM からの命令投入は `python3 scripts/pmo.py submit`（セッション交代は `python3 scripts/pmo.py handover`）を単一入口とし、`scripts/pmo.sh` および `adapters/windows/pmo.ps1` は同入口への薄い転送ラッパーとして使用する。`submit` / `handover` は標準出力に8キー（`ok`, `command_outcome`, `command_id`, `published_path`, `reason`, `warnings`, `lease_epoch`, `dispatched`）の JSON を返し、終了コードは次を契約とする。

| 終了コード | `command_outcome` | 意味 |
| --- | --- | --- |
| `0` | `"accepted"` / `"published_only"` / `"dry_run_ok"` | 同期消費で受理完了、`--no-tick` で掲示完了、または `--dry-run` でディスク無変更の事前検証通過 |
| `1` | `"rejected"` / `"duplicate_ignored"` / `"runtime_error"` | 受付・消費時の拒否、処理済み重複無視、または実行時エラー |
| `2` | `"validation_error"` | 引数・静的契約違反、タスク未初期化、不正アダプタ設定、またはディスパッチ必須時の Worker 欠落 |
| `3` | `"conflict_refused"` | 生産者側の同名ファイルまたは同一 `command_id` 重複による拒否 |

## 3. 判断規則（第5節 A 案移管、8.3 と連携）

- 選択肢を伴う判断は `jev-typed-judgment` 経由で確率（または MAI `vote_agreement`）付き証跡を得て、`judgment.yml` / `task-report.yml: jev_records` に記録する。
- 基準未達（`below_threshold`：確信度 `< 0.70` または上位2候補差 `< 0.15`）時は、依頼者の選択を待たず最大 3 案の代替試行を検討でき、1 案以上の結果から PM が最終判断できる。
- 人間への確認が必要な場合は報告ではなく判断要求を出し、回答を `task-request.yml: answers` へ記録する。
