# AI Harness Loop（汎用コア ＋ プロジェクトアダプタ構成）契約・ID 正本 README

> **geonGraph**: AI Harness Loop for evidence-based delegation and handover. Task dependencies use a DAG; LangGraph is not required.

| 項目 | 内容 |
|---|---|
| 状態 | 完了（DR PASS・v4.1 + 汎用コア／アダプタ分離完了） |
| 位置付け | **ハーネスの ID・契約キー・型・状態値・書込み主体・完了遷移条件の正本（C4・C7・C10）** |
| 構成 | 汎用ハーネスコア（`scripts/harness.py`, `adapters/default/adapter.yml`）とプロジェクトアダプタ（`adapters/<project>/adapter.yml`。GCU3 向け配置例：`devenv-yoctoproject-platform` 配下 `90_common/devenv-ai-harness/` ＋ `adapters/gcu3/`） |
| 上位設計 | `architecture.md`、`docs/harness-requirements.md`（v3.1） |
| 適用境界 | 各プロジェクトの保護対象（例：GCU3 アダプタでは製品 A-SPICE ID 体系・追跡表・`00_`〜`80_`・Doxygen ポータル）への混入を禁止する（`adapters/<id>/adapter.yml` で定義） |

> **C4 変更順序規則**：すべての契約スキーマ・検査スクリプト・テンプレートの変更は、必ず本書（`README.md`）と `templates/` の共通テンプレート・スキーマを先に更新してから実装へ反映する。AI 別様式の新設は禁止し、全 AI（Antigravity / GitHub Copilot / VM Copilot CLI）で単一様式を使用する。

---

## 1. 識別子・命名規則（ID 正本）

旧設計の略号（`SK-`, `H-`, `JX-`, `PC-`, `D-`, `G-`, `DX-`, `REQ-HARNESS-`, `MEM-`）は廃止する。

| 識別子 | 型・形式 | 説明・不変条件 |
|---|---|---|
| `HRN-REQ-nnn` | `string`: `^HRN-REQ-[0-9]{3}$` | ハーネス独自要求 ID（`docs/harness-requirements.md`） |
| `task_id` | `string`: `^HRN-[0-9]{8}-[0-9]{3}$` | 作業識別子（例：`HRN-20261206-001`） |
| `request_version` | `integer >= 1` | `task-request.yml` 改訂ごとに単調増加 |
| `assignment_id` | `string`: `^ASG-[0-9]{2}$` | `task-request.yml` 内の Skill 割当 ID（例：`ASG-01`） |
| `plan_version` | `integer >= 1` | 割当ごとの `task-plan.yml` 改訂ごとに単調増加 |
| `step_id` | `string`: `^STEP-[0-9]{2}$` | `task-plan.yml` 内の実行 Step ID（例：`STEP-01`） |
| `run_id` | `string`: `^RUN-[0-9]{3}$` | 実行試行 ID。再試行・再検証時は常に新規発行（再利用禁止） |
| `trial_id` | `string`: `^TRIAL-[0-9]{2}$` | 判定・代替試行 ID（例：`TRIAL-01`） |
| `lease_id` | `string`: `^LEASE-[0-9]{8}T[0-9]{6}Z-[a-z0-9]{4,}$` | 単一有効 PM セッション識別子 |
| `lease_epoch` | `integer >= 1` | `handover`（PM 交代）ごとに厳密単調増加（拒否イベントの失敗試行値は `attempted_lease_epoch` へ分離） |
| `command_id` | `string`: `^CMD-[0-9]{8}T[0-9]{6}Z-[a-z0-9-]+$` | `inbox/` に置く個別要求ファイル ID |
| `result_set_hash` | `string`: `^sha256:[0-9a-f]{64}$` または `null`（未確定時） | 現在の必須結果セットの正規化ハッシュ（§4） |

---

## 2. 作業記録・証跡ディレクトリ構成

すべての AI 作業記録は `.agents/.tasks/<task_id>/` 配下に統一配置する。

```text
.agents/.tasks/<task_id>/
  .pmo.lock                           # PMO 直列化ロック（handover / 状態遷移 / 起動予約 / 実起動を排他）
  task-request.yml                    # 1.1 PM の全体要求
  status.yml                          # 1.8 PMO の集約状態・有効 PM lease・現在必須結果セット・予約台帳（単一原子コミット）
  events.jsonl                        # 1.8 PMO の追記専用イベント正本
  judgment.yml                        # 1.6 PM の全体・完了判断
  task-report.yml                     # 1.4 作業全体の最終報告
  inbox/
    <command_id>.yml                  # 1.8 1ファイル1作成者（追記専用）の操作要求
  assignments/
    <assignment_id>/
      task-plan.yml                   # 1.2 Skill Leader の専門計画
      board.yml                       # 1.10 Skill Leader 単位の作業状況板
      leader-judgment.yml             # 1.6 Skill Leader の割当内判断
  runs/
    <run_id>/
      handoff.yml                     # 1.3 Member の作業申告
      result.yml                      # 1.4 実行単位の観測事実・検査参照（異常終了時も生成）
      checks/
        <check_name>.check.json       # 1.5 統一検査器出力（check.schema.json 準拠）
      jev/
        <trial_id>.jev.yml            # 1.7 JEV 判定記録実体
  evidence/
    gate3-<evidence_id>.json          # 関門3（stop_gate.py）審査証跡
```

---

## 3. 契約別 単一書込み主体（writer）・参照権限（reader）正本

すべての契約ファイルまたは分離区画は単一の writer を持ち、非許可主体による直接書込みを禁止する（`HRN-REQ-006`, `017`, `022`）。

| 契約・記録単位 | テンプレート／スキーマ | 単一書込み主体（writer） | 許可参照主体（reader） | 備考・生成元 |
|---|---|---|---|---|
| `task-request.yml` | `templates/task-request.yml` | PM（有効 lease 保持時のみ） | PMO、Leader、Member | 必須5キー維持＋新仕様キー |
| `task-plan.yml` | `templates/task-plan.yml` | 担当 Skill Leader | PMO、PM、担当 Member | `plan_template.py` は骨格のみ |
| `handoff.yml` | `templates/handoff.yml` | 担当 Member | PMO、Leader、PM | Member の申告のみ |
| `result.yml` | `templates/result.yml` | 信頼された実行器（`delegate-copilot.sh` 等） | Leader、PM、PMO | 異常終了・結果欠落時も失敗証跡を生成 |
| `*.check.json` | 例示：`templates/check.json`<br>スキーマ：`templates/check.schema.json` | 信頼された検査器 | Leader、PM、PMO | 実検証は必ず `check.schema.json` を使用 |
| `*.jev.yml` | `templates/jev.yml` | `jev_eval.py` | Leader、PM、PMO | 検査事実のみ入力（PM 自然文除外） |
| `leader-judgment.yml` | `templates/leader-judgment.yml` | 担当 Skill Leader | PMO、PM、担当 Leader | 割当内の継続・再試行・エスカレーション判断 |
| `judgment.yml` | `templates/judgment.yml` | PM（有効 lease 保持時のみ） | PMO、PM、Leader | 全体・完了・差戻し判断 |
| `board.yml`（申告部・課題区画） | `templates/board.yml` | 担当 Skill Leader | PM、PMO、担当 Leader | 絶対規則参照・実測部への書込み禁止 |
| `board.yml`（実測部区画） | `templates/board.yml` | **PMO のみ** | PM、PMO、担当 Leader | 実行器が生成した証跡から PMO が単一反映 |
| `inbox/<command_id>.yml` | `templates/inbox-command.yml` | 発信主体別（1ファイル1作成者・追記専用：有効 lease PM／担当 Leader／信頼実行器） | **PMO（単一消費主体）**、発信主体 | 既存ファイル上書き禁止。権限表は §5.2 |
| `status.yml` / `events.jsonl` / `evidence/` | `templates/status.yml`, `templates/events.jsonl.example`, `templates/gate3-evidence.json` | **PMO のみ** | PM、Leader（参照） | `status.yml` が `pm_lease`・結果セット・`gate3_latest`・予約台帳の正本 |
| `task-report.yml` | `templates/task-report.yml` | PM（有効 lease 保持時のみ） | 利用者、PMO | 個別 `result.yml` を置き換えない |
| Tool manifest | `templates/tool-manifest.yml`<br>入力スキーマ：`templates/tool-input.schema.json` | ツール登録管理（PM 運用登録承認後） | PMO、Leader、Member | スキル・ハーネス索引を正本とする機械可読部 |

---

## 4. 要求版・現在必須結果セット結合・ハッシュ直列化規則（SOL-C01・SOL-C03）

### 4.1 再実行承認時の即時未充足化（SOL-C01）
- 必須 Step に対する再実行が承認・予約された**同一の単一原子コミット内（§5.1）で直ちに**、PMO は `status.yml: current_result_set.required_runs` の該当 `(assignment_id, step_id)` を **`run_status: pending_rerun`、`facts_verified: false`、`result_sha256: null`** へ切り替え、**`current_result_set.result_set_hash` を `null`（未確定）として即時無効化**する。
- 実行中（`pending_rerun` / `running`）・結果欠落・失敗・境界拒否の状態では、**以前の成功 `run_id` へ戻して完了させることを禁止**する。
- 新しい `run_id` の `result.yml` が生成・検証され `run_status: passed` かつ `facts_verified: true` を満たして初めて新しい `result_set_hash` が確定し、その新ハッシュに対する最新関門3（`gate3_latest`）PASS と PM 完了判断の両方を改めて取得するまで `completed` へ遷移できない。

### 4.2 `result_set_hash` のバイト単位直列化・比較・必須検査導出規則（SOL-C03）
1. **個別結果ハッシュ `result_sha256`**：対象ファイル `.agents/.tasks/<task_id>/runs/<run_id>/result.yml` の**原文生バイト列（raw bytes）**に対する SHA-256 を小文字16進64桁で算出し、`sha256:<64hex>` 形式とする。
2. **欠落・重複・未検証の拒否**：
   - `task-request.yml`（`required: true` の割当）および各 `task-plan.yml`（`required: true` の Step）から導出される必須 `(assignment_id, step_id)` 集合に対し、**欠落**または**同一 `(assignment_id, step_id)` の重複エントリ**が1件でもある場合、`result_set_hash` の算出を拒否（`null`）する。
   - いずれかの必須エントリで `run_status != "passed"`、`facts_verified != true`、または `result_sha256 == null` の場合も算出を拒否（`null`）する。
3. **正規化直列化とハッシュ計算**：
   - 全必須エントリを `(assignment_id, step_id)` の **ASCII 辞書順昇順**に並べる。
   - 各行を `<assignment_id>:<step_id>:<run_id>:<result_sha256>`（UTF-8、改行は LF `\n`、**最終行の末尾にも LF `\n` を1個付与**）で連結する。
   - 連結した UTF-8 バイト列の SHA-256 を `sha256:<lowercase 64hex>` とし、`result_set_hash` とする。
4. **`evaluated_runs` と `required_runs` の比較基準**：
   - `gate3-evidence.json: evaluated_runs` と `status.yml: current_result_set.required_runs` は、**共通4フィールド `(assignment_id, step_id, run_id, result_sha256)` の集合一致**で比較する（オブジェクト丸ごと比較しない）。
   - `required_runs` 側の `run_status == "passed"` および `facts_verified == true` は別途不変条件として全件検査する。
5. **最新関門3単一基準（`gate3_latest`）**：
   - 完了判定（§6.2 条件3）で使用できる関門3証跡は **`status.yml: gate3_latest` が指す最新の1件のみ** とする。同一 `result_set_hash` に過去の PASS 証跡が残っていても、`gate3_latest` が `fail` / `error` / `null` または別ハッシュであれば完了を拒否する。
6. **必須検査集合の導出と帰属検証**：
   - 各必須 `(assignment_id, step_id)` の必須検査名集合は、**関門2ポリシー必須検査（`scope_and_lint`）∪ `task-plan.yml: steps[].verification.checks`** として機械導出する。
   - 導出された全必須検査が `result.yml: facts.check_refs`、`gate3-evidence.json: evaluated_checks`、および各 `*.check.json` に存在し、`status: pass` かつ採用対象と**同一の `(request_version, assignment_id, step_id, run_id)` に帰属**していることを必須検証する。

### 4.3 固定正常テストベクトル（`tests/fixtures/result_set_hash_vector.json`）
テンプレート `templates/result.yml` の原文バイト列を用いた基準正常ベクトル（再計算検証用）：
- `result_sha256`: `sha256:d7f9bbd551222e500118f53958af2c80aa5ac8dc6ec9abcad5810177025f03b7`
- 正規化入力（UTF-8・末尾 LF 含む）: `ASG-01:STEP-01:RUN-001:sha256:d7f9bbd551222e500118f53958af2c80aa5ac8dc6ec9abcad5810177025f03b7\n`
- 期待 `result_set_hash`: `sha256:3df89cc8f352cd73aaf8514c25e1e1d513b73b3c197c8bea7bdbf36280120511`

---

## 5. PM lease・単一原子コミット・予約後交代・再起動復旧規則（SOL-C04）

### 5.1 単一有効 lease・共通起動条件・権限分離・単一原子コミット・復旧プロトコル
1. **すべての予約に適用する共通起動条件（PM・Leader 共通、SOL-C04）**：
   - 有効な lease や担当権限は「誰が承認したか」を示すに過ぎず、「現在も実行が許容されるか」を保証しない。したがって PMO は **`authorized_by_role`（`pm` / `skill_leader`）を問わずすべての予約・起動**について、(a) `inbox` 受理時、(b) `.pmo.lock` 内の単一原子コミット直前、(c) `state: reserved` → `dispatched` の実起動直前（`.pmo.lock` 内）の3時点で以下5条件すべてを検証し、1つでも満たさない場合は起動を拒否（`reserved` なら起動せず `state: cancelled`）する：
     1. `reservation.request_version == status.request_version`（要求版が未改訂）
     2. `reservation.plan_version == active_assignment.plan_version`（計画版が未改訂）
     3. `status.task_status == "running"`（保留・中止・完了状態ではない）
     4. 対象 `assignment_id` が活性状態（`aborted` / `completed` ではない）
     5. 全体予算・時間上限および L1 割当回数上限（`runs_used < max_runs`）以内である
2. **役割別の権限検証（上記共通起動条件に加えて適用）**：
   - `status.yml` の `pm_lease`（`lease_id`, `lease_epoch`, `holder_client`, `holder_session_id`, `issued_at`）を唯一の有効 PM 権限正本とする。
   - 実行予約（`reserved_attempts.<key>`）には不変コマンド参照（`command_id`）、`request_version`、`plan_version`、および `authorized_by_role`（`pm` | `skill_leader`）を必ず記録する：
     - **`authorized_by_role: "pm"`**（PM 承認による起動・再実行等）：予約レコードに `lease_id`, `lease_epoch`, `sender_id`, `sender_client` の**4項目すべて**を保持し、上記3時点で `status.pm_lease` と**4項目すべて**の一致を検証する。**lease 4項目が一致していても、共通起動条件（1）を満たさなければ起動を拒否し `state: cancelled` とする**。
     - **`authorized_by_role: "skill_leader"`**（Leader 権限による割当内 `run_step`・L1 範囲内 `approve_rerun`）：PM lease 4項目は `null` とし、予約レコードに `leader_skill`, `assignment_id`, `plan_version` を保持し、上記3時点で対象 `assignment_id` の担当 Skill が `leader_skill` と一致することを検証する。
3. **単一原子コミット（Single Atomic Commit）**：
   - PMO は `.agents/.tasks/<task_id>/.pmo.lock` を取得した排他区間内で、**状態変更（`task_status`, `current_result_set` 再実行無効化, `gate3_latest`）・`processed_command_ids` 追加・`reserved_attempts` 記録のすべてを同一の `status.yml` 変更として一時ファイルへ書込み → `fsync` → 原子 `rename` → 親ディレクトリ `fsync` で1回の永続コミット**として確定する。
4. **予約後交代（`handover`）および状態変更時の扱い**：
   - `reserved_attempts.<key>` は `{ run_id, state, command_id, request_version, authorized_by_role, lease_id, lease_epoch, sender_id, sender_client, leader_skill, assignment_id, plan_version, run_token, reserved_at, dispatched_at, worker_ref }` を持つ（`state`: `reserved | dispatched | finished | cancelled`）。
   - `state: reserved`（予約済み・未起動）の実行は、実プロセス起動直前に `.pmo.lock` を取得して**共通起動条件（1）および役割別権限検証（2）の双方**を通過したときのみ `state: dispatched`（および不変実行識別子 `run_token = "<task_id>:<run_id>"`）を単一原子コミットしてから起動する。
   - **PM 予約後に `handover` が発生した場合、または lease が有効なまま要求版改訂・計画改訂・作業保留/中止・予算超過が発生した場合、未起動の `state: reserved` は起動せず `state: cancelled` とし拒否イベントを記録する**。Leader 予約も共通起動条件（1）または担当権限を満たさない場合は起動せず `state: cancelled` とする。
5. **起動境界クラッシュを含む PMO 再起動復旧規則**：
   - 実行器は起動時に不変実行識別子 **`HARNESS_RUN_TOKEN=<task_id>:<run_id>`** を環境へ付与し、起動直後にマーカー `.agents/.tasks/<task_id>/runs/<run_id>/.runner.pid` を記録する。
   - **(A) コミット前クラッシュ**（`status.yml` 未更新・`command_id` 未記録）：`inbox/` の未処理コマンドを通常の3時点検証から再処理する。
   - **(B) `reserved` コミット後・実起動前クラッシュ**（未起動）：`.pmo.lock` 内で**共通起動条件（1）と役割別権限検証（2）の双方**を再確認し、**両方有効であれば1回のみ `dispatched` へ原子遷移して起動、いずれか無効であれば起動せず `state: cancelled`** とする。
   - **(C) `dispatched` 原子コミット直後・実プロセス起動前クラッシュ**（`state: dispatched`, `worker_ref: null`）：`HARNESS_RUN_TOKEN` / `.runner.pid` / `result.yml` を走査する。生存プロセスも `result.yml` も確認できず**起動成否を確定できない場合、同一 `run_id` の自動再起動を禁止**し、信頼実行器（PMO）が `run_status: unobservable`, `exit_code: null`, `failure_classification: process_crash` の失敗 `result.yml` を生成して `state: finished` へ収束する（再試行は新 `run_id` で予約）。
   - **(D) 実プロセス起動直後・`worker_ref` 保存前クラッシュ**（`state: dispatched`, `worker_ref: null`）：`.runner.pid` および `HARNESS_RUN_TOKEN` で実プロセスを特定し、`worker_ref` を補完して観測合流する（**二重起動禁止**）。プロセスが既に終了し `result.yml` があれば取込み、なければ (C) 同様に `unobservable` 失敗 `result.yml` で終結する。
   - **(E) `dispatched`（`worker_ref` 記録済み）での再起動**：二重起動せず `worker_ref`・`result.yml` の観測へ合流する。
   - **(F) `state: finished` / `cancelled`**：終端済み。無視する。

### 5.2 `inbox-command.yml` の `sender_role × action` 許可マトリクス

| `action` | 許可 `sender_role` | `lease`・`sender_client` 必須 | 必須フィールド／`payload_ref` |
|---|---|---|---|
| `submit_request` | `pm` | 必須 | `request_version`, `payload_ref` (`task-request.yml`) |
| `submit_plan` | `skill_leader` | `null` | `target_assignment_id`, `payload_ref` (`task-plan.yml`) |
| `run_step` | `skill_leader` | `null` | `target_assignment_id`, `target_step_id`, `payload_ref` (`task-plan.yml`) |
| `approve_rerun` | `pm`, `skill_leader`（L1 範囲内） | `pm` 時必須 | `target_assignment_id`, `target_step_id`（同一原子コミットで `pending_rerun`＋`result_set_hash: null` 化） |
| `execute_gate3` | `pm`, `skill_leader` | `pm` 時必須 | `request_version`, `expected_result_set_hash`（非 `null`） |
| `request_complete` | `pm` | 必須 | `request_version`, `expected_result_set_hash`（非 `null`）, `payload_ref` (`judgment.yml`) |
| `pause_task` / `resume_task` / `abort_task` | `pm` | 必須 | `request_version`, `payload_ref` (`judgment.yml` または `task-request.yml`) |
| `handover` | `pm`（新セッション・認証済み `pmo.sh handover`） | 交代要求として処理 | `.pmo.lock` 内で `lease_epoch + 1` を原子確定 |

*(注：`sender_role: runner` は実行器からの完了/異常終了通知用内部イベント通知に限定し、状態遷移判断・完了要求コマンドを発行不可。)*

---

## 6. 状態値（Enum）・型・完了遷移条件の正本

### 6.1 L2 作業状態（`status.yml: task_status`、Enum: `TaskStatus`、SOL-C05）

| 状態値 | 意味 | 再開／次遷移の前提条件 |
|---|---|---|
| `draft` | 要求作成中（未提出） | 有効 PM が `task-request.yml` を提出 → `queued` |
| `queued` | 受付済み・割当開始待ち | 依存解決・予算内 → `running` |
| `running` | 1つ以上の Skill 割当が進行中 | 全必須割当終了→審査、または例外で非完了状態へ |
| `waiting_human` | PM の人判断要求または保留に対する確認待ち | `task-request.yml` の `answers` 記録＋有効 PM 再開命令 → `running`（中止時は別途 `decision: abort` → `aborted`） |
| `paused_budget` | 予算または時間上限に到達（新規実行禁止） | 予算・期限の上限改訂（新 `request_version`）＋有効 PM 再開命令 → `running` |
| `paused_improvement` | L3 Harness 改善ループの検証・採否待ち（`HRN-REQ-010`） | ① **PM 採択**：検証済み改善版を適用 → 元作業で**新 `run_id` を発行** → **既存の受入条件を再検証**（`running`）<br>② **PM 却下または隔離検証失敗**：保留維持（`waiting_human` または `paused_improvement` 維持。自動 `aborted` 禁止）<br>③ **適用失敗**：直前の検証済み固定版へ**ロールバック**した上で保留（`waiting_human`） |
| `aborted` | 明示的な PM 中止判断（`decision: abort`）による終了（終端） | 同一 `task_id` での再実行不可（必要時は新規 `task_id`） |
| `completed` | 完了（終端） | **下記 §6.2 の全6条件を PMO ロック内で機械検証してすべて満たしたときのみ遷移** |

### 6.2 `completed` 遷移の機械的成立条件（PMO 検証・`HRN-REQ-009`）

関門3の審査実行（`stop_gate.py`）は `completed` 遷移と分離する。PMO は `.pmo.lock` 内で以下 **6条件がすべて同時に成立** したときのみ `task_status: completed` を単一原子コミットする：
1. 現在の `request_version` の全必須 `(assignment_id, step_id)` に最新の `result.yml` が存在し、`pending_rerun` が 0件、すべて `run_status: passed` かつ `facts_verified: true` であり、欠落・重複なく算出された有効な `current_result_set.result_set_hash`（非 `null`）が確定している。
2. 導出された全必須検査（`scope_and_lint` ∪ `task-plan.yml: verification.checks`）が各 `*.check.json`（`check.schema.json` 準拠）および `gate3-evidence.json: evaluated_checks` で `status: pass` かつ採用対象と**同一の `(request_version, assignment_id, step_id, run_id)` に帰属**している。さらに `task-request.yml: required_approvals`（承認不要時は `[]`）の全件が `status: approved` かつ `approved_by`・`approved_at`・`target_task_id`・`approved_scope`・`approval_evidence_ref` が揃っている。
3. **`status.yml: gate3_latest` が指す最新の関門3証跡（`evidence/gate3-<evidence_id>.json`）1件自体**が `overall_status: pass` であり、現在の `request_version`・`result_set_hash`、共通4フィールドの `evaluated_runs` 集合一致、および `evaluated_runs` からの再計算ハッシュとすべて一致している（同一セットに最新 FAIL がある場合、過去の PASS は無効）。
4. 現在の `request_version`・`result_set_hash`・上記 `gate3_latest.evidence_id` に完全一致する `judgment.yml`（`decision: complete`）が存在する（旧 `result_set_hash` の判断は無効：`TC-HRN-009-N6`）。
5. 当該完了命令および `judgment.yml` の `lease_id`・`lease_epoch`・`sender_id`・`sender_client` が、**`.pmo.lock` 内の状態変更直前**の `status.yml: pm_lease` と完全一致している。
6. 最終報告 `task-report.yml` が同一 `request_version`・`result_set_hash`・`gate3_latest.evidence_id` に対して保存済みである。

*(注：関門4 `.githooks/pre-commit` は作業完了とは分離したコミット・切替ゲートであり、切替時は関門4通過を別途必須とする。)*

### 6.3 独立した 4種のカウンタ単位（SOL-03）

| カウンタ | 単位 | 上限・基準 | 備考 |
|---|---|---|---|
| L1 改善再試行 | 割当（`assignment_id`） | 初回1回＋改善再試行最大3回（`max_runs = 4`） | 予算・時間上限に先に達した場合は新規起動禁止 |
| 監視無進展 | `board_watch` 監視窓 | 3回連続無成果（初期基準） | 長時間 Yocto ビルドは進行証跡で照合し誤判定防止 |
| PM 基準未達代替検討 | 判断案件（`decision_id`） | 異なる方法 最大3案 | 1案以上の結果で3案消化を待たず判断可 |
| MAI Code 2 投票 | 単一判定呼出し | 同一入力 3回実行一致（`3/3`） | 投票一致率であり校正済み確率とみなさない |

### 6.4 判定階層（JEV）`method × route_status` 組合せ規則・ツール実行契約（SOL-C06・SOL-C07）

- **JEV `method × route_status` フィールド組合せ正本（`jev.yml`）**：
  - 基準未達（`below_threshold`）時の **`selected_value` は常に `null` に固定**し、最高候補を参考記録する場合は別キー `top_candidate_hint`（`string | null`）へ分離する。
  - egress 遮断時の最上位 `route_status` は単一 Enum 値 **`blocked_egress`** に固定し、具体的遮断理由は `egress_check.status`（`blocked_sensitive` | `blocked_guard_error`）に記録する。

| `method` | `route_status`（単一 Enum） | `egress_check.status` | `calibrated` | `probability` | `vote_agreement` | `selected_value` | `top_candidate_hint` | `threshold_met` | `model_judgment_held` |
|---|---|---|---|---|---|---|---|---|---|
| `jev` / `decision` | `ok` | `pass` | `true`（`calibration_evidence_ref` 必須）または `"unverified"` | 必須（`top1 >= 0.70`, `margin >= 0.15`） | `null` | 決定値（候補内） | `null`（任意） | `true` | `false` |
| `jev` / `decision` | `below_threshold` | `pass` | `true`（根拠必須）または `"unverified"` | 必須（観測値） | `null` | **`null`（固定）** | 任意（最高候補名または `null`） | `false` | `false`（PM 最大3案、経路切替禁止） |
| `ensemble`（MAI） | `ok` | `pass` | `false` | `null` | 必須（`3/3`, `1.0`） | 決定値（候補内） | `null` | `true` | `false` |
| `ensemble`（MAI） | `below_threshold` | `pass` | `false` | `null` | 必須（不一致観測値） | **`null`（固定）** | 任意（最多票候補または `null`） | `false` | `false`（経路切替禁止） |
| `jev` / `decision` / `ensemble` | `route_error` | `pass` | `false` | `null` | `null` | `null` | `null` | `false` | `false`（次経路へフォールバック診断） |
| `none` | `blocked_egress` | `blocked_sensitive` \| `blocked_guard_error` | `false` | `null` | `null` | `null` | `null` | `false` | `true`（送信遮断・モデル判定のみ保留） |
| `none` | `all_unavailable` | `pass` | `false` | `null` | `null` | `null` | `null` | `false` | `true`（モデル判定のみ保留、全作業自動停止ではない） |

- **ツール2段階承認・スキーマ・起動前／起動後検査の分離（`tool-manifest.yml`、SOL-C06）**：
  - `invocation.executable` と `invocation.args`（配列）を分離し、`invocation.output_schema_ref` は実 JSON Schema **`templates/check.schema.json`** を参照する（例示 `check.json` をスキーマとして渡さない）。
  - `invocation.input_schema_ref` の `default` 値適用および `arg_mapping`（例：`selftest: true` → `when_true_append_args: ["--selftest"]`）の展開は、正規呼出器 **`harness tool run`（`scripts/harness.py`、互換別名 `gcu3 tool run`）** が責任を持って実行する。
  - **起動前検査（Pre-launch：1項目でも不一致なら起動を拒否）**：
    1. **登録状態**：`approval.status == "registered"` かつ `approval.operational_registration_approval.approved == true`（`sandbox_approved` のみでの運用起動禁止）。
    2. **承認済み経路・版・ハッシュの一致**：
       - 実行対象スクリプト（`target_script_arg_index` が非 `null` なら `args[target_script_arg_index]`、それ以外は `executable`）の正規化実パス == `realpath(source.vendor_path)` == `realpath(operational_registration_approval.vendor_path)`。
       - 選択・要求バージョン（`task-plan.yml: requires_tools[].version_pin`）== `manifest.version` == `operational_registration_approval.vendor_version`。
       - 実体ファイルの SHA-256 == `source.sha256` == `operational_registration_approval.vendor_sha256`（実運用登録では全0・全1等のプレースホルダハッシュを拒否）。
    3. **呼出ロール権限**：呼出主体ロール ∈ `invocation.allowed_roles`。
    4. **入力スキーマ検証**：呼出入力が `invocation.input_schema_ref` に合格する。
  - **起動後検査（Post-execution：不合格時は有効な検査証跡として採択禁止）**：
    1. 実行出力が `invocation.output_schema_ref`（`templates/check.schema.json`）に合格すること。スキーマ違反・JSON 破損時は有効な検査証跡として採択せず、`failure_classification: invalid_output` として拒否する。

### 6.5 ファイル → キー経路 → 型 → 必須／条件部 → Enum 正本表（SOL-C07）

予約状態（`RequiredRunState`：`pending_rerun` 含む）と実測観測状態（`ObservedRunStatus`：`pending_rerun` 除外）を分離する。

| 対象ファイル | 実キー経路 | 型 | 必須／条件部 | Enum 名・許容値・条件 |
|---|---|---|---|---|
| `task-request.yml` | `target_repo_kind` | `string` | 必須 | `RepoKind`: `harness_submodule` \| `product_root` |
| `task-request.yml` | `priority` | `string` | 必須 | `Priority`: `low` \| `normal` \| `high` \| `critical` |
| `task-request.yml` | `required_approvals` | `array<object>` | 必須（不要時は `[]`） | 記載時は `ApprovalStatus`: `pending` \| `approved` \| `rejected`。`approved` 時は `approved_by`, `approved_at`, `target_task_id`, `approved_scope`, `approval_evidence_ref` 必須 |
| `task-plan.yml` | `steps[].member_agent` | `string` | 必須 | `MemberAgent`: `implementer` \| `tester` \| `reviewer` |
| `handoff.yml` | `claimed_status` | `string` | 必須 | `ClaimedStatus`: `completed` \| `blocked` \| `partial` \| `failed` |
| `result.yml` | `facts.run_status` | `string` | 必須 | `ObservedRunStatus`: `queued` \| `running` \| `passed` \| `failed` \| `timed_out` \| `aborted` \| `boundary_rejected` \| `unobservable`（`pending_rerun` 不可） |
| `result.yml` | `facts.exit_code` | `integer \| null` | 条件部 | 未起動（`boundary_rejected`）または `unobservable` 時は `null`、終了時は整数 |
| `result.yml` | `facts.failure_classification` | `string \| null` | 条件部 | `passed` 時は `null`。失敗系時は必須 `FailureClass`: `tool_missing_restore` \| `env_error` \| `invalid_output` \| `new_tool_required` \| `scope_violation` \| `timeout` \| `process_crash` |
| `task-report.yml` | `jev_records[].vote_agreement` | `object \| null` | 条件部 | `jev.yml` と同一オブジェクト型 `{ matched_votes, total_votes, agreement_ratio }`（`ensemble` 時必須、その他 `null`） |
| `check.json` | `status` | `string` | 必須 | `CheckStatus`: `pass` \| `fail` \| `error` \| `skipped`（`check.schema.json` で検証） |
| `gate3-evidence.json` | `overall_status` | `string` | 必須 | `Gate3Status`: `pass` \| `fail` \| `error` |
| `leader-judgment.yml` | `decision` | `string` | 必須 | `LeaderDecision`: `accept_assignment` \| `retry_plan` \| `escalate_to_pm` |
| `leader-judgment.yml` | `escalation.reason_code` | `string \| null` | 条件部 | `decision == "escalate_to_pm"` 時は必須（`impact`, `recommended_action` も必須）。`EscalationReason`: `max_runs_reached` \| `budget_exceeded` \| `scope_expansion_needed` \| `cross_skill_impact` \| `out_of_authority` \| `unresolvable` |
| `judgment.yml` | `decision` | `string` | 必須 | `PmDecision`: `complete` \| `rework` \| `pause_human` \| `pause_improvement` \| `abort` |
| `judgment.yml` | `result_set_hash`, `gate3_evidence_id` | `string \| null` | 条件部 | `decision == "complete"` 時は非 `null` 必須。非完了判断で未確定時は省略せず明示的 `null` |
| `judgment.yml` | `improvement_decision.adoption` | `string \| null` | 条件部 | L3 採否時必須 `ImprovementAdoption`: `adopt` \| `reject` \| `rollback` |
| `jev.yml` | `egress_check.status` | `string` | 必須 | `EgressStatus`: `pass` \| `blocked_sensitive` \| `blocked_guard_error` |
| `jev.yml` | `method` | `string` | 必須 | `JudgmentMethod`: `jev` \| `decision` \| `ensemble` \| `none` |
| `jev.yml` | `route_status` | `string` | 必須 | `RouteStatus`: `ok` \| `prohibited_unapproved` \| `prohibited_unconfigured` \| `route_error` \| `below_threshold` \| `blocked_egress` \| `all_unavailable` |
| `jev.yml` | `selected_value`, `top_candidate_hint` | `string \| null` | 条件部 | `route_status == "ok"` 時のみ `selected_value` 非 `null`。`below_threshold` 時は `selected_value: null` 固定（参考候補は `top_candidate_hint`） |
| `jev.yml` | `calibrated` | `boolean \| string` | 必須 | `CalibrationState`: `true`（`calibration_evidence_ref` 必須）\| `false` \| `"unverified"`（§6.4 組合せ表準拠） |
| `status.yml` | `task_status` | `string` | 必須 | `TaskStatus`: `draft` \| `queued` \| `running` \| `waiting_human` \| `paused_budget` \| `paused_improvement` \| `aborted` \| `completed` |
| `status.yml` | `pm_lease.holder_client` | `string` | 必須 | `PmClient`: `antigravity` \| `github_copilot` |
| `status.yml` | `assignments[].status` | `string` | 必須 | `AssignmentStatus`: `assigned` \| `planning` \| `running` \| `verifying` \| `escalated` \| `completed` \| `aborted` |
| `status.yml` | `current_result_set.required_runs[].run_status` | `string` | 必須 | `RequiredRunState`: `ObservedRunStatus` ∪ `{ pending_rerun }` |
| `status.yml` | `reserved_attempts.<key>.state` | `string` | 必須 | `AttemptReservationState`: `reserved` \| `dispatched` \| `finished` \| `cancelled` |
| `status.yml` | `reserved_attempts.<key>.authorized_by_role` | `string` | 必須 | `ReservationAuthorizer`: `pm`（lease 4項目必須）\| `skill_leader`（`leader_skill`/`assignment_id`/`plan_version` 必須、lease 4項目 `null`） |
| `inbox-command.yml` | `sender_role` | `string` | 必須 | `SenderRole`: `pm` \| `skill_leader` \| `runner` |
| `inbox-command.yml` | `sender_client` | `string \| null` | 条件部 | `sender_role == "pm"` 時必須 `PmClient` |
| `inbox-command.yml` | `action` | `string` | 必須 | `InboxAction`: `submit_request` \| `submit_plan` \| `run_step` \| `approve_rerun` \| `execute_gate3` \| `request_complete` \| `pause_task` \| `resume_task` \| `abort_task` \| `handover`（§5.2 権限表準拠） |
| `events.jsonl` | `event_type` | `string` | 必須 | `WatchEventType`: `plan_delayed` \| `report_missing` \| `process_exited` \| `no_progress` \| `unobservable` \| `budget_exceeded` \| `timeout_aborted` \| `boundary_rejected` \| `pm_command_rejected` \| `rerun_invalidated` \| `gate3_executed` \| `task_completed` \| `task_paused` \| `task_aborted` \| `handover_completed` |
| `events.jsonl` | `attempted_lease_id`, `attempted_lease_epoch` | `string \| null`, `integer \| null` | 条件部 | `pm_command_rejected` 時に拒否対象値（0 含む）を格納し、有効 `lease_epoch >= 1` 規則と分離 |
| `tool-manifest.yml` | `source.origin_kind` | `string` | 必須 | `ToolOriginKind`: `local_internal` \| `web_acquired` |
| `tool-manifest.yml` | `approval.status` | `string` | 必須 | `ToolApprovalStatus`: `discovered` \| `sandbox_approved` \| `sandbox_failed` \| `registered` \| `rejected` \| `revoked` |
| `tool-manifest.yml` | `invocation.permissions.side_effects` | `string` | 必須 | `ToolSideEffects`: `none` \| `local_read_only` \| `scoped_write` |
| `board.yml` | `declared_plan.items[].declared_status` | `string` | 必須 | `DeclaredStepStatus`: `pending` \| `in_progress` \| `submitted` \| `blocked` |
| `board.yml` | `observed_actuals.items[].observed_status` | `string` | 必須 | `ObservedRunStatus`（`pending_rerun` 不可、PMO のみ更新） |
| `board.yml` | `issues[].verification_result` | `string` | 条件部 | 課題記載時必須 `IssueVerification`: `open` \| `verified_closed` \| `escalated` |

---

## 7. 共通テンプレート・スキーマ・テストフィクスチャ一覧（1.1〜1.10）

| 目録 | ファイル | 用途 |
|---|---|---|
| 1.1 | [templates/task-request.yml](templates/task-request.yml) | PM の全体要求（必須5キー＋割当・予算・承認 `[]` 規則・answers） |
| 1.2 | [templates/task-plan.yml](templates/task-plan.yml) | Skill Leader の専門計画（`verification.checks`・`MemberAgent`） |
| 1.3 | [templates/handoff.yml](templates/handoff.yml) | Member の作業申告（facts と分離） |
| 1.4 | [templates/result.yml](templates/result.yml) | 実行単位の観測事実・必須検査3種参照・異常終了失敗証跡 |
| 1.4 | [templates/task-report.yml](templates/task-report.yml) | 作業全体の最終報告（オブジェクト型 `vote_agreement`・`result_set_hash` 含む） |
| 1.5 | [templates/check.json](templates/check.json) | 検査器出力の例示ファイル |
| 1.5 | [templates/check.schema.json](templates/check.schema.json) | 全検査器統一出力の**実 JSON Schema（Draft 2020-12）** |
| 1.5 / 5.7 | [templates/gate3-evidence.json](templates/gate3-evidence.json) | 関門3（`stop_gate.py`）審査証跡（基準ハッシュ・必須検査3種一致） |
| 1.6 | [templates/leader-judgment.yml](templates/leader-judgment.yml) | Skill Leader の割当内判断（`EscalationReason`） |
| 1.6 | [templates/judgment.yml](templates/judgment.yml) | PM の全体・完了・差戻し判断（`lease`・`sender`・`result_set_hash`・試行記録5項目） |
| 1.7 | [templates/jev.yml](templates/jev.yml) | JEV 判定記録実体（経路状態・確率／投票一致率・校正区分・egress） |
| 1.8 | [templates/status.yml](templates/status.yml) | PMO 集約状態（単一原子コミット、`pm_lease`, `current_result_set`, `gate3_latest`, `reserved_attempts`） |
| 1.8 | [templates/inbox-command.yml](templates/inbox-command.yml) | 1ファイル1作成者（追記専用）の `inbox/` 操作要求（§5.2 権限表準拠） |
| 1.8 | [templates/events.jsonl.example](templates/events.jsonl.example) | `events.jsonl` 追記イベント書式例（時刻・`attempted_lease_epoch` 整合済み） |
| 1.9 | [templates/tool-manifest.yml](templates/tool-manifest.yml) | MCP 代替 Tool Catalog / manifest（2段階承認ハッシュ・`executable`/`args`・`check.schema.json` 参照） |
| 1.9 | [templates/tool-input.schema.json](templates/tool-input.schema.json) | ツール共通入力 JSON Schema（`scripts/harness.py` デフォルト適用・`arg_mapping` 対象） |
| 1.10 | [templates/board.yml](templates/board.yml) | Skill Leader 単位の作業状況板（絶対規則参照／申告部［Leader］／実測部［PMO］／課題） |
| 9.1 | [tests/fixtures/result_set_hash_vector.json](tests/fixtures/result_set_hash_vector.json) | `result_set_hash` 固定正常テストベクトル（再計算検証基準） |
| 9.1 | [tests/fixtures/pos_01_complete/](tests/fixtures/pos_01_complete/) | 実行可能検証経路でそのまま読み込める正常完了フィクスチャ一式（完了命令・結果・3種 `*.check.json`・`gate3-GATE3-001.json` 含む） |
| 9.1 | [tests/fixtures/contract_scenarios.json](tests/fixtures/contract_scenarios.json) | 正常シナリオ1種（実ファイル参照）＋必須負例6種（SOL-C03・C04・C06 検証用） |

---

## 8. 現行スクリプト調査・後続作業との関係

- VM 上の現行スクリプトの機能抽出は読み取り専用で並行実施し、切替前に作成目録第10節および `docs/harness-requirements.md` §5 へ照合する。
- 本書および `templates/` の確定は文書・契約設計段階であり、ST（単体検査＋ファイル間契約検査＋最小ツールカタログによる正規 CLI `harness tool list/describe/run`［互換別名 `gcu3`］実行証跡）、SC（VM 実行・symlink 互換・Doxygen 実出力）、RG（現行機能回帰）および外部判定経路の社内承認は後続段階で証跡をもって検証する。
