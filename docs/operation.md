# 10.2 AI Harness Loop 運用手順書（`operation.md`）

## 1. 日常フロー（3層 Loop）
1. **PM（L2）**：`task-request.yml`（目的・受入条件・割当・依存・予算）を提出し、`pmo.sh submit` で開始する（専門 `task-plan.yml` は作成しない）。
2. **Skill Leader（L1）**：`plan_template.py` で骨格を作成し、Step・Member・固定版 Tool（`harness tool list/describe`）・Model・検証方法を記入して `submit_plan` / `run_step` を送る。`board.yml` 申告部のみを更新する。
3. **PMO・実行器**：`.pmo.lock` 単一原子コミットで状態遷移し、`delegate-copilot.sh`（関門1・2：`bwrap` 隔離 + `run-context.json` + `scope_and_lint` + `result.yml`）を実行する。
4. **監視と報告回復**：`board_watch.py`（5分類：`plan_delayed`, `report_missing`, `process_exited`, `no_progress`, `unobservable`）が `events.jsonl` へ追記。PM 再接続時は `scripts/pmo.sh wait --task-id <id> --session-id <sid>` で未確認イベントを全件取得する。
5. **関門3（`stop_gate.py`）と完了遷移**：PMO が `execute_gate3` で `evidence/gate3-<id>.json` を確定し、有効 lease PM が `judgment.yml`（`decision: complete`）と `task-report.yml` を揃えた上で `request_complete` を送る。`approve_rerun` 発生時は即座に `pending_rerun` / `result_set_hash: null` となるため、新 `run_id` と再関門3 PASS を再取得する。

## 2. PM セッション交代（`handover`）
```bash
bash scripts/pmo.sh handover --task-id HRN-YYYYMMDD-NNN --client github_copilot --session-id copilot-02
```
旧 PM lease（`lease_epoch - 1`）と未起動の旧 PM 予約（`state: reserved`）は即座に無効化され、`events.jsonl` に拒否・交代記録が残る。

## 3. JEV 型付き判定・外部送信保護
- 判定実行前に `scripts/egress_guard.py` が走り、秘密情報・製品ソース・PM 自然文を検出した場合は `route_status: blocked_egress`（外部呼出し 0 回）で保留する。
- `below_threshold` 時は `selected_value: null` とし、PM が代替検討（最大3案）を行う。

## 4. Web ツール獲得・L3 改善ループ
- 新規ツール導入は必ず **第1段階（隔離試験実行承認 + 信頼された隔離実行器による構造化証跡：`isolation_driver` が `bwrap`/`container`/`vm`、候補ファイル SHA-256 一致、`network_isolated: true`、`product_code_provided: false`、`credentials_provided: false`。`ast.parse` 構文検証のみや真偽値返却は不可）→ 第2段階（PM 運用登録承認）** の2段階で行う。
- 反復失敗からの L3 改善（`scripts/l3_improve.py`）は、明示的な適用・新しい `run_id` での再検証成功時のみ `adopted_verified` とし、失敗時は直前検証版へ自動ロールバックする。
- **`rollback_failed` 時の手動復旧手順**: `lessons.yml` の `status: rollback_failed`（`rollback_error` 記録）を検出した場合、失敗したロールバック後の `applied_version` 欄は実ファイル状態を保証しないため信頼してはならない。運用者は①配備先の実ファイルの版数・SHA-256 ハッシュを直接確認して `previous_verified_version` へ手動復元し、②`scripts/check_team_harness.py --selftest` で整合を確認した上で、③**元の受入基準（acceptance criteria）に基づく再検証を実行・記録してから**作業を再開する。

## 5. 異常終了後の `.pmo.lock` 復旧手順
- `.agents/.tasks/<task_id>/.pmo.lock` には保持プロセスの `pid=<pid> token=<uuid> ts=<UTC>` が記録され、解放時は自身の `token` 一致を確認した上でのみ削除する。
- `pmo.py` の `pmo_lock` はロック取得競合時、`.pmo.reclaim.lock` で回収処理を直列化した上で保持 PID の生存を確認する（Windows `OpenProcess` は `ERROR_ACCESS_DENIED` を生存、`ERROR_INVALID_PARAMETER` を終了済み、その他は判定不能として分離し、判定不能は終了扱いしない）。**PID 終了済み（または判定不能・未記載かつ `stale_after_sec` 超過）かつオブジェクト・内容同一性を再確認した場合のみ**古いロックを回収する。
- 強制終了後にロック停滞が疑われる場合は、記録 PID が停止していることを `ps -p <pid>`（Windows はタスク/プロセス一覧）で確認した上で `scripts/pmo.py recover --task-root <dir> --task-id <id>` を実行する。
