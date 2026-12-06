# 8.2 PM 運用ルール（`.agents/rules/harness-pm.md`）

1. チャット記憶を正本とせず、必ず VM 上の `.agents/.tasks/<task_id>/`（`status.yml`, `events.jsonl`, `board.yml`, `result.yml`, `evidence/`）を確認する。
2. `pmo.sh wait` により切断中に発生した未確認イベントをすべて取り込んでから次判断を下す。
3. 再実行を承認（`approve_rerun`）した時点で旧 `result_set_hash` および旧関門3 PASS は無効化される。新 `run_id` での再実行・再審査なしに完了（`completed`）を要求しない。
4. ツール新規取得・L3 Harness 改善時は「隔離試験実行承認」と「PM 運用登録承認」を厳密に分離し、回帰試験 PASS 前は既存作業への適用を行わない。
5. 選択中のプロジェクトアダプタ（例：`adapters/gcu3/adapter.yml` の禁止ディレクトリや Doxygen ポータル）に定義された保護対象へのハーネス文書・ID（`HRN-REQ-nnn`）混入を禁止する（C10）。
