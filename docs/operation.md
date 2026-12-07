# 10.2 AI Harness Loop 運用手順書（`operation.md`）

## 1. 日常フロー（3層 Loop）

1. **PM（L2）**：`task-request.yml`（目的・受入条件・割当・依存・予算）を提出し、`python3 scripts/pmo.py submit`（または互換ラッパー `scripts/pmo.sh submit` / `adapters/windows/pmo.ps1 submit`）で開始する（専門 `task-plan.yml` は作成しない）。
2. **Skill Leader（L1）**：`plan_template.py` で骨格を作成し、Step・Member・固定版 Tool（`harness tool list/describe`）・Model・検証方法を記入して `submit_plan` / `run_step` を送る。`board.yml` 申告部のみを更新する。
3. **PMO・実行器**：`.pmo.lock` 単一原子コミットで状態遷移し、`delegate-copilot.sh`（関門1・2：`bwrap` 隔離 + `run-context.json` + `scope_and_lint` + `result.yml`）を実行する。
4. **監視と報告回復**：`board_watch.py`（5分類：`plan_delayed`, `report_missing`, `process_exited`, `no_progress`, `unobservable`）が `events.jsonl` へ追記。PM 再接続時は `python3 scripts/pmo.py wait --task-root <dir> --task-id <id> --session-id <sid>`（または `scripts/pmo.sh wait`）で未確認イベントを全件取得する。
5. **関門3（`stop_gate.py`）と完了遷移**：PMO が `execute_gate3` で `evidence/gate3-<id>.json` を確定し、有効 lease PM が `judgment.yml`（`decision: complete`）と `task-report.yml` を揃えた上で `request_complete` を送る。`approve_rerun` 発生時は即座に `pending_rerun` / `result_set_hash: null` となるため、新 `run_id` と再関門3 PASS を再取得する。

### 1.1 命令投入の単一入口（`python3 scripts/pmo.py submit`）

`scripts/pmo.sh` および `adapters/windows/pmo.ps1` は薄い互換ラッパーとして `python3 scripts/pmo.py` に転送する。標準入口は次のコマンドとする。

```bash
python3 scripts/pmo.py submit --task-root <dir> --task-id HRN-YYYYMMDD-NNN --command-file <cmd.yml>
```

- 掲示のみを行い消費・起動を行わない場合は `--no-tick` を付与する。
- ディスクを変更せずに事前検証プレビューのみを行う場合は `--dry-run` を付与する。
- ディスパッチが必要な命令を同期投入する場合は `--worker-cmd`（または環境変数 `HARNESS_WORKER_CMD`）を指定する。

## 2. PM セッション交代（`handover`）

```bash
python3 scripts/pmo.py handover --task-root <dir> --task-id HRN-YYYYMMDD-NNN --client github_copilot --session-id copilot-02
```

互換ラッパーからも同じ処理を実行できる。

```bash
bash scripts/pmo.sh handover --task-id HRN-YYYYMMDD-NNN --client github_copilot --session-id copilot-02
```

旧 PM lease（`lease_epoch - 1`）と未起動の旧 PM 予約（`state: reserved`）は即座に無効化され、`events.jsonl` に拒否・交代記録が残る。`handover` は Worker 起動を伴わないため `--worker-cmd` を必要としない。

## 3. JEV 型付き判定・外部送信保護

- 判定実行前に `scripts/egress_guard.py` が走り、秘密情報・製品ソース・PM 自然文を検出した場合は `route_status: blocked_egress`（外部呼出し 0 回）で保留する。
- `below_threshold` 時は `selected_value: null` とし、PM が代替検討（最大3案）を行う。

## 4. Web ツール獲得・L3 改善ループ

- 新規ツール導入は必ず **第1段階（隔離試験実行承認 + 信頼された隔離実行器がサンドボックス内へ永続化した証跡ファイル `evidence_path` とその `evidence_sha256`、`isolation_driver` ∈ `{bwrap, container, vm}`、候補 SHA-256 一致、`network_isolated: true`、`product_code_provided: false`、`credentials_provided: false`、`runner_id` / `executed_at` 記録。Stage 2 登録時にも同ファイルの SHA-256・内容をディスク上で再検証）→ 第2段階（PM 運用登録承認）** の2段階で行う。
- 反復失敗からの L3 改善（`scripts/l3_improve.py`）は、明示的な適用・新しい `run_id` での再検証成功時のみ `adopted_verified` とし、失敗時は直前検証版へ自動ロールバックする。
- **`rollback_failed` 時の手動復旧手順**: `lessons.yml` の `status: rollback_failed`（`rollback_error` 記録）を検出した場合、失敗したロールバック後の `applied_version` 欄は実ファイル状態を保証しないため信頼してはならない。運用者は①配備先の実ファイルの版数・SHA-256 ハッシュを直接確認して `previous_verified_version` へ手動復元し、②`scripts/check_team_harness.py --selftest` で整合を確認した上で、③**元の受入基準（acceptance criteria）に基づく再検証を実行・記録してから**作業を再開する。

## 5. 異常終了後の `.pmo.lock` 復旧手順

- `.agents/.tasks/<task_id>/.pmo.lock` の単一 writer 排他は、同一永続ファイル（unlink しない単一 inode）に対する **OS カーネル排他ロック（POSIX `fcntl.flock` / Windows `msvcrt.locking`）＋プロセス内スレッド mutex** で保証する（ファイル内 `L pid=<pid> ts=<UTC>` は観測用記録であり、所有者判定をファイル名・PID 文字列に依存しない）。
- 保持プロセスが異常終了（`SIGKILL` 含む）した場合は、OS カーネルが即座にファイルロックを自動解放するため、残留ロックファイルがあっても次工程は安全にロックを再取得できる。
- 強制終了後にタスク状態停滞（`dispatched` 残留など）が疑われる場合は、`status.yml` の状態を確認した上で `scripts/pmo.py recover --task-root <dir> --task-id <id>` を実行する。

## 6. PMO デーモンハートビート

- `python3 scripts/pmo.py daemon` は、`--heartbeat-dir` または環境変数 `HARNESS_CONFIG_DIR`（未指定の常駐時は `~/.config/ai-harness`）に `pmo.pid` と `pmo-heartbeat.json` を原子的に出力する。
- `SIGTERM` / `SIGINT` で正常停止時に `state: "stopped"` を記録して自 PID の `pmo.pid` を削除する。スキーマ・4状態判定の詳細は [`board-integration-design.md`](board-integration-design.md) を参照する。
