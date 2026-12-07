# AI Harness Loop PMO 単一入口統一および汎用文書・Lint 検査統合設計書

| 項目 | 内容 |
| --- | --- |
| 状態 | `確定設計（Phase 1 実装・独立検証基準正本）` |
| 対象ファイル | 12ファイル（§4.1 参照） |
| 上位規定 | [harness-requirements.md](harness-requirements.md) `HRN-REQ-001`〜`039`、[README.md](../README.md) v4.1、[architecture.md](../architecture.md) v3、[documents.md](../.agents/rules/documents.md) |
| 不変制約 | §1.2・§4.2 参照 |

## 1. 目的およびスコープ境界の定義

### 1.1 目的

作業範囲は広げず、製品に依存しない共通基盤機能3点だけを最小限の変更で統合する。

1. `python3 scripts/pmo.py` を単一入口として統一する。`submit` / `handover` を追加し、`scripts/pmo.sh` と `adapters/windows/pmo.ps1` は薄い互換ラッパーにする。
2. 新規の `scripts/doc_lint_check.py` を関門2（`scripts/boundary_runner.py`）と関門4（`.githooks/pre-commit`）へ統合する。このスクリプトは、Python 標準ライブラリだけで書く汎用文書衛生検査（[documents.md](../.agents/rules/documents.md) 準拠）と、外部 Lint の結果を fail-closed で `0/1/2` に正規化するエンジンを持つ。`scripts/stop_gate.py` は変更せずに連動させる。
3. アダプタに `doc_lint` 拡張フックを追加する（`scripts/adapter_loader.py` / `adapters/default/adapter.yml`）。

### 1.2 現行コア事実とスコープ／非スコープ境界（SSOT 正本）

| 区分 | 対象（現行コード行番号） | 本設計の境界 |
| --- | --- | --- |
| 本作業スコープ① | `scripts/pmo.py`（L85-L102, L600-L961, L990-L1080, L1338-L1445）、`scripts/pmo.sh`（L22-L102）、`adapters/windows/pmo.ps1`（L6-L104） | 単一入口統一（§2 参照） |
| 本作業スコープ② | [documents.md](../.agents/rules/documents.md)（L12-L24）、`scripts/boundary_runner.py`（L147-L198, L600-L770, L804, L871-L990）、`.githooks/pre-commit`（L34-L125）、新規 `scripts/doc_lint_check.py` | 文書・Lint 検査の関門統合（§3 参照） |
| 本作業スコープ③ | `scripts/adapter_loader.py`（L22-L90, L104-L141）、`adapters/default/adapter.yml`（L1-L20） | アダプタ `doc_lint` 拡張フック（§3.2 参照） |
| 非スコープ1 | PMO イベント永続化・復旧基盤：`scripts/pmo.py`（L124-L149, L659-L704, L1155-L1268）、[README.md](../README.md) §2・§5.1（L42-L67, L142-L155） | 単一原子コミット・`events.jsonl` 追記・復旧境界 A〜F を維持する。永続アウトボックス（`.pending-events.json`）と `events.jsonl` 末尾バイト修復は新設しない |
| 非スコープ2 | 関門2 全ツリー `_snapshot_tree`：`scripts/boundary_runner.py`（L172-L190, L804, L871, L935-L975） | `_snapshot_tree` と既存5段階の失敗優先順位を維持する。`after_snap` 走査時点のワークスペース内 FIFO を非ブロッキングで走査することは、関門2 全体では保証しない。非ブロッキング・非追従読取の適用先は、既存スナップショットと①〜⑤を通過して第6段階へ到達した対象と、`pmo.py` / `doc_lint_check.py` の新規読取境界に限る |
| 非スコープ3 | 正本 `README.md`（L168 等）、`scripts/render_board_dashboard.py`（L654-L678） | 変更しない。`pmo.sh` ラッパーを維持するため、`README.md` とダッシュボード L654-L662 はそのまま動作する。L664-L678 の `approve_rerun` UI 雛形は必須キー（`schema_version`, `command_id`, `created_at`）を省略しているため、`submit` では終了コード `2` で拒否する。これを互換境界とする（§4.3 `T.B.D.-05` 参照） |
| 非スコープ4 | 登録済み7ツール（`tools/manifests/*.manifest.yml`、`check_team_harness.py`, `contract_validator.py`, `plan_check.py`, `result_facts.py`, `direction_facts.py`, `trace_check.py`, `status_report.py`）、`scripts/stop_gate.py`、`templates/` 全ファイル、許可した2ファイル以外の `adapters/` 配下全体 | 一切変更しない |
| 非スコープ5 | 製品固有フロントマター・A-SPICE 追跡・Doxygen・ビルド・マルチ主体暗号認証・Phase 1 での未承認外部バイナリ起動（`HRN-REQ-033`〜`035`） | 対象外 |

## 2. python3 scripts/pmo.py 単一入口の統一設計

### 2.1 サブコマンド構成と引数契約（SSOT 正本）

| サブコマンド | 区分 | 引数契約 |
| --- | --- | --- |
| `init` / `tick` / `wait` / `recover` / `abort-run` / `daemon` | 既存 | 引数・出力を現行のまま維持する |
| `submit` | 追加 | `--repo-root`（既定 `REPO_ROOT_DEFAULT`）、`--task-root`（既定 `REPO_ROOT_DEFAULT`）、`--task-id`（必須）、`--command-file`（必須、CWD 基準で解決）、`--isolation-driver`（既定 `"auto"`）、`--adapter`（既定 `None`）、`--worker-cmd`（既定 `None`、未指定時は `HARNESS_WORKER_CMD` を使用）、`--no-tick`（既定 `False`） |
| `handover` | 追加 | `--repo-root`（既定 `REPO_ROOT_DEFAULT`）、`--task-root`（既定 `REPO_ROOT_DEFAULT`）、`--task-id`（必須）、`--client`（既定 `"antigravity"`）、`--session-id`（既定 `"session-001"`）、`--lease-id`（既定 `""`、空なら自動採番）、`--no-tick`（既定 `False`） |

- `handover` は `--adapter`・`--worker-cmd`・`--isolation-driver` を使わない。`templates/inbox-command.yml` に無い未知オプション（`--request-id`, `--command-id`, `--target-run`, `--notes`, `--ttl-sec` 等）は終了コード `2` で拒否する。
- 公開関数 `process_inbox(task_root, repo_root, task_id) -> List[Dict[str, Any]]` は、既存テスト（`tests/test_step5_pmo_and_board.py` L375、`tests/test_step8_integration_and_regression.py` L169）との互換のため、戻り値 `List[Dict[str, Any]]`（`outcomes`）を変えない。
- 内部ヘルパー `_process_inbox_locked(...) -> Tuple[List[Dict[str, Any]], bool]` は `(outcomes, should_dispatch)` を返す。`process_inbox` は `.pmo.lock` を獲得してからこのヘルパーを呼び、`outcomes` だけを返す。

### 2.2 ファイルシステム安全境界（非リンク／非リパースポイント・単一読込・原子的掲示・保管の SSOT 正本）

本節の共通関数は、関門2（§3.4.1）と `scripts/doc_lint_check.py`（§3.3）でも共有する。他節では `§2.2 参照` と書く。

1. **リンク・リパースポイント統一判定 `_is_symlink_or_reparse_point(st)`**
   - `os.lstat(path)` の結果 `st` について、次のいずれかが真ならリンク／リパースポイントと判定する。
     - `stat.S_ISLNK(st.st_mode)`
     - Windows（`os.name == "nt"`）での `bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)`
     - Windows での `getattr(st, "st_reparse_tag", 0) != 0`
   - Windows のディレクトリジャンクション（`IO_REPARSE_TAG_MOUNT_POINT`）などの経路再指定リパースポイントは、`S_ISDIR` が真で `S_ISLNK` が偽になる。この判定はそれらも遮断する。
2. **タスク・`inbox` 階層の非リンク検証 `_ensure_non_symlink_task_paths(task_root_res, task_id)`**
   - `task_id` は `contract_validator.TASK_ID_RE`（`^HRN-[0-9]{8}-[0-9]{3}$`、`scripts/contract_validator.py` L135）に一致しなければならない。違反時は終了コード `2`。
   - 起点は信頼済みの実体ルート `task_root_res = Path(os.path.realpath(task_root))` とする。未検証のパスに先に `.resolve()` を呼んではならない（中間のジャンクションやリンクを透過してしまうため）。
   - `.pmo.lock` の獲得前に加え、獲得後の `mkdir`・掲示・保管・状態更新それぞれの直前にも次を検証する。
     - `.agents`・`.agents/.tasks`・`.agents/.tasks/<task_id>` と、`inbox`・`inbox/processed`・`inbox/rejected`（既に存在する場合と `mkdir(exist_ok=True)` の直後）が、すべて `_is_symlink_or_reparse_point(os.lstat(p)) == False` かつ `S_ISDIR` であること。
     - 存在する場合の `.pmo.lock`・`status.yml`・`task-request.yml`・`events.jsonl` が、`_is_symlink_or_reparse_point == False` かつ `S_ISREG` であること。
   - `<task_id>` ディレクトリ、`status.yml`、`task-request.yml` のいずれかが存在しない（タスク未初期化）場合は、終了コード `2`（`"validation_error"`）とする。
   - リンク・ジャンクション・リパースポイントを検出したら書込みを一切行わない。`submit` / `handover` は終了コード `1`（`"runtime_error"`）、`_process_inbox_locked` は `RuntimeError("symlinked_task_or_inbox_path_forbidden")` で即時に止める。
3. **非ブロッキング単一読込 `read_regular_file_bytes_nonblocking(target_path, *, anchor_root)`**（`scripts/doc_lint_check.py` で定義し、`pmo.py`・`boundary_runner.py` から共用する）
   - `anchor_root` は次のとおり決める。
     - タスク内のファイルと関門2 成果物：`task_root_res`
     - 相対指定の `--command-file` と CLI 引数：`Path(os.path.realpath(Path.cwd()))`
     - 絶対指定の外部パス：ファイルシステム根（`/` またはドライブ根）
   - `target_path` には `.resolve()` を使わない。字句上で `anchor_root` からの相対セグメント列に分解し、`..` を含む場合は拒否する。
   - POSIX（Linux / WSL）ではカーネルで保証する。
     1. `anchor_root` を `O_RDONLY | O_DIRECTORY` で開く。
     2. 各中間セグメントを `os.open(seg, O_RDONLY | O_NOFOLLOW | O_DIRECTORY, dir_fd=cur_fd)` で順にたどる。
     3. 末端を `os.open(leaf, O_RDONLY | O_NOFOLLOW | O_NONBLOCK, dir_fd=cur_fd)` で開く。
     4. `os.fstat(fd)` で `S_ISREG` を確認し、同じ fd からバイト列を1回だけ読む。FIFO でも待機せずに拒否する。
   - Windows（`os.name == "nt"`）の保証範囲：
     1. `anchor_root` から末端までの全セグメントを `os.lstat` で調べ、`_is_symlink_or_reparse_point(st) == False`（シンボリックリンクとディレクトリジャンクション等のリパースポイントを拒否）であること、中間が `S_ISDIR`、末端が `S_ISREG` であることを確認する。
     2. ファイルを開き、`os.fstat(fd)` で `S_ISREG` を再確認してから1回だけ読む。
     3. 検査から `open` までのわずかな競合窓は、Windows 版 Python 標準ライブラリの OS 上の制約として保証範囲外とする。
   - 例外区分（両 OS 共通）：
     - `..` 含有／`anchor_root` 逸脱、リンク・ジャンクション・リパースポイント検出（POSIX の `ELOOP` / `ENOTDIR` を含む）、または非 `S_ISREG`（FIFO・ディレクトリ・デバイス等）の場合は、専用例外 `NonRegularFileError(ValueError)` を送出する。
     - ファイル未存在・I/O 読取失敗は `FileNotFoundError` / `OSError` を送出し、`NonRegularFileError` と厳密に区別する。
   - 呼出し元ごとの例外写像（本項で一元定義する）：
     - `pmo.py submit --command-file`：`NonRegularFileError`・`FileNotFoundError`・`OSError` のいずれも検証エラー（終了コード `2`、§2.4 参照）とする。
     - `pmo.py` 生産者側重複走査（§2.3.2）：`inbox/` 等に既存の FIFO 等の非通常ファイルがあっても待機・失敗せず、`NonRegularFileError` を送出したエントリをスキップする。
     - `doc_lint_check.py` および関門2 第6段階（§3.3・§3.4.1）：`NonRegularFileError` は `DOC_LINT_NON_REGULAR_FILE`（`status: "error"`）、`FileNotFoundError` / `OSError` は `DOC_LINT_READ_ERROR`（`status: "error"`）へ写像する。
4. **`os.link` による原子的・非上書き掲示と、ロック内の非上書き保管 `_archive_inbox_file_locked`**
   - 掲示の手順：
     1. `_ensure_non_symlink_task_paths` を通過した後、`inbox/.tmp.<pid>.<uuid4>.part` を `O_CREAT | O_EXCL | O_WRONLY` で作成して書き込み、`flush()` と `os.fsync()` を行う。
     2. `.pmo.lock` を保持したまま `os.link(tmp_path, dest_path)` を実行する。
     3. `finally` で `os.unlink(tmp_path)` を行う。POSIX では親ディレクトリも `fsync` する。
     4. ハードリンクを使えない FS では `os.replace` に切り替えず、`atomic_publish_unsupported_filesystem`（終了コード `1`、`"runtime_error"`）で拒否する。
   - 保管の手順：`.pmo.lock` を保持したまま、移動先 `target_dir / cpath.name` が存在しなければ元の名前で `os.replace` する。同名ファイルが既に存在する場合だけ、`<stem>.dup-<utc_ts>-<uuid4[:8]>.yml` という名前で上書きせずに移動する。

### 2.3 コマンド静的契約・バッチシミュレーション・4実行モード別シーケンス（SSOT 正本）

#### 2.3.1 静的スキーマ・役割・アクション別マトリクス検証（ロック獲得前）

- `submit` の入力ファイルには次を求める。
  - 拡張子は小文字の `.yml`。
  - ベースネームが `.` で始まらない。
  - UTF-8 BOM が無く、UTF-8 として正しい。
  - `yaml.load(..., Loader=cv.UniqueKeyLoader)`（`scripts/contract_validator.py` L143-L157）で読み、重複キーを拒否する。
  - 読取方法は §2.2 参照。
- 許可キーは `templates/inbox-command.yml` の15キーに限る。`pause_task` のときだけ任意の `pause_reason` も許可する。
- 次の識別8キーは明示必須とする。残り7キーは、省略されたら `None` として扱う。

| 必須キー | 条件 |
| --- | --- |
| `schema_version` | `"1.0"` |
| `command_id` | `^CMD-[0-9]{8}T[0-9]{6}Z-[a-z0-9-]+$` |
| `task_id` | `expected_task_id` と一致 |
| `created_at` | 空でなく制御文字を含まない ISO-8601 |
| `sender_role` | アクション別マトリクスで許可された値 |
| `sender_id` | 空でなく、改行や制御文字を含まない `str` |
| `action` | アクション別マトリクスのいずれか |
| `request_version` | `bool` を除く正整数（`>= 1`） |

- `submit` では、`action == "handover"`（`handover_requires_dedicated_subcommand`）と `sender_role == "runner"`（[README.md](../README.md) L170）を終了コード `2` で拒否する。
- `sender_role == "pm"` のときは、次をすべて満たすこと。
  - `sender_client in cv.PM_CLIENTS`（`scripts/contract_validator.py` L95）
  - `lease_id` が `^LEASE-[0-9]{8}T[0-9]{6}Z-[a-z0-9]{4,}$` に一致
  - `lease_epoch` が `bool` を除く正整数（`>= 1`）
- `sender_role == "skill_leader"` のときは、`sender_client is None`、`lease_id is None`、`lease_epoch is None` をすべて満たすこと（`scripts/pmo.py` L712-L713、[README.md](../README.md) L141）。

アクション別マトリクス正本表（`scripts/pmo.py` L706-L726、`scripts/contract_validator.py` L928-L930、[README.md](../README.md) §5.2 と一致させる。`<prefix>` は `.agents/.tasks/<task_id>` を表す）：

| `action` | 許可 `sender_role` | `target_assignment_id` | `target_step_id` | `expected_result_set_hash` | `payload_ref` |
| --- | --- | --- | --- | --- | --- |
| `submit_request` | `pm` | `None` | `None` | `None` | `"<prefix>/task-request.yml"` |
| `submit_plan` | `skill_leader` | `^ASG-[0-9]{2}$` | `None` | `None` | `"<prefix>/assignments/<aid>/task-plan.yml"` |
| `run_step` | `skill_leader` | `^ASG-[0-9]{2}$` | `^STEP-[0-9]{2}$` | `None` | `"<prefix>/assignments/<aid>/task-plan.yml"` |
| `approve_rerun` | `pm`, `skill_leader` | `^ASG-[0-9]{2}$` | `^STEP-[0-9]{2}$` | `None` | `None`（または `"<prefix>/"` 配下の正規 `.yml` 相対パス。`..` は禁止） |
| `execute_gate3` | `pm`, `skill_leader` | `None` | `None` | `^sha256:[0-9a-f]{64}$` | `None`（または `"<prefix>/status.yml"`。`..` は禁止） |
| `request_complete` | `pm` | `None` | `None` | `^sha256:[0-9a-f]{64}$` | `"<prefix>/judgment.yml"` |
| `pause_task` / `resume_task` / `abort_task` | `pm` | `None` | `None` | `None` | `"<prefix>/judgment.yml"` または `"<prefix>/task-request.yml"` |

- ファイル名が `<command_id>.yml` と一致しなくても、互換のため受け付ける。その場合は `warnings` に `"filename_command_id_mismatch"` を記録する。
- `handover` の入力は次のように生成する。
  - `--client in cv.PM_CLIENTS` であること、`--session-id` が空でなく制御文字・改行を含まないこと、`--lease-id` を明示した場合は正規表現に一致することを検証する。違反時は終了コード `2`。
  - `--lease-id` を省略した場合は `LEASE-<UTC_TS>-<slug><hex6>` を自動採番する。`command_id` は常に `CMD-<UTC_TS>-handover-<slug>-<hex6>` を自動採番する。
  - 固定フィールド値は `sender_role: "pm"`、`lease_epoch: 0`（既存 `scripts/pmo.sh` L89-L99、`adapters/windows/pmo.ps1` L83-L93、`tests/test_step5_pmo_and_board.py` L195 準拠）、`action: "handover"` とし、未使用4キー `target_assignment_id`・`target_step_id`・`expected_result_set_hash`・`payload_ref` はすべて `null` とする。
  - `request_version` には `status.yml` の現在値を写し、`yaml.safe_dump(..., sort_keys=False, allow_unicode=True)`（UTF-8・BOM なし・LF）で全15キーを書き出す。
  - Phase 1 の単一 OS アカウント運用では、既存テスト `tests/test_step5_pmo_and_board.py` L192-L206 との互換のため、`inbox/` へ直接置かれた `handover` も消費側で受け付ける（§4.3 `T.B.D.-04` 参照）。

#### 2.3.2 生産者側重複拒否（`.pmo.lock` 内）

- 次のいずれかに該当したら何も変更せず、終了コード `3`（`"conflict_refused"`）とする。
  - `inbox/`・`inbox/processed/`・`inbox/rejected/` に同じファイル名がある。
  - `status.yml` の `processed_command_ids`、または上記3ディレクトリにある通常ファイル `*.yml`（§2.2 の `read_regular_file_bytes_nonblocking` で読む。§2.2 の `NonRegularFileError` を送出する非通常エントリは待機せずスキップする）に同じ `command_id` がある。

#### 2.3.3 順序付き副作用なしバッチシミュレーション `_batch_requires_worker_cmd_dryrun`

- 評価は `sim_st = copy.deepcopy(st_doc)` と `sim_req = copy.deepcopy(req_doc)` の上で行う。ディスク書込み・イベント追記・ファイル移動・証跡生成は一切行わない。
- `include_inbox=False` のときは、`sim_st["reserved_attempts"]` に `state == "reserved"` の項目があるかどうかだけを返す。
- `include_inbox=True` のときは、`inbox/*.yml` を辞書順に並べた列を `_process_inbox_locked` と同じ規則で順に評価する。同期 `submit` では、これから掲示する `(dest_name, cmd)` をファイル名の並び順の位置に仮想的に挿入した列を使う。同じにする規則は次のとおり。
  - 同一バッチ内の `seen_processed_ids` / `seen_rejected_ids`
  - 不正ファイルや未登録の割当などのスキップ
  - `handover` による旧 PM 予約の取消と `lease_epoch + 1`
  - `submit_request` / `submit_plan` / `pause_task` / `resume_task` / `abort_task` による状態更新
  - `run_step` / `approve_rerun` による `state: "reserved"` の追加
  - `request_complete` の6条件の読み取り検証
- `execute_gate3` の読み取り専用プリフライト：前提条件を通過した `execute_gate3` には、変更しない `scripts/stop_gate.py`（L45-L282）と同じ読み取り専用検査を、ディスクへ書き込まずに行う。検査対象は `templates/check.schema.json`、必須の `task-plan.yml`、`runs/<rid>/result.yml`、参照される全チェックファイルの `json.loads` によるパース、JEV `.jev.yml` のパースである。その後、合成した `gate3_latest.evidence_id` を `sim_st` に反映する。
- 途中中断点の判定：破損したチェック JSON（`json.JSONDecodeError`）や正本ストレージの破損などで、実際の消費が第 `k` 命令で例外中断する場合がある。例として `run_step`、破損チェック JSON を伴う `execute_gate3`、`abort_task` の順のバッチでは、実際の消費は `run_step` の予約をコミットした後に例外で止まり、`abort_task` に到達しない。シミュレーションも同じ中断点 `k` で打ち切り、その時点の `sim_st["reserved_attempts"]` に `state == "reserved"` が残っていれば `True` を返す。これにより、Worker が無いときは実際の消費に入る前に、何も変更せずに拒否できる。

#### 2.3.4 4つの実行モード別シーケンス

| モード | シーケンス | 成功時の終了 |
| --- | --- | --- |
| `handover --no-tick` | 引数を検証し、単一の `.pmo.lock` 内で §2.2 の非リンク検証、タスク初期化確認、重複検査（§2.3.2）を行ってから、`os.link` で掲示するだけで終える。`--adapter`・隔離ドライバ・Worker コマンド・旧 PM lease の一致検査はいずれも不要 | `0`（`"published_only"`） |
| 同期 `handover`（既定） | 上記の掲示に続けて、同じ `.pmo.lock` 内で `_process_inbox_locked` だけを実行する。`dispatch_reserved` は呼ばず、`--adapter` と Worker は不要。旧 PM の予約を `cancelled` にし、`lease_epoch + 1` を確定する。独立した `skill_leader` の予約は `reserved` のまま残す | `0`（`"accepted"`） |
| `submit --no-tick` | 現在の `status.yml` を基準に単発で受付検証する（下記） | `0`（`"published_only"`） |
| 同期 `submit`（既定）と `tick` | バッチの並び順で検証し、ロック内で `should_dispatch` を確定する（下記） | `0`（`"accepted"`） |

`submit --no-tick`（現在の `status.yml` を基準にした単発の受付検証）：

1. 静的検証（§2.3.1）と `_resolve_isolation_driver`（`al.load_adapter` を含む）を行う。
2. 単一の `.pmo.lock` 内で、§2.2 の非リンク確認と重複検査（§2.3.2）を行う。
3. 現在の `(req_doc, st_doc)` に対して単発の受付検証を行う。
   - `sender_role == "pm"` なら `_verify_pm_cmd_lease`（`scripts/pmo.py` L493-L504）を通す。
   - `submit_plan` なら、`aid` が登録済みで、`task-plan.yml` が存在し、`cv.validate_task_plan` に合格すること。
   - `run_step` / `approve_rerun` なら、`aid` が登録済みで、`task-plan.yml` と `sid` が存在し、候補予約が `cv.check_dispatch_allowed_from_contracts` に合格すること（`scripts/contract_validator.py` L522-L588 の共通5条件と L590-L624 の役割権限）。
4. 不合格なら `inbox/` には掲示せず、`inbox/rejected/` へ直接保管し、拒否イベントを記録して終了コード `1`（`"rejected"`）とする。合格なら `os.link` で掲示し、終了コード `0`（`"published_only"`）とする。
5. 掲示後に状態が変わった場合は、消費の直前（時点 b）と、実起動直前の `dispatch_reserved` 内の `check_dispatch_allowed_from_contracts`（時点 c、`scripts/pmo.py` L1027-L1040）で改めて検証される。

同期 `submit`（既定）と `tick`（バッチの並び順で検証し、ロック内で `should_dispatch` を確定する）：

1. ロックを取る前に、`_validate_dispatch_policy` と `eff_worker_cmd = _resolve_worker_cmd(args.worker_cmd)` を解決する。
2. 単一の `.pmo.lock` 内で §2.2 の非リンク確認を行い、`submit` の場合は重複検査も行う。
   - 同期 `submit` では、先に待機している `01-submit-plan.yml` などの状態遷移と連携できるように、バッチ消費前の古い `status.yml` に基づく単発拒否は行わない。
   - `eff_worker_cmd is None` の場合は `_batch_requires_worker_cmd_dryrun`（§2.3.3）を実行する。対象は、`submit` では仮想挿入済みのバッチ、`tick` では現在の `inbox/` のバッチである。
   - 結果が `True` なら、掲示・ファイル移動・イベント記録・`status.yml` 更新を1バイトも行わずに拒否する。`submit` は終了コード `2`（`"validation_error"`、`reason: "missing_worker_command_for_dispatch_submit"`）、`tick` は `ValueError("missing_worker_command_for_dispatch")` とする。
3. 問題がなければ（`submit` は `os.link` で掲示した後に）同じロック内で `_process_inbox_locked` を実行する。
   - 並び順に沿って、各時点の状態で lease・計画・共通5条件を検証する。不合格の命令は `inbox/rejected/` に保管し、拒否イベントを追記する。
   - ロックを解放する直前に、同じロック内の最終的な `st_doc` から `should_dispatch = any(r.get("state") == "reserved" for r in (st_doc.get("reserved_attempts") or {}).values())` を確定する。
4. ロック解放後は、ロック内で確定した `should_dispatch` が `True` の場合に限り、`dispatch_reserved(..., adapter_id=args.adapter, worker_cmd=eff_worker_cmd)` を呼ぶ。
   - `False` のときは `status.yml` を読み直さず、`dispatched: []` で終了する。そのため、ロック解放の直後に別プロセスが新しい予約を追加しても失敗しない。
   - 投入した命令自体はディスパッチを伴わなくても、待機中の予約が既にあり Worker が指定されていれば、既存の `pmo.sh submit` と同じく待機中の予約もディスパッチする。

#### 2.3.5 消費者 `_process_inbox_locked` の同一バッチ重複遮断とエラー隔離境界

- `seen_processed_ids` / `seen_rejected_ids` は、各命令の受理または拒否が確定した直後に、同じループの中ですぐ更新する。
- 次の正本ストレージ障害では、バッチ全体を例外で即時中断する。
  - タスク／`inbox` 階層のリンク化・リパースポイント化
  - `status.yml` / `task-request.yml` / `check.schema.json` の欠落・破損
  - `execute_gate3` 内での破損チェック JSON などの例外
- 次の個別命令の不正は、そのファイルだけを `inbox/rejected/` へ隔離し、後続の命令の処理を続ける。
  - 通常ファイルでない
  - UTF-8 / YAML の破損、重複キー、型の不正
  - `skill_leader` の lease 項目が `null` でない
  - `payload_ref` が `None` でなく、かつ規定値と一致しない。直接配置を使う既存テストとの互換は保つが、`request_complete` は常に `"<prefix>/judgment.yml"` を必須とする。
  - 未登録の `aid`、`missing_plan`、未知の `sid`

### 2.4 submit / handover 終了コードおよび JSON 出力契約（SSOT 正本）

- `_StructuredJsonArgumentParser` は `argv[0] in {"submit", "handover"}` のときだけ使う。既存6サブコマンドの引数解析と出力は変えない。
- 標準出力の JSON には、必ず次の8キーを含める：`ok`, `command_outcome`, `command_id`, `published_path`, `reason`, `warnings`, `lease_epoch`, `dispatched`。

| 終了コード | `command_outcome` | 発生条件 |
| --- | --- | --- |
| `0` | `"accepted"` | 同期 `submit` / 同期 `handover` で消費時に受理された（§2.3.4 参照） |
| `0` | `"published_only"` | `--no-tick` での掲示が完了した（§2.3.4 参照） |
| `1` | `"rejected"` | 単発の受付検証に不合格、または消費時に当該命令が拒否された（§2.3.4・§2.3.5 参照） |
| `1` | `"duplicate_ignored"` | 消費時に同じ `command_id` が処理済みとして無視された（§2.3.5 参照） |
| `1` | `"runtime_error"` | リンク・リパースポイントの検出、原子的掲示に対応しない FS、正本ストレージ障害（§2.2・§2.3.5 参照） |
| `2` | `"validation_error"` | 引数・静的契約の違反、タスク未初期化、不正アダプタ設定（YAML 構文破損を含む §3.2.1 の `ValueError` / `FileNotFoundError`）、Worker が無いのにディスパッチが必要（§2.2・§2.3.1・§2.3.4・§3.2.1 参照） |
| `3` | `"conflict_refused"` | 生産者側の重複拒否（§2.3.2 参照） |

### 2.5 互換ラッパー（scripts/pmo.sh / adapters/windows/pmo.ps1）の転送仕様と状態反映フロー

| ラッパー・サブコマンド | 必須 | 任意（既定値と転送先） | 自動付与 |
| --- | --- | --- | --- |
| `pmo.sh submit` | `--task-id`, `--command-file` | `--task-root`（既定 `"${REPO_ROOT}"`）、`--adapter`、`--isolation-driver`、`--worker-cmd`（省略時は `pmo.py` が `HARNESS_WORKER_CMD` を参照）、`--no-tick` | `--repo-root "${REPO_ROOT}"` を付けて `exec python3 "${SCRIPT_DIR}/pmo.py" submit ...` |
| `pmo.sh wait` | `--task-id` | `--task-root`（既定 `"${REPO_ROOT}"`）、`--session-id`（既定 `"session-001"`） | `--repo-root "${REPO_ROOT}"` |
| `pmo.sh handover` | `--task-id` | `--task-root`（既定 `"${REPO_ROOT}"`）、`--client`（既定 `"antigravity"`）、`--session-id`（既定 `"session-001"`）、`--lease-id`、`--no-tick` | `--repo-root "${REPO_ROOT}"` |
| `pmo.ps1 help`（引数なし時の既定） | なし | 余分なオプションは不可（指定されたら `exit 2`） | Python を起動せずに使い方を表示し、`exit 0` |
| `pmo.ps1 submit` | `-TaskId`, `-CommandFile` | `-TaskRoot`（既定 `$RepoRoot`）→ `--task-root`、`-Adapter` → `--adapter`、`-IsolationDriver` → `--isolation-driver`、`-WorkerCmd` → `--worker-cmd`、`-NoTick`（スイッチ）→ `--no-tick` | `--repo-root $RepoRoot` |
| `pmo.ps1 wait` | `-TaskId` | `-TaskRoot`（既定 `$RepoRoot`）→ `--task-root`、`-SessionId`（既定 `"session-001"`）→ `--session-id` | `--repo-root $RepoRoot` |
| `pmo.ps1 handover` | `-TaskId` | `-TaskRoot`（既定 `$RepoRoot`）→ `--task-root`、`-Client`（既定 `"antigravity"`）→ `--client`、`-SessionId`（既定 `"session-001"`）→ `--session-id`、`-LeaseId` → `--lease-id`、`-NoTick`（スイッチ）→ `--no-tick` | `--repo-root $RepoRoot` |
| `pmo.ps1 daemon` | なし | `-TaskRoot`（明示した場合だけ `--task-root`）、`-Adapter` → `--adapter`、`-IsolationDriver` → `--isolation-driver`、`-WorkerCmd` → `--worker-cmd`、`-PollInterval`（既定 `"2.0"`、`InvariantCulture` で正の浮動小数か検証）→ `--poll-interval`、`-Once`（スイッチ）→ `--once` | `--repo-root $RepoRoot` |

共通規則：

- `pmo.sh`・`pmo.ps1` ともに、次はすべて stderr への出力と `exit 2` に統一する。
  - 値の欠落、重複指定、そのサブコマンドに無い未知オプション
  - `pmo.ps1` での位置引数サブコマンドと `-Subcommand` の二重指定
  - 正の数でない `-PollInterval`
- `pmo.ps1` は名前付きの `param(...)` をやめて `$args` をトークン解析する。相対パスは `$PWD.ProviderPath` を基準に解決する。
- `pmo.ps1` は Python を `python`（WindowsApps のスタブを除外し、実際に起動できるか確認）、`py -3`、`py` の順に探す。見つからなければ `exit 2` とする。
- `pmo.ps1` は `$ErrorActionPreference = "Continue"` とし、`exit $LASTEXITCODE` で `pmo.py` の終了コードをそのまま返す。

```mermaid
%%{init: {"theme":"base","themeVariables":{"darkMode":false,"background":"#ffffff","primaryColor":"#e8f0fe","primaryTextColor":"#000000","primaryBorderColor":"#1f2933","secondaryColor":"#fff4cc","secondaryTextColor":"#000000","secondaryBorderColor":"#1f2933","tertiaryColor":"#eef1f4","tertiaryTextColor":"#000000","tertiaryBorderColor":"#1f2933","lineColor":"#1f2933","textColor":"#000000","mainBkg":"#e8f0fe","nodeBorder":"#1f2933","nodeTextColor":"#000000","clusterBkg":"#eef1f4","clusterBorder":"#1f2933","titleColor":"#000000","edgeLabelBackground":"#e8f0fe","noteBkgColor":"#fff8c4","noteTextColor":"#000000","noteBorderColor":"#1f2933","actorBkg":"#e8f0fe","actorBorder":"#1f2933","actorTextColor":"#000000","actorLineColor":"#1f2933","signalColor":"#1f2933","signalTextColor":"#000000","labelBoxBkgColor":"#e8f0fe","labelBoxBorderColor":"#1f2933","labelTextColor":"#000000","loopTextColor":"#000000","activationBkgColor":"#d0e0ff","activationBorderColor":"#1f2933","labelColor":"#000000","altBackground":"#eef1f4","classText":"#000000","sequenceNumberColor":"#ffffff"}}}%%
flowchart LR
  subgraph docframe[" "]
    SH["scripts/pmo.sh"]
    PS["adapters/windows/pmo.ps1"]
    PY["python3 scripts/pmo.py"]
    VAL["静的検証と非リンク検証"]
    LOCK["単一 .pmo.lock 内の掲示と消費"]
    ST["status.yml と events.jsonl"]
    DSP["dispatch_reserved"]
    SH -->|"引数転送"| PY
    PS -->|"引数転送"| PY
    PY -->|"submit または handover"| VAL
    VAL -->|"合格"| LOCK
    LOCK -->|"状態反映"| ST
    ST -->|"should_dispatch が真"| DSP
  end
  classDef default fill:#e8f0fe,stroke:#1f2933,color:#000000
  style docframe fill:#dde1e5,stroke:#9aa5b1,color:#000000
```

## 3. アダプタ doc_lint 拡張フックおよび汎用文書・Lint 検査の関門統合設計

### 3.1 アーキテクチャ方針と階層別終了コード（SSOT 正本）

- 登録済みの7ツールは一切変更しない（§1.2 参照）。
- 純 Python の文書衛生検査は読み取り専用で、外部プロセスを起動しない。
- Phase 1 では、`external_lint == "required"` のとき外部 Lint を起動せずに遮断する（`DOC_LINT_EXTERNAL_UNREGISTERED`、`new_tool_required`）。検査対象が0件の場合も同じ扱いとする。
- `extra_doc_checks` は `[]` に固定する。空でなければ `ValueError` とする。
- テスト用に、コードから注入する引数 `runner_fn` を設ける。CLI や環境変数からは注入できない。

| 階層 | pass | fail | error | 備考 |
| --- | --- | --- | --- | --- |
| `doc_lint_check.py` エンジン／単独 CLI | `0` | `1` | `2` | §3.3 の正規化結果 |
| 関門2 `run_bounded_step` | `0`（第6段階 pass） | `1`（第6段階 fail） | `1`（第6段階 error） | 起動前のポリシー不正は `3`。①〜⑤で不合格なら既存の優先分類で `1`（§3.4.1 参照） |
| 関門4 `.githooks/pre-commit` | `0` | `1` | `1` | §3.4.3 参照 |

```mermaid
%%{init: {"theme":"base","themeVariables":{"darkMode":false,"background":"#ffffff","primaryColor":"#e8f0fe","primaryTextColor":"#000000","primaryBorderColor":"#1f2933","secondaryColor":"#fff4cc","secondaryTextColor":"#000000","secondaryBorderColor":"#1f2933","tertiaryColor":"#eef1f4","tertiaryTextColor":"#000000","tertiaryBorderColor":"#1f2933","lineColor":"#1f2933","textColor":"#000000","mainBkg":"#e8f0fe","nodeBorder":"#1f2933","nodeTextColor":"#000000","clusterBkg":"#eef1f4","clusterBorder":"#1f2933","titleColor":"#000000","edgeLabelBackground":"#e8f0fe","noteBkgColor":"#fff8c4","noteTextColor":"#000000","noteBorderColor":"#1f2933","actorBkg":"#e8f0fe","actorBorder":"#1f2933","actorTextColor":"#000000","actorLineColor":"#1f2933","signalColor":"#1f2933","signalTextColor":"#000000","labelBoxBkgColor":"#e8f0fe","labelBoxBorderColor":"#1f2933","labelTextColor":"#000000","loopTextColor":"#000000","activationBkgColor":"#d0e0ff","activationBorderColor":"#1f2933","labelColor":"#000000","altBackground":"#eef1f4","classText":"#000000","sequenceNumberColor":"#ffffff"}}}%%
flowchart TD
  subgraph docframe[" "]
    AD["adapter_loader.py の doc_lint 政策解決"]
    ENG["doc_lint_check.py 正規化エンジン"]
    G2["関門2 boundary_runner.py 第6段階"]
    G3["関門3 stop_gate.py 無変更"]
    G4["関門4 .githooks/pre-commit"]
    AD -->|"pinned_doc_lint_policy"| G2
    AD -->|"policy_files_snapshot 基準の政策"| G4
    ENG -->|"0 1 2 判定"| G2
    ENG -->|"0 1 2 判定"| G4
    G2 -->|"scope_and_lint.check.json と result.yml"| G3
  end
  classDef default fill:#e8f0fe,stroke:#1f2933,color:#000000
  style docframe fill:#dde1e5,stroke:#9aa5b1,color:#000000
```

### 3.2 アダプタ doc_lint 設定・厳格ローダー・単一基準 effective_harness_rel 解決（SSOT 正本）

#### 3.2.1 scripts/adapter_loader.py の厳格検証・例外正規化・default 常時必須・スナップショット対応

- `_UniqueKeySafeLoader` で重複キーを拒否する。`UnicodeDecodeError` と `yaml.YAMLError` は、すべて `ValueError(f"{path_label}: invalid YAML: {exc}")` に変換する。
- 既存の選択優先順位（明示した `adapter_id`、`HARNESS_ADAPTER`、`config/adapter.yml`、`'default'` の順）は変えない。`load_adapter` は次の順に検証する。
  1. 選ばれた `adapters/<chosen>/adapter.yml` が存在するか（`FileNotFoundError`）、スキーマに合うか（`ValueError`）を検証する。既存の `tests/test_sol_static_review_fixes.py` L428-L452 と互換。
  2. `chosen != "default"` の場合も、基準となる `adapters/default/adapter.yml` の存在（`FileNotFoundError`）とスキーマ（`ValueError`）を、すべての入口で必ず検証する。
  3. `config/adapter.yml` も、参照するとき、関門2 で変更を検知したとき、関門4 でステージングされたときに厳格に検証する。
- マージ基底の不変規則：
  - `load_adapter` のマージ基底は常に `copy.deepcopy(DEFAULT_ADAPTER)`（`DEFAULT_RUNTIME` および `DEFAULT_DOC_LINT` を含む。`scripts/adapter_loader.py` L135-L141 準拠）とする。
  - `chosen != "default"` のとき、`adapters/default/adapter.yml` は上記2のベースライン整合としてのみ実在とスキーマを常時必須検証し、その設定値は他アダプタへ継承しない。
- `config/adapter.yml` の厳格スキーマ（違反はすべて `ValueError`）：
  - `_UniqueKeySafeLoader` で解析し、ルートは `dict` とする。
  - 許可キーは `{"schema_version", "active_adapter"}` のみとし、未知キーは拒否する。
  - `schema_version == "1.0"` を必須とする。
  - `active_adapter` は `None`、または非空白文字列（`isinstance(v, str) and bool(v.strip())`）とする。
- `policy_files_snapshot: Optional[Dict[str, bytes]] = None` に辞書が渡された場合（関門4 の実 Git コミット検査）は、作業ツリーやローカルの `HEAD` には戻らず、辞書の中だけを参照する。辞書のキーは常にハーネスルート相対 POSIX パス（`"config/adapter.yml"`, `"adapters/<id>/adapter.yml"`）とする。
- `DEFAULT_DOC_LINT` の定義：

```yaml
doc_lint:
  doc_rules_enabled: true
  external_lint: "off"
  lint_runner_path: null
  lint_runner_sha256: null
  markdownlint_config: null
  timeout_sec: 60
  formal_doc_prefixes: []
  task_ref_exempt_prefixes:
    - ".agents/"
    - "templates/"
    - "tests/fixtures/"
    - "docs/"
    - "skills/"
  extra_doc_checks: []
```

- 設定は上記マージ基底へ `copy.deepcopy` で深くマージする。次はすべて `ValueError` で拒否する。
  - トップレベル・`runtime`・`doc_lint` の未知キー
  - 不正な型（`bool` を整数として扱わない）、不正な Enum 値
  - 下表の `doc_lint` 全9キーの型・範囲制約違反

| キー | 型・範囲制約 | 既定値 |
| --- | --- | --- |
| `doc_rules_enabled` | `bool` | `true` |
| `external_lint` | `str` ∈ `{"off", "required"}` | `"off"` |
| `lint_runner_path` | `None` または非空白の相対パス `str`（絶対パスおよび `..` セグメント禁止） | `null` |
| `lint_runner_sha256` | `None` または `^sha256:[0-9a-f]{64}$` に一致する `str` | `null` |
| `markdownlint_config` | `None` または非空白の相対パス `str`（絶対パスおよび `..` セグメント禁止） | `null` |
| `timeout_sec` | `bool` を除く正整数 `int >= 1` | `60` |
| `formal_doc_prefixes` | `list[str]`（空要素・空白のみ・先頭 `/` の絶対パス・`..` セグメント・正規化後重複を禁止） | `[]` |
| `task_ref_exempt_prefixes` | `list[str]`（`formal_doc_prefixes` と同じ制約に加え、`formal_doc_prefixes` との正規化後完全一致重複も禁止） | 上記 YAML の5要素 |
| `extra_doc_checks` | `list`（Phase 1 は空リスト `[]` のみ許可。非空は `ValueError("doc_lint_unapproved_extra_check")`） | `[]` |

- `resolve_doc_lint_policy(harness_root, adapter_id=None, env=None, cli_overrides=None, *, policy_files_snapshot=None)`：
  - `HARNESS_EXTERNAL_LINT` は、未設定・空文字・`{"off", "required"}` のいずれかだけを許可し、それ以外は `ValueError` とする。
  - `required` から `off` への引き下げは `ValueError("doc_lint_policy_downgrade_denied")` とする。
  - 相対パスの設定は `harness_root` を基準に解決する。

#### 3.2.2 単一基準の root_kind・effective_harness_rel 確定規則

`resolve_effective_harness_rel(*, root_kind, adapter, actual_harness_rel=None)` を唯一の基準関数とする。文書分類（§3.2.3）と、関門2 第6段階のハーネス政策ファイル変更・削除検知（§3.4.1 の `h_rel` 抽出）の双方で、この関数が返す同一の `effective_harness_rel` を使用する。

1. `norm_hrel = posixpath.normpath(str(adapter["harness_rel"]).replace("\\", "/"))` を算出する。`norm_hrel` が空文字列、絶対パス、`..` で開始、または `..` セグメントを含む場合は `ValueError` で拒否する。
2. `root_kind == "harness"` の場合は `effective_harness_rel = "."` を返す。
3. `root_kind == "product"` の場合は次の順に判定する。
   - `norm_hrel == "."` なら `ValueError("adapter_harness_rel_mismatch_for_product_root")` で拒否する。
   - `actual_harness_rel is not None` かつ `norm_hrel != posixpath.normpath(actual_harness_rel)` なら `ValueError("adapter_harness_rel_mismatch")` で拒否する。
   - それ以外は単一の `effective_harness_rel = norm_hrel` を返す。

4入口における `root_kind` と `actual_harness_rel` の決定表：

| 入口 | `root_kind` の決定 | `actual_harness_rel` | 追加検証 |
| --- | --- | --- | --- |
| 関門2 `run_bounded_step` | `task-request.yml` の `target_repo_kind`（`scripts/boundary_runner.py` L636）が `"harness_submodule"` なら `"harness"`、`"product_root"` なら `"product"` | `"harness"` は `None`。`"product"` で (a) `repo_root` が `task_root` の子孫ディレクトリなら `repo_root.resolve().relative_to(task_root.resolve()).as_posix()`（実体一致を検証）、(b) `repo_root` が `task_root` の外にある別作業空間なら `None` | (b) の場合は Worker 起動前に、`task_root / effective_harness_rel` がリンクでもリパースポイントでもない通常ディレクトリ（§2.2 判定）として実在し、かつ `task_root / effective_harness_rel / "adapters/default/adapter.yml"` が通常ファイルとして実在することを必須検証する。満たさない場合は基準パス確定不能として起動前に `_reject_pre_launch(..., failure_cls="env_error")` で拒否する |
| 関門4 `main()`（実 Git コミット実行） | `target_git_root == repo_root` なら `"harness"`、`repo_root` が `target_git_root` の子孫なら `"product"` | `"harness"` は `None`、`"product"` は `repo_root.resolve().relative_to(target_git_root.resolve()).as_posix()` | 不一致は §3.4.3 の `gate4_adapter_harness_rel_mismatch` で拒否する |
| 関門4 `verify_gate4_commit`（`target_git_root is None` かつ `actual_harness_rel is None` で呼ばれる既存の合成単体試験：`tests/test_adapter_separation.py` L83-L121、`tests/test_step6_gates_jev_pm.py` L118-L126） | `norm_hrel == "."` なら `"harness"`、`norm_hrel != "."` なら `"product"` | `None`。明示引数で渡された場合はその値で一致検証する | 既存の仮想パス単体試験の互換を維持する |
| 単独 CLI（`doc_lint_check.py`） | `--root-kind {auto,harness,product}`。`auto` は `harness_root` が `target_root` の子孫なら `"product"`、同一なら `"harness"` | `"product"`（`auto` 解決時）は `harness_root.resolve().relative_to(target_root.resolve()).as_posix()` | 解決不能・不一致は終了コード `2` |

#### 3.2.3 文書分類（normalize_doc_policy_target と最長一致3分岐プレフィックス判定）

`normalize_doc_policy_target` は §3.2.2 の `effective_harness_rel` を用いて、対象パスを次の2領域へ分類し、適用するプレフィックス組を決定する。

1. ハーネス領域内の文書（`root_kind == "harness"` の全パス、または `root_kind == "product"` で `<effective_harness_rel>/...` 配下に位置するパス）：
   - `policy_rel` をハーネスルート相対の正規化 POSIX パスへ揃える。
   - ハーネス領域内で `{"README.md", "architecture.md"}` に完全一致するものは、`DOC_TASK_RECORD_REF_FORBIDDEN` の検査対象から除外する。
   - `adapter["harness_rel"] != "."`（親リポジトリ用アダプタ）の場合は、`root_kind == "harness"`（単独実行）と `root_kind == "product"`（親実行）の双方で、コア既定 `DEFAULT_DOC_LINT` のプレフィックス組を適用する。
   - `adapter["harness_rel"] == "."` かつ `root_kind == "harness"` の単独ハーネス用アダプタの場合に限り、当該 `adapter["doc_lint"]` を適用する。
   - これにより、同一の親リポジトリ用アダプタの下では、ハーネス内文書の判定結果が単独実行と親実行で100%一致する。
2. ハーネス外の親リポジトリ文書（`root_kind == "product"` かつ `<effective_harness_rel>/...` 外のパス）：
   - `policy_rel = rel_posix`（親ルート相対）とする。
   - 有効アダプタ `adapter["doc_lint"]` の `(formal_doc_prefixes, task_ref_exempt_prefixes)` を適用する。
3. 最長一致長 `(best_formal_len, best_exempt_len)` による3分岐判定：
   - `best_formal_len > 0` または `best_exempt_len > 0` のとき：`best_formal_len > best_exempt_len` なら検査対象、それ以下（同長を含む）なら除外する。
   - 両方 `0` かつ `formal_prefixes` が空リスト `[]` のとき：検査対象とする。
   - 両方 `0` かつ `formal_prefixes` が非空のとき：正式文書領域外のため除外する。

### 3.3 scripts/doc_lint_check.py の文書衛生検査および外部 Lint 正規化仕様

`scripts/doc_lint_check.py` は単独 CLI と Python エンジン API の2入口を持ち、両入口は同一の `report` 契約を返す。

単独 CLI の引数契約：

| 引数 | 必須／任意 | 既定値 | 内容 |
| --- | --- | --- | --- |
| `--files` | 必須（`nargs="+"`、1件以上） | なし | 対象パス。相対パスは CWD 基準で解決し、`target_root` 相対 POSIX パスへ変換する。未存在・I/O 障害は `DOC_LINT_READ_ERROR`、非通常ファイル／リンク／リパースポイント／`target_root` 外逸脱は `DOC_LINT_NON_REGULAR_FILE` とし、いずれも `status: "error"`・終了コード `2` |
| `--target-root` | 任意 | `Path.cwd()` | 検査対象の作業空間／リポジトリのルート |
| `--harness-root` | 任意 | `REPO_ROOT_DEFAULT`（`scripts/doc_lint_check.py` の親ディレクトリ） | ハーネスルート |
| `--adapter` | 任意 | `None` | 明示アダプタ ID |
| `--root-kind` | 任意 | `"auto"` | `{"auto", "harness", "product"}`（§3.2.2 参照） |
| `--external-lint` | 任意 | `None`（未指定） | `{"off", "required"}`。§3.2.1 の切り下げ禁止を適用する |

- 引数不正時は `DOC_LINT_CLI_ERROR`、政策解決エラー（`ValueError` / `FileNotFoundError`）時は `DOC_LINT_POLICY_INVALID` を記録し、いずれも標準出力へ下記 JSON（`status: "error"`, `failure_classification: "env_error"`）を出力して終了コード `2` を返す。

標準出力 JSON（およびエンジン返却 `report` 辞書）の最上位必須4キー契約：

- `status`：`"pass"`（終了コード `0`）、`"fail"`（終了コード `1`）、`"error"`（終了コード `2`）のいずれか。
- `failure_classification`：`status == "pass"` のときは `None`。それ以外は §3.3.2 の優先順で確定した [README.md](../README.md) L253 準拠の分類文字列。
- `metrics`：`{"duration_ms": int >= 0, "checked_files": int >= 0, "errors": int >= 0, "warnings": int >= 0}`。
- `findings`：`list[dict]`。各要素は `templates/check.schema.json` L52-L65 に完全準拠した `{"severity", "code", "message", "path", "line"}` とする。

Python エンジン呼出しシグネチャ（単独 CLI・関門2・関門4・ST 共通）：

```python
def run_doc_lint_engine(
    *,
    policy: Dict[str, Any],
    root_kind: str,
    adapter: Dict[str, Any],
    effective_harness_rel: str,
    target_root: Optional[pathlib.Path] = None,
    file_rels: Optional[Sequence[str]] = None,
    blobs: Optional[Mapping[str, bytes]] = None,
    runner_fn: Optional[Callable[..., Tuple[int, str, str]]] = None,
) -> Tuple[int, Dict[str, Any]]:
    ...
```

- `file_rels` 指定時は、`anchor_root=target_root` で §2.2 の `read_regular_file_bytes_nonblocking` を用いて読み取る。
- `blobs` 指定時は、ディスクアクセスなしでインメモリバイト列を検査する。
- `file_rels` と `blobs` の同時指定は `ValueError` とする。
- `runner_fn` は ST 単体試験専用の注入スタブであり、CLI・環境変数からは注入できない。
- 戻り値は `(rc, report)` とし、`rc` ∈ `{0, 1, 2}` は `report["status"]` の終了コードと一致する。

#### 3.3.1 純 Python 汎用文書衛生検査

- ファイル読取は §2.2 の `read_regular_file_bytes_nonblocking` を使用する。関門4 のインメモリ blob バイト列入力にも両対応する。
- 不正 UTF-8 は `DOC_LINT_INVALID_UTF8`（`severity: "error"`, `status: "fail"`, `failure_classification: "invalid_output"`）で遮断する。
- CommonMark コンテナ（引用 `>` 階層およびリスト継続インデント）対応のフェンス状態機械を用いる。
  - 開始：コンテナ接頭辞を除いた `inner` が、`0〜3` 個の空白＋同一記号（`` ` `` または `~`）`N >= 3` 個で始まる行とする。記号が `` ` `` のときは info string に `` ` `` を含まないこと。
  - 終了：同一コンテナ内で、`0〜3` 個の空白＋同一記号 `M >= N` 個＋空白・タブのみの行とする。4空白以上字下げされた行は終了フェンスではない。
  - コンテナ階層が終了した時点で、フェンスは自動的に閉じたものとみなす。
  - `mermaid` フェンス内の `%%` コメント行、`%%{init:...}%%` 指令行、空行は、ノード／矢印構文検査から除外する。
- 重大度と終了状態：
  - `severity: "error"` が1件以上なら `status: "fail"`（単独 CLI 終了 `1`）とする。
  - `error` が0件で `warning` / `info` のみなら `status: "pass"`（単独 CLI 終了 `0`）とし、`findings` と `metrics.warnings` に記録する。

| コード | 対象 | 厳密な検出規則 | 重大度（遮断有無） |
| --- | --- | --- | --- |
| `DOC_MERMAID_FILL_NO_DARK_COLOR` | `mermaid` フェンス内の `style` / `classDef` 行 | 括弧 `(...)` 外のカンマで属性を分割し、`fill:` を含む宣言で `color:` が省略されている、解釈不能な色指定である、または `#rgb` / `#rrggbb` / `rgb(r,g,b)` / 標準 CSS 色名から算出した WCAG 相対輝度 `L > 0.20`（明色文字）である場合に検出する | `error`（自動遮断） |
| `DOC_MERMAID_UNQUOTED_LABEL` | `flowchart` / `graph` フェンス内のノード定義行 | `style` / `classDef` / `class` / `linkStyle` / `click` / `direction` / `end` / 角括弧なし `subgraph` 指令行およびエッジラベルを除外する（角括弧付き `subgraph id["..."]` は検査対象）。全ノード形状（`[...]`, `(...)`, `{...}`, `([...])`, `[[...]]`, `((...))`, `{{...}}`, `[/.../]`, `[\...\]`）について、(a) ラベル外側が二重引用符 `"..."` で囲まれていない場合（単純 ASCII の `A[Simple]` を含む）、または (b) 引用内部から正規エスケープトークン `&#[0-9]+;\|&#[xX][0-9A-Fa-f]+;\|&[A-Za-z][A-Za-z0-9]*;\|#[0-9]+;\|#[A-Za-z][A-Za-z0-9]*;`（`#59;`, `#35;`, `#quot;`, `&amp;` 等）を先行除去した残りに、生の `;` または生の `#` が1文字でも残る場合に検出する | `error`（自動遮断） |
| `DOC_TASK_RECORD_REF_FORBIDDEN` | §3.2.3 で検査対象となった `.md`（フェンスおよび複数バッククォート対応インラインコードの外側） | リンク／参照定義（`#fragment`・`?query` を除去し、外部スキーム `http:` / `https:` / `mailto:` / `tel:` は除外）と地の文のパス表現に対し、`posixpath.dirname(policy_rel)` 起点の正規化と単体の正規化という2段階の語彙ドットセグメント正規化を行う。先頭の `../` 群を除いた結果が `(?:^\|/)\.agents/\.?tasks/HRN-[0-9]{8}-[0-9]{3}(?:/\|$)` に一致すれば検出する（`HRN-20261207-0010` やプレースホルダ `<task_id>` / `HRN-YYYYMMDD-NNN` は非該当） | `error`（自動遮断） |
| `DOC_MERMAID_DOTTED_ARROW_LABEL` | `flowchart` / `graph` フェンス内 | 点線矢印への直接ラベル結合（`-.` 〜 `.->` / `.-`）を検出する（C6 DR 補助） | `warning`（非遮断） |
| `DOC_MERMAID_SEQ_QUOTED_TEXT` | `sequenceDiagram` フェンス内 | `participant` / `actor` の `as "..."`、メッセージの `: "..."`、`Note ...: "..."` の外側二重引用符囲みを検出する | `warning`（非遮断） |
| `DOC_MERMAID_MISSING_STANDARD_INIT` | 全 `mermaid` フェンスの開始直後第1行 | フェンス本文が空の場合、または開始フェンス直後第1行（先頭空行を飛ばさない）の `rstrip()` が定数 `STANDARD_MERMAID_INIT`（§2.5・§3.1 の図第1行と同一文字列）と完全一致しない場合のすべてを検出する | `warning`（非遮断） |
| `DOC_MERMAID_MISSING_FRAME` | `flowchart` / `graph` / `sequenceDiagram` フェンス | `flowchart` / `graph` に `subgraph docframe[" "]` と `style docframe fill:#dde1e5` が欠落している場合、または `sequenceDiagram` に `rect rgb(221,225,229)` が欠落している場合に検出する（`state` / `class` / `gantt` は対象外） | `warning`（非遮断） |

#### 3.3.2 外部 Lint 出力検証・集約・サニタイズ後状態再計算

外部 Lint の出力はすべて `json.loads(..., object_pairs_hook=_reject_duplicate_json_keys)` で解析する。`FailureClass` への写像は [README.md](../README.md) L253 に準拠する。Phase 1 で `external_lint == "required"` の場合は外部 Lint を起動せず、対象0件を含めて `DOC_LINT_EXTERNAL_UNREGISTERED`（`severity: "error"`, `status: "error"`, `failure_classification: "new_tool_required"`）とする（§3.1 参照）。3つのバックエンドの判定は、すべて同一の4列表（条件・判定・コード・`FailureClass`）で定義する。

`.md`（標準 `markdownlint-cli2`）：出力 JSON は `list[dict]` とし、各要素に次の必須キー4種を要求する。

- `fileName`：空でない `str`
- `lineNumber`：`int >= 1` または `None`（`bool` は除外）
- `ruleNames`：空でない `list[str]`
- `ruleDescription`：空でない `str`

| 条件 | 判定 | コード | `FailureClass` |
| --- | --- | --- | --- |
| `rc == 0` かつ `len == 0` | `pass(0)` | なし | なし |
| `rc == 1` かつ `len >= 1` | `fail(1)` | `DOC_LINT_MD_FINDING`（`severity: "error"`） | `invalid_output` |
| `rc < 0` | `error(2)` | `DOC_LINT_TOOL_CRASHED` | `process_crash` |
| タイムアウト | `error(2)` | `DOC_LINT_TIMEOUT` | `timeout` |
| バイナリ不在 | `error(2)` | `DOC_LINT_TOOL_MISSING` | `tool_missing_restore` |
| `rc >= 2` | `error(2)` | `DOC_LINT_TOOL_ERROR` | `env_error` |
| 上記以外の不整合（`rc == 0` かつ `len >= 1`、`rc == 1` かつ `len == 0` を含む）・重複キー・スキーマ違反 | `error(2)` | `DOC_LINT_OUTPUT_INVALID` | `invalid_output` |

`.md`（承認済み `lint_runner_path`）：Phase 2 で登録された SHA-256 との一致を起動前に必須確認し、不一致なら起動せず `DOC_LINT_OUTPUT_INVALID`（`error(2)`, `invalid_output`）とする。標準出力は許可キー `{"status", "findings"}` のみを持つ `dict` とし、`status` は `{"pass", "fail", "error"}` のいずれか、`findings` は `templates/check.schema.json` L52-L65 に従う。

| 条件 | 判定 | コード | `FailureClass` |
| --- | --- | --- | --- |
| `rc == 0`、`status == "pass"`、`error` 重大度が `0` 件 | `pass(0)` | `findings` の各 `code` を保持（空ならなし） | なし |
| `rc == 1`、`status == "fail"`、`error` 重大度が `1` 件以上 | `fail(1)` | `findings` の各 `code` を保持 | `invalid_output` |
| `rc == 2`、`status == "error"` | `error(2)` | `findings` の `error` 要素を保持（0件なら `DOC_LINT_TOOL_ERROR` を付与） | `env_error` |
| `rc < 0` | `error(2)` | `DOC_LINT_TOOL_CRASHED` | `process_crash` |
| タイムアウト | `error(2)` | `DOC_LINT_TIMEOUT` | `timeout` |
| スクリプトまたは実行器不在 | `error(2)` | `DOC_LINT_TOOL_MISSING` | `tool_missing_restore` |
| `rc >= 3` | `error(2)` | `DOC_LINT_TOOL_ERROR` | `env_error` |
| SHA-256 不一致・上記以外の不整合（`rc == 2` で JSON 非出力や `status != "error"` 等を含む）・未知キー・重複キー・スキーマ違反 | `error(2)` | `DOC_LINT_OUTPUT_INVALID` | `invalid_output` |

`.sh`（`shellcheck -f json1`）：標準出力は `comments: list[dict]` を必須とする `dict` とし、各要素に次の必須キー5種を要求する。

- `file`：`str`
- `line`：`int >= 1`（`bool` は除外）
- `level`：`{"error", "warning", "info", "style"}` のいずれか
- `code`：`int`（`bool` は除外）
- `message`：`str`

`level` が `error` / `warning` のものは `severity: "error"`、`info` / `style` のものは `severity: "warning"` に写像する。

| 条件 | 判定 | コード | `FailureClass` |
| --- | --- | --- | --- |
| `rc == 0` かつ `len(comments) == 0` | `pass(0)` | なし | なし |
| `rc == 1`、`len(comments) >= 1`、写像後の `error` 重大度が `1` 件以上 | `fail(1)` | `DOC_LINT_SH_FINDING`（`message` に `SC<code>: <message>` を格納） | `invalid_output` |
| `rc == 1`、`len(comments) >= 1`、写像後が `warning` のみ（`info` / `style` のみ） | `pass(0)`（`metrics.warnings > 0`） | `DOC_LINT_SH_FINDING`（`severity: "warning"`） | なし |
| `rc < 0` | `error(2)` | `DOC_LINT_TOOL_CRASHED` | `process_crash` |
| タイムアウト | `error(2)` | `DOC_LINT_TIMEOUT` | `timeout` |
| バイナリ不在 | `error(2)` | `DOC_LINT_TOOL_MISSING` | `tool_missing_restore` |
| `rc >= 2` | `error(2)` | `DOC_LINT_TOOL_ERROR` | `env_error` |
| 上記以外の破損・不整合（`rc == 0` かつ `len >= 1`、`rc == 1` かつ `len == 0` を含む）・重複キー・スキーマ違反 | `error(2)` | `DOC_LINT_OUTPUT_INVALID` | `invalid_output` |

サニタイズ後の状態再計算：

1. 全 `findings` を `templates/check.schema.json`（L52-L65）で検証する。不正要素が1件でもあれば当該要素を `DOC_LINT_OUTPUT_INVALID` に置換し、置換が発生した時点で全体 `status = "error"`（rc=`2`）へ強制昇格し、`"invalid_output"` を分類候補に追加する。
2. `metrics.errors` と `metrics.warnings` を置換後の `findings` から再計数する。
3. 最終状態は `error(2) > fail(1) > pass(0)` の優先で確定する。
4. 最終 `FailureClass` は `timeout > process_crash > new_tool_required > tool_missing_restore > env_error > invalid_output` の優先で確定する。

### 3.4 関門2・関門3・関門4 接続仕様

#### 3.4.1 関門2（scripts/boundary_runner.py）

1. `adapter_id` 伝播と2つの失敗表面の明確な区別：
   - `run_bounded_step` と CLI（`--adapter`）に任意引数 `adapter_id: Optional[str] = None` を追加し、`pmo.py:dispatch_reserved`（L1062）から引き渡す。
   - PMO 経路（`tick` / `submit` / `daemon` / `dispatch_reserved`）：状態変更や `run_bounded_step` 呼出しの前に、`_validate_dispatch_policy`（または `submit --no-tick` の `_resolve_isolation_driver`）が `al.load_adapter` を呼ぶ。このため `adapter.yml` の欠落、YAML 構文破損、スキーマ違反は PMO 先行検証で即座に拒否される（`status.yml` 無変更、`run_bounded_step` 未到達、`result.yml` 未生成）。一方、`adapter.yml` が有効で、`HARNESS_EXTERNAL_LINT` 違反、`product_root` の `harness_rel` 不一致、またはハーネスディレクトリ不在がある場合は `run_bounded_step` へ到達し、`boundary_rejected` 証跡を生成する。
   - 直接呼出し経路（`boundary_runner.py` CLI / `run_bounded_step` 直接呼出し）：Worker 起動前（`_verify_pinned_tools` 直後、L720 付近）に §3.2 の規則で `(pinned_doc_lint_policy, root_kind, effective_harness_rel)` を1回だけ検証・固定する。`(ValueError, FileNotFoundError, OSError)` が発生した場合は Worker を起動せず、既存の `_reject_pre_launch(..., "pre_launch_policy_failed", failure_cls="env_error")`（L661-L713：戻り値 `3`, `worker_invocations: 0`, `run_status: "boundary_rejected"`, `exit_code: null`, `scope_violation_detected: true`, `scope_and_lint.status: "fail"`）で `result.yml` を記録して拒否する。
2. 既存 `_snapshot_tree`・5段階優先順位の保全とリンク／リパースポイント収集：
   - 既存の `_snapshot_tree`（L804, L871）と5段階失敗優先順位（① `scope_violation` > ② `timed_out` > ③ `exit_code != 0` > ④ `not handoff_valid` > ⑤ `handoff_claimed != "completed"`、L935-L975）を完全に保全する。
   - Worker 起動前後に §2.2 の `_is_symlink_or_reparse_point(os.lstat(p))` を用いて `before_links`・`after_links` を収集する。`.git` / `__pycache__` / `.pytest_cache` は除外する。リンク／リパースポイントのディレクトリは `os.walk` の `dirnames[:]` から除外して再帰追従せず、エントリ自体を記録する。脱出検査 `_find_escaping_symlinks` にも同様に適用する。
   - `handoff_rel`・`expected_runner_hashes`・`PROTECTED_TASK_REL_PREFIXES` に該当するリンク変更、または `step_scopes` 外のリンク変更は Stage ① の `violations` に追加する。
3. 第6段階 `stage6_candidates = sorted(set(artifact_changed) | set(in_scope_link_changed))` の検査：
   - ①〜⑤をすべて通過した場合にのみ実行する。
   - `root_kind == "product"` では、§3.2 で確定した同一の `<effective_harness_rel>/` 配下のパスのみをハーネス相対 `h_rel` に変換する。`root_kind == "harness"` では `h_rel = rel` とする。

| 対象 | 判定 |
| --- | --- |
| 必須アダプタ設定の削除（`h_rel in {"adapters/default/adapter.yml", f"adapters/{active_id}/adapter.yml"}`） | `DOC_LINT_ADAPTER_CONFIG_INVALID`（`fail`） |
| 範囲内の通常 `.md` / `.sh` の削除 | スキップする（検査対象外） |
| リンク／リパースポイントとして残存するもの（`rel in after_links`）、または通常ファイル以外として残存する `.md` / `.sh` / 政策ファイル | 開かずに `DOC_LINT_NON_REGULAR_FILE`（`error`） |
| 政策ファイル（`config/adapter.yml` および `^adapters/[^/]+/adapter\.yml$` に一致する `h_rel`）が通常ファイルとして変更された（`rel in after_snap`） | §2.2 の方法で読み、§3.2 で厳格に検証する。違反なら `DOC_LINT_ADAPTER_CONFIG_INVALID`（`fail`）。当該 run の文書検査には起動前に固定した `pinned_doc_lint_policy` を適用する |
| `.md` / `.sh` が通常ファイルとして作成・変更された | §2.2 の方法で読んで `doc_lint_check` を実行する。消失や I/O 障害は `DOC_LINT_READ_ERROR`（`error`）とする |
| 対象0件を含む全候補で `external_lint == "required"`（Phase 1） | 外部 Lint を起動せず `DOC_LINT_EXTERNAL_UNREGISTERED`（`error`, `new_tool_required`） |

関門2 の判定経路ごとの `result.yml` / `scope_and_lint` 写像：

| 判定経路 | `facts.exit_code` | `scope_violation_detected` | `scope_and_lint.status` | `facts.run_status` / `facts_verified` | `facts.failure_classification` | `run_bounded_step` 戻り値 |
| --- | --- | --- | --- | --- | --- | --- |
| 起動前拒否（政策不正・`harness_rel` 不一致・ハーネス不在を含む） | `null` | `true` | `"fail"` | `"boundary_rejected"` / `false` | `env_error`（既存の起動前拒否理由は既存分類） | `3` |
| ①〜⑤のいずれかで不合格 | Worker の終了コード（取得不能時は `null`） | ① 違反時のみ `true` | `"fail"` | `"failed"` または `"timed_out"` / `false` | 既存の優先分類（第6段階は未実行） | `1` |
| 第6段階 fail（engine rc=`1`） | `0` | `false` | `"fail"` | `"failed"` / `false` | `invalid_output` | `1` |
| 第6段階 error（engine rc=`2`、Phase 1 未登録外部 Lint・リンク／非通常ファイル残存・読取障害・サニタイズ昇格） | `0` | `false` | `"error"` | `"failed"` / `false` | §3.3.2 の優先分類（`new_tool_required` 等） | `1` |
| 第6段階 pass（engine rc=`0`） | `0` | `false` | `"pass"` | `"passed"` / `true` | `null` | `0` |

#### 3.4.2 関門3（scripts/stop_gate.py 完全無変更・4経路連動）

`scripts/stop_gate.py` は一切変更しない。関門2 の `scope_and_lint` 結果は、次の4経路で既存の関門3 判定へ連動する。

| 経路 | 発生条件 | 結果 |
| --- | --- | --- |
| A | PMO の `execute_gate3` で前提が一致しない（`scripts/pmo.py` L871-L875） | `gate3_precondition_mismatch` で拒否 |
| B | 直接起動時に結果集合が一致しない、または不完全（`scripts/stop_gate.py` L101-L104） | `RESULT_SET_HASH_MISMATCH_OR_INCOMPLETE` で短絡し `overall_status: "fail"` |
| C1 | 必須チェックが無い（L135-L138） | `MISSING_REQUIRED_CHECK`、`checks.lint = "fail"` |
| C2 | チェックファイルが無い（L139-L143） | `CHECK_FILE_MISSING`、`checks.lint = "fail"` |
| C3 | チェックが不正、または帰属が一致しない（L144-L151） | `CHECK_INVALID_OR_ATTRIBUTION_MISMATCH`、`checks.lint = "fail"` |
| D | 破損チェック JSON による例外中断 | `scripts/contract_validator.py` L888-L905 の `invalid_check_json` により完了を拒否 |

#### 3.4.3 関門4（.githooks/pre-commit）

1. Git 環境分離：`target_git_root` に対してはフックから継承した Git 環境変数をそのまま保持する。子サブモジュールの `repo_root` に対しては、`GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_OBJECT_DIRECTORY`, `GIT_ALTERNATE_OBJECT_DIRECTORIES`, `GIT_COMMON_DIR`, `GIT_PREFIX` の7変数を除去した `sub_git_env` を使用する。
2. ステージング列挙と未マージ検知は、次の2コマンドで行う（各タイムアウト10秒、フック環境保持）。
   - `ls-files --unmerged -z` の出力が非空なら未マージとする。
   - `diff --cached` は unborn `HEAD`（初コミット）では空ツリー比較として全追加を列挙する。`diff.ignoreSubmodules=all` が設定されていても、`160000` gitlink を欠落なく `staged_files` に列挙する。
   - 未マージ状態は、① `ls-files --unmerged -z` の出力が非空、② `diff --cached --raw -z` のステータスが `"U"` 開始（`status.startswith("U")`）、③ 項3の `ls-files --stage -z` で `stage != "0"`、のいずれかで検知する。
   - Git 障害（非0終了・タイムアウト・起動失敗）、未マージ、不正 UTF-8 はすべて fail-closed で exit `1` とする。

   ```bash
   git -C "<target_git_root>" ls-files --unmerged -z
   git -C "<target_git_root>" diff --cached --raw --no-abbrev -z --no-renames --ignore-submodules=none
   ```

3. `policy_files_snapshot` の構築（キー形式と `root_kind` 別構築規則）：
   - スナップショット辞書のキーは、すべてハーネスルート相対 POSIX パス（`"config/adapter.yml"`, `"adapters/<id>/adapter.yml"`）に統一する。
   - `root_kind == "harness"`（ハーネス単独コミット：`target_git_root == repo_root`）：
     - `target_git_root` 自身のインデックスに対して `git -C "<target_git_root>" ls-files --stage -z -- config/adapter.yml adapters`（フック環境保持）を実行し、`config/adapter.yml` および `^adapters/[^/]+/adapter\.yml$` に一致するエントリを抽出する。
     - `stage != "0"` または `mode not in {"100644", "100755"}` のエントリは `cat-file` を呼ばず、`gate4_adapter_config_invalid:<path>:non_regular_mode`（または未マージ）で拒否する。
     - 正規 blob のみを `git -C "<target_git_root>" cat-file blob <oid>` で読み取る。
   - `root_kind == "product"`（親リポジトリコミット：`h_prefix = f"{actual_harness_rel}/"`）：親インデックスに対して `git -C "<target_git_root>" ls-files --stage -z -- "<actual_harness_rel>"`（フック環境保持）を実行し、親インデックス上のハーネス追跡形態で分岐する。
     - 経路 B（サブモジュール gitlink）：完全一致パス `<actual_harness_rel>` に `mode == "160000"` かつ `stage == "0"` のエントリ `<sub_oid>` が存在する場合、`sub_git_env` を用いて `git -C "<repo_root>" ls-tree -r -z "<sub_oid>" -- config/adapter.yml adapters` を実行する。`<sub_oid>` が `<repo_root>` のオブジェクト庫に存在しない、または非0終了の場合は `gate4_git_index_query_failed:submodule_commit_missing:<sub_oid>` で fail-closed 拒否する。抽出した政策ファイルエントリのうち `type != "blob"` または `mode not in {"100644", "100755"}` のものは `cat-file` を呼ばず `gate4_adapter_config_invalid:<path>:non_regular_mode` で拒否し、正規 blob のみを `sub_git_env` 付きの `git -C "<repo_root>" cat-file blob <oid>` で読み取る。
     - 経路 A（親インデックス直接追跡）：`<h_prefix>` 配下に直接追跡エントリ群が存在する場合、`<h_prefix>` を除去したハーネス相対パスが政策ファイルに一致するエントリを抽出する。`stage == "0"` かつ `mode in {"100644", "100755"}` を強制し（違反は `cat-file` を呼ばずに拒否）、親リポジトリの `cat-file blob <oid>` で読み取る。
     - 非正規ハーネスエントリ遮断：完全一致パス `<actual_harness_rel>` 自体が `mode == "120000"`（シンボリックリンク）等の非 `160000` 単一エントリ、または `stage != "0"` である場合は、即座に fail-closed で拒否する。
     - 不在時非フォールバック：経路 B・経路 A のいずれも親インデックスに存在しない場合（gitlink 削除のステージング等）は、ローカル `<repo_root>` の `HEAD` や作業ツリーへフォールバックせず、`gate4_harness_not_in_parent_index` で拒否する。
   - `diff --cached` で追加・変更された非活性アダプタの YAML も個別に厳格検証する。`default` アダプタの常時必須検証と `effective_harness_rel` の一致は §3.2 を適用する。
4. 不変の `check_team_harness.py`（L193）には `target_git_root=str(effective_adapter.get("harness_rel") or ".")` を引き渡し、作業ツリー側の再選択を抑止する。
5. `staged_files` と `staged_blobs` を分離する。
   - `staged_files`：削除・`120000`・`160000` gitlink を含む全変更パスとし、`forbidden_product_prefixes` 検査に用いる。
   - `staged_blobs`：非削除かつモード `100644` / `100755` の `.md` / `.sh` のみとし、`doc_lint_check` に渡す。
   - `staged_blobs is None` かつ `policy_files_snapshot is None` で呼ばれる既存単体試験（`tests/test_adapter_separation.py` L83-L121、`tests/test_step6_gates_jev_pm.py` L118-L126）は、作業ツリー読取を行わず空の blob 集合で `doc_lint_check` を通す互換動作とする。

   ```python
   def verify_gate4_commit(
       repo_root,
       staged_files=None,
       *,
       approved_exceptions=None,
       verify_task_root=None,
       verify_task_id=None,
       adapter_id=None,
       target_git_root=None,
       staged_blobs=None,
       policy_files_snapshot=None,
       actual_harness_rel=None,
   ):
       ...
   ```

## 4. 最小変更一覧・不変境界・未決事項（T.B.D.）

### 4.1 変更対象ファイル一覧

変更対象は次の確定12ファイルのみとする。`.agents/rules/documents.md` は読み取り専用であり、変更対象に含めない。

| No. | ファイル | 区分 | 最小変更内容 |
| --- | --- | --- | --- |
| 1 | `scripts/pmo.py` | 変更 | `submit` / `handover` の追加、§2.2 共通関数の適用、`_process_inbox_locked` の分離、`_batch_requires_worker_cmd_dryrun`、`_StructuredJsonArgumentParser` |
| 2 | `scripts/pmo.sh` | 変更 | `submit` / `wait` / `handover` の薄い転送ラッパー化（§2.5 参照） |
| 3 | `adapters/windows/pmo.ps1` | 変更 | `$args` トークン解析、Python 探索、終了コード伝播（§2.5 参照） |
| 4 | `scripts/adapter_loader.py` | 変更 | 厳格ローダー、`doc_lint` 政策解決、`resolve_effective_harness_rel`（§3.2 参照） |
| 5 | `adapters/default/adapter.yml` | 変更 | `doc_lint` 既定ブロックの追加（§3.2.1 参照） |
| 6 | `scripts/doc_lint_check.py` | 新規 | 文書衛生検査、外部 Lint 正規化、`read_regular_file_bytes_nonblocking`（§2.2・§3.3 参照） |
| 7 | `scripts/boundary_runner.py` | 変更 | 起動前政策固定、リンク収集拡張、第6段階 `scope_and_lint` 統合（§3.4.1 参照） |
| 8 | `.githooks/pre-commit` | 変更 | ステージング列挙、`policy_files_snapshot`、`verify_gate4_commit` 拡張（§3.4.3 参照） |
| 9 | `docs/pmo-doc-lint-integration-design.md` | 新規 | 本書 |
| 10 | `docs/operation.md` | 変更 | `pmo.py submit` / `handover` の運用手順追記、および §5.3 `RG-CORE-04` 通過のための既存見出し・リスト・コードブロック前後の空行整形（`MD022` / `MD031` / `MD032`） |
| 11 | `docs/pm-protocol.md` | 変更 | PM の命令投入経路と終了コード契約（§2.4 参照）追記、および §5.3 `RG-CORE-04` 通過のための既存見出し・リスト・コードブロック前後の空行整形（`MD022` / `MD031` / `MD032`） |
| 12 | `tests/test_pmo_doc_lint_integration.py` | 新規 | §5.1 の ST 全11ケース |

### 4.2 非変更対象（不変境界）

変更しない対象は、§1.2 の非スコープ1〜5 および読み取り専用の `.agents/rules/documents.md` を正本とする。変更していないことの検証手順は §5.3 `RG-CORE-03` 参照。

### 4.3 未決事項（T.B.D.）および解消条件

| ID | 対象 | Phase 1 での扱い・待ち事項 | 解消条件 |
| --- | --- | --- | --- |
| `T.B.D.-01` | `external_lint == "required"` 時の外部 Lint 起動 | Phase 1 では起動せず `DOC_LINT_EXTERNAL_UNREGISTERED` で遮断する（§3.1 参照）。Phase 2 の外部 Lint ツール登録待ち | PM が `HRN-REQ-035` に基づく2段階承認の登録を完了すること |
| `T.B.D.-02` | `extra_doc_checks` | 非空指定は拒否し `[]` に固定する。追加検査の出力スキーマと SHA-256 契約の確定待ち | `HRN-REQ-035` に沿った出力スキーマと SHA-256 契約が確定し、PM が承認すること |
| `T.B.D.-03` | `stop_gate.py` 短絡時の個別表示 | 経路 B（§3.4.2 参照）では `overall_status: "fail"` のままとする | 個別表示が必要になった場合に限り、不変制約解除の承認を得て別タスクで行う |
| `T.B.D.-04` | `inbox/` へ直接置かれた `handover` の受理 | 単一 OS アカウントで共有する `inbox/` との互換を維持する（§2.3.1 参照） | マルチ主体へ拡張する場合に限り、OS 権限で分離したチャンネルと正本 `README.md` の改訂を別タスクで行う |
| `T.B.D.-05` | `render_board_dashboard.py` L664-L678 の省略形雛形 | `submit` では終了コード `2` で拒否する（§1.2 参照） | UI が完全な YAML を出力できるようにする対応を別の UI タスクで行う |

## 5. 検証計画（ST / SC / RG の段階分離）

ST の通過をもって、実環境 SC の通過とはみなさない（[harness-requirements.md](harness-requirements.md) L35-L36）。

### 5.1 ST（ローカル単体・Fixture 機械検証）

実行コマンド：

```bash
python3 -m unittest tests/test_pmo_doc_lint_integration.py
```

| ID | 検証内容（正例・負例・境界条件） | 合格基準 |
| --- | --- | --- |
| `ST-PMO-01` | CWD 基準相対 `--command-file`。POSIX の末端 FIFO／末端リンク／中間リンク。Windows の `st_file_attributes & FILE_ATTRIBUTE_REPARSE_POINT` を模擬したジャンクション。リンク化された `inbox` / `processed` / `rejected` への書込み。未初期化タスク、静的マトリクス違反、`submit` への `handover` 混入、未知オプション、YAML 構文破損 `--adapter` の掲示前拒否。`submit --no-tick`（現行 `status.yml` 基準の lease／共通5条件不充足）と `handover --no-tick`（旧 lease・アダプタ非依存）の対比 | 相対 `--command-file` は CWD 基準で解決される。FIFO／リンク／中間リンク／模擬ジャンクションは待機せず exit `2`。リンク化された `inbox` / `processed` / `rejected` は外部書込みゼロで exit `1` `"runtime_error"`。掲示前拒否はすべて JSON 8キー＋exit `2`。`submit --no-tick` は `rejected/` 保管＋exit `1`。`handover --no-tick` は `"published_only"` で exit `0` |
| `ST-PMO-02` | `os.link` 掲示（`.part` 非露出、同名競合、ハードリンク非対応 FS）と `_batch_requires_worker_cmd_dryrun` の全3分岐。(a) `00-fifo.yml`＋`01-broken.yml`＋`02-unknown-asg.yml`（未登録 `ASG-99` の `run_step`）＋`03-valid-pause.yml` で Worker なし `tick`。(b) `01-submit-plan.yml`（新 `plan_version`）待機中に同期 `submit` で `02-run-step.yml`（新 `plan_version`）を投入（Worker 指定あり／なし）、および `02-run-step.yml` 単独の `submit --no-tick`。(c) `run_step → execute_gate3（ディスク上のチェック JSON 破損） → abort_task` バッチで Worker なし `tick` / 同期 `submit` | `.part` は `inbox/` に露出しない。競合は exit `3`、ハードリンク非対応 FS は exit `1`。(a) 先頭3件を隔離し `03-valid-pause.yml` を消費する。(b) Worker 指定時は2件を順次受理・起動して exit `0`。Worker 欠落時はファイル隔離・イベント追記・`status.yml` 更新のいずれも行わず無変更で exit `2`。`submit --no-tick` は現行 `status.yml` 不一致で `rejected/` 保管＋exit `1`。(c) dry-run が `execute_gate3` の例外中断点で打ち切って残存予約を検出し、1件目の予約もコミットせず無変更で拒否する |
| `ST-PMO-03` | 生産者側重複、消費者側の同一バッチ内で別ファイル名・同一 `command_id`、移動先同名ファイルの有無 | 生産者重複は exit `3`。消費者側は2件目を即時遮断し元のファイル名で保管する。移動先に同名ファイルが既に存在する場合に限り `.dup-<utc_ts>-<hex8>.yml` で非上書き保管する |
| `ST-PMO-04` | 旧 PM 予約存在時の Worker なし同期 `handover`。ロック内で確定した `should_dispatch == False` と解放直後の後発予約の競合。待機予約あり非ディスパッチ同期 `submit`。`process_inbox` 公開戻り値。`HARNESS_WORKER_CMD` フォールバック | `handover` は `lease_epoch + 1`、旧 PM 予約は `cancelled`、独立した `skill_leader` 予約は `reserved` のまま、exit `0`。後発予約との競合でも exit `0`。非ディスパッチ同期 `submit` は既存ディスパッチ互換。`process_inbox` は `List[Dict]` を維持。`HARNESS_WORKER_CMD` が Worker 未指定時に使われる |
| `ST-PMO-05` | `scripts/pmo.sh` をリポジトリ外 CWD から実行する `wait` / `handover` / 相対 `--command-file` の `submit`（`HARNESS_WORKER_CMD` 含む）。引数の欠落・重複・未知 | 正例は `pmo.py` と同一の JSON・終了コードを転送する。欠落・重複・未知引数は `exit 2` |
| `ST-DOC-01` | CommonMark コンテナ／フェンス各境界。全7衛生コード：`rgb(0, 0, 0)` 対応、`A[Simple]`、`A["x #59; y #35; z #quot; &amp;"]`、`A["x; y"]`、`A["x # y"]`、C6 点線矢印、`STANDARD_MERMAID_INIT` の欠落・先頭空行・改変、`MISSING_FRAME`。不正 UTF-8。POSIX `dir_fd` 非追従読取（末端 FIFO／末端リンク／中間親リンク） | `rgb(0, 0, 0)` は非検出。`A[Simple]` は検出。`A["x #59; y #35; z #quot; &amp;"]` は合格。`A["x; y"]`・`A["x # y"]` は `error`。点線矢印は `warning` のみで exit `0`。init の欠落・先頭空行・改変と枠欠落は `warning`。不正 UTF-8 は `DOC_LINT_INVALID_UTF8`。FIFO／リンク／中間親リンクは `DOC_LINT_NON_REGULAR_FILE` で exit `2` |
| `ST-DOC-02` | `DOC_TASK_RECORD_REF_FORBIDDEN` の直接参照・中間 `..`・上位越境・参照定義・地の文パスと、`HRN-20261207-0010`・インラインコード・フェンス・プレースホルダ。同一親用アダプタ（`harness_rel != "."`）での `harness` / `product` 判定。`effective_harness_rel` 不一致。一時 `task_root` での `default` アダプタ | 前者はすべて `error` 検出、後者はすべて非検出。`harness` / `product` の判定結果が完全一致する。不一致は `ValueError` で拒否する。一時 `task_root` で `default` アダプタが動作する |
| `ST-LINT-01` | (a) Phase 1 `external_lint: "required"`（対象0件を含む）の外部無起動遮断と階層別終了コード。(b) 注入 `runner_fn` の全組合せ、重複 JSON キー、負終了コード、タイムアウト、`shellcheck` の `info` / `style` のみ、サニタイズ置換発生 | (a) 外部 Lint は起動されない。単独 CLI は exit `2`。関門2 は①〜⑤通過時のみ `scope_and_lint.status == "error"`・`new_tool_required`・rc=`1`、①〜⑤失敗時は既存優先分類を保持する。関門4 は exit `1`。(b) §3.3.2 の全写像表と優先順位に一致する。`info` / `style` のみは `pass(0)`。サニタイズ置換発生時は `"error"`（rc=`2`）へ強制昇格する |
| `ST-ADP-01` | 構文破損 YAML・不正 UTF-8。既存 `bad_rt` / `bad_enum` 単体試験。他アダプタ明示選択時の `adapters/default/adapter.yml` 欠落・破損。`policy_files_snapshot` 指定時の作業ツリー非参照。返却値の `deepcopy`。非空 `extra_doc_checks`。`HARNESS_EXTERNAL_LINT` と切り下げ。`doc_rules_enabled: false` | 構文破損・不正 UTF-8 は `ValueError` に正規化される。既存単体試験は無修正で通過する。`default` の欠落・破損は全入口で拒否される。スナップショットからフォールバックしない。返却値の変更が内部状態に波及しない。非空 `extra_doc_checks` と切り下げは拒否される。`doc_rules_enabled: false` で衛生検査が無効化される |
| `ST-G23-01` | 関門2 の2失敗表面（PMO 状態無変更拒否と直接呼出し `_reject_pre_launch`）。別作業空間 `product_root` での `effective_harness_rel` 統一（文書分類と `<effective_harness_rel>/adapters/*/adapter.yml` 変更・削除検知の一致）とハーネス不在 `product_root`。一時 `task_root` での通常 `.md` 作成と範囲内通常 `.md` 削除。`stage6_candidates` へのリンク／リパースポイント差分統合（範囲内新規 `.md` リンク等と範囲外リンク）。無変更 `stop_gate.py` の経路 A・B・C（C1〜C3）・D | PMO 経路は `status.yml` 無変更で拒否される。直接呼出しは rc=`3`, `boundary_rejected`, `env_error`。文書分類と変更・削除検知が同一の `effective_harness_rel` を用い、ハーネス不在は起動前に `env_error` で拒否される。通常 `.md` 作成・削除は `passed`（rc=`0`）。範囲内リンクは `DOC_LINT_NON_REGULAR_FILE`（`status: "error"`, rc=`1`）、範囲外リンクは Stage ① `scope_violation` で拒否される。§3.4.2 の全経路が期待結果になる |
| `ST-G4-01` | 初コミット unborn `HEAD`。インデックス `required`＋作業ツリー未ステージング `off`、およびその逆方向。`GIT_DIR` / `GIT_INDEX_FILE` 設定下の `sub_git_env` 子ツリー読取。経路 A・B 双方での `120000` 政策ファイル。他アダプタ指定中の `adapters/default/adapter.yml` 削除。gitlink 欠落。`harness_rel` 不一致。`diff.ignoreSubmodules=all` 設定下で保護プレフィックス配下にステージングされた `160000` gitlink。Git 障害。既存 `verify_gate4_commit` 仮想パス | unborn `HEAD` で全追加を列挙する。インデックス `required` は拒否され、逆方向は `check_team_harness` を含めて通過する。子ツリーを正しく読む。`120000` 政策ファイルと `default` 削除は拒否される。gitlink 欠落は `gate4_harness_not_in_parent_index`、`harness_rel` 不一致は `gate4_adapter_harness_rel_mismatch`。保護 gitlink は `--ignore-submodules=none` により `staged_files` に列挙され `gate4_forbidden_product_path_staged` で拒否される。Git 障害は fail-closed で exit `1`。既存仮想パス試験は無修正で通過する |

### 5.2 SC（実プラットフォーム・実環境統合シナリオ検証）

| ID | 環境 | 検証内容 | 合格基準 |
| --- | --- | --- | --- |
| `SC-WIN-01` | 実 Windows PowerShell | `pmo.ps1 help`。位置形式と `-Subcommand` 形式の両方。二重指定、不正サブコマンド、値欠落、重複、非正数 `-PollInterval abc`。重複衝突。`-Adapter windows` 付きの `submit`（`-NoTick`・`HARNESS_WORKER_CMD` 含む）／`wait`／`handover`／`daemon -Once`。`New-Item -ItemType Junction` によるディレクトリジャンクション負例2件：① ジャンクション化された `inbox` への `submit` / `handover`、② ジャンクション親ディレクトリ配下の `-CommandFile` | 引数異常はすべて `exit 2`。重複衝突は `exit 3`。正例は §2.4 の JSON・終了コード契約に一致する。① は外部書込みゼロで exit `1` `"runtime_error"`。② は exit `2` `"validation_error"` |
| `SC-VM-01` | 実 Linux VM | 隔離一時タスクで `pmo.py daemon` を稼働させた状態で、`pmo.py handover` と `pmo.sh handover`（旧 PM 予約あり・Worker 指定なし）を実行し、続けて `wait` を実行する | `lease_epoch + 1`、旧予約 `cancelled`、`wait` で `handover_completed` イベントを取得できる |
| `SC-GIT-01` | 実 Linux VM（親 Git リポジトリ＋実 Git サブモジュールの隔離一時クローン） | ① 親クローンで `git -C "<parent>" config core.hooksPath "<sub_rel>/.githooks"` を設定し、親の `git commit` が当該フックを実起動する構成とする。② サブモジュール `<sub_oid>` に、`harness_rel: "<sub_rel>"` と `forbidden_product_prefixes: ["locked_dir/"]` を持つテスト用親アダプタ `parent_fixture` をコミットし、`HARNESS_ADAPTER=parent_fixture` で親 `git commit`（`--only` 含む）を実行する。③ 陰性ケースとして staged 文書違反、`locked_dir/` 変更、`diff.ignoreSubmodules=all` 下の保護 gitlink 変更、`HARNESS_ADAPTER=default` での `harness_rel` 不一致を実行する | 陽性ケースは標準出力に `"gate": "gate4_pre_commit", "ok": true` を含み exit `0`。陰性ケースは単なる Git 失敗ではなく、標準エラー JSON の `reasons` に各指定コード（`gate4_doc_lint_failed:...`, `gate4_forbidden_product_path_staged:...`, `gate4_adapter_harness_rel_mismatch`）が出力され exit `1` |
| `SC-ADP-01` | 実 Linux VM | `default` アダプタと、`external_lint: "required"` を持つ隔離テストアダプタとで、単独 CLI・関門2・関門4 を実行する | `default` は全入口で通過する。テストアダプタでは外部 Lint を起動せず、単独 CLI は exit `2`、関門2（①〜⑤通過ケース）は `scope_and_lint.status == "error"`・`DOC_LINT_EXTERNAL_UNREGISTERED`・`new_tool_required`・exit `1`、関門4 は exit `1` |

### 5.3 RG（回帰・承認基準線・C10 中立性検証 — SSOT 正本）

| ID | 検証内容 | 合格基準 |
| --- | --- | --- |
| `RG-CORE-01` | `python3 -m unittest discover -s tests` | 既存全スイートと新規 `test_pmo_doc_lint_integration.py` が全件 PASS、exit `0` |
| `RG-CORE-02` | `python3 scripts/check_team_harness.py --selftest`、`python3 scripts/harness.py tool list`、`bash scripts/verify_on_vm.sh` | `--selftest` は `status: "pass"`。`tool list` は登録7ツール数で、全7件のマニフェストと実ファイルの SHA-256 が一致。`verify_on_vm.sh` は `FAIL=0` |
| `RG-CORE-03` | 承認基準コミットからの不変境界（§4.2 参照）の無変更を、HEAD・インデックス・作業ツリー・未追跡の4系統に分離して検証する | 下記参照 |
| `RG-CORE-04` | 文書・シェル Lint 検査、C10 コア内容中立性・上位規定非依存検査 | 下記参照 |

`RG-CORE-03`：先に `git rev-parse --verify "${BASE}^{commit}"` が終了コード `0` で有効なコミット OID 1行を出力することを確認する。続く4コマンド（HEAD、インデックス、作業ツリー、未追跡の順）は、すべて終了コード `0` かつ標準出力 `0` 行であること。

```bash
BASE="<APPROVED_BASE_COMMIT>"
git rev-parse --verify "${BASE}^{commit}"
P=(scripts/check_team_harness.py scripts/contract_validator.py scripts/plan_check.py scripts/result_facts.py scripts/direction_facts.py scripts/trace_check.py scripts/status_report.py tools/manifests/ scripts/stop_gate.py README.md scripts/render_board_dashboard.py templates/ .agents/rules/documents.md adapters/ ':(exclude)adapters/default/adapter.yml' ':(exclude)adapters/windows/pmo.ps1')
git diff --name-only "$BASE" HEAD -- "${P[@]}"
git diff --cached --name-only "$BASE" -- "${P[@]}"
git diff --name-only -- "${P[@]}"
git ls-files --others -- tools/manifests/ templates/ adapters/ ':(exclude)adapters/default/adapter.yml' ':(exclude)adapters/windows/pmo.ps1' ':(glob,exclude)adapters/**/__pycache__/**'
```

`RG-CORE-04`：

1. 文書・シェル Lint 検査：明示配列 `L_TARGETS` に対し、`doc_lint_check.py` が exit `0`・`status == "pass"`・`errors == 0`・`warnings == 0` であること。承認済み外部ランナーが存在する場合に限り追加実行し、exit `0`・`0 issues` であること。

   ```bash
   L_TARGETS=(docs/pmo-doc-lint-integration-design.md docs/operation.md docs/pm-protocol.md scripts/pmo.sh)
   python3 scripts/doc_lint_check.py --files "${L_TARGETS[@]}"
   if [[ -f ../tools/build-lint/lint_runner.py ]]; then python3 ../tools/build-lint/lint_runner.py "${L_TARGETS[@]}"; fi
   ```

2. C10 コア内容中立性・上位規定非依存検査：`git commit` 前でも全対象を検査できるよう、`git diff --diff-filter=A` ではなく §4.1 の明示配列 `NEW_FILES` と `MOD_FILES` を使用する。
   - `NEW_FILES`：実在する各ファイルの全文を検査する。
   - `MOD_FILES`：`git diff -U0 "$BASE" -- "${MOD_FILES[@]}"` および `git diff --cached -U0 "$BASE" -- "${MOD_FILES[@]}"` の新規追加行 `^+[^+]` のみを検査し、基準コミット以前の既存行と分離する。
   - 禁止語は、`adapters/*/adapter.yml` のうち `product_repo_name` が `None` でない全プロジェクトアダプタの実在キーから動的抽出する。抽出対象は `adapters/<adapter_id>`、`adapter_id`、`product_repo_name` / `display_name` / `long_running_build_hints` 内の非汎用英数字トークン（3文字以上、`{"devenv", "platform", "project", "common", "harness", "adapter", "tools"}` を除外）、`post_build_checks` のスクリプトベースネームとする。
   - `docs/*.md` の Markdown リンク `\[[^\]]*\]\((\.\./[^)#?\s]+)\)` のうち、承認済み4パス（`../README.md`, `../architecture.md`, `../.agents/rules/documents.md`, `../tools/build-lint/lint_runner.py`）以外の上位参照を検出する。
   - 任意の `HARNESS_C10_EXTRA_FORBIDDEN_RE` が設定されていれば追加適用する。
   - 合格基準は `c10_hits=0` の出力かつ exit `0` とする。

   ```bash
   BASE="<APPROVED_BASE_COMMIT>"
   git rev-parse --verify "${BASE}^{commit}" >/dev/null
   NEW_FILES=(docs/pmo-doc-lint-integration-design.md scripts/doc_lint_check.py tests/test_pmo_doc_lint_integration.py)
   MOD_FILES=(scripts/pmo.py scripts/pmo.sh adapters/windows/pmo.ps1 scripts/adapter_loader.py adapters/default/adapter.yml scripts/boundary_runner.py .githooks/pre-commit docs/operation.md docs/pm-protocol.md)
   BASE="$BASE" python3 - "${NEW_FILES[@]}" -- "${MOD_FILES[@]}" <<'PY'
   import os
   import re
   import subprocess
   import sys
   from pathlib import Path

   import yaml

   base = os.environ["BASE"]
   argv = sys.argv[1:]
   sep = argv.index("--")
   new_files, mod_files = argv[:sep], argv[sep + 1:]

   generic = {"devenv", "platform", "project", "common", "harness", "adapter", "tools"}
   terms = set()
   for cfg in sorted(Path("adapters").glob("*/adapter.yml")):
       doc = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
       if doc.get("product_repo_name") is None:
           continue
       adapter_id = str(doc.get("adapter_id") or cfg.parent.name)
       terms.update({f"adapters/{adapter_id}", f"adapters/{cfg.parent.name}", adapter_id})
       sources = [doc.get("product_repo_name"), doc.get("display_name")]
       sources += list(doc.get("long_running_build_hints") or [])
       for src in sources:
           for tok in re.findall(r"[A-Za-z0-9]+", str(src or "")):
               if len(tok) >= 3 and tok.lower() not in generic:
                   terms.add(tok)
       for chk in doc.get("post_build_checks") or []:
           name = Path(str(chk)).name
           if name:
               terms.add(name)

   pats = [re.compile(re.escape(t), re.IGNORECASE) for t in sorted(terms)]
   extra = os.environ.get("HARNESS_C10_EXTRA_FORBIDDEN_RE")
   if extra:
       pats.append(re.compile(extra))
   link_re = re.compile(r"\[[^\]]*\]\((\.\./[^)#?\s]+)\)")
   approved = {
       "../README.md",
       "../architecture.md",
       "../.agents/rules/documents.md",
       "../tools/build-lint/lint_runner.py",
   }

   lines = []
   for p in new_files:
       if Path(p).is_file():
           text = Path(p).read_bytes().decode("utf-8", "replace")
           lines += [(p, n, s) for n, s in enumerate(text.splitlines(), 1)]
   for cached in (False, True):
       cmd = ["git", "diff"] + (["--cached"] if cached else []) + ["-U0", base, "--"] + mod_files
       out = subprocess.run(cmd, capture_output=True, check=True).stdout.decode("utf-8", "replace")
       cur = ""
       for s in out.splitlines():
           if s.startswith("+++ "):
               cur = s[6:] if s.startswith("+++ b/") else s[4:]
           elif re.match(r"^\+[^+]", s):
               lines.append((cur, 0, s[1:]))

   hits = 0
   for p, n, s in lines:
       for pat in pats:
           if pat.search(s):
               print(f"C10:{p}:{n}:{pat.pattern}")
               hits += 1
       if re.fullmatch(r"docs/[^/]+\.md", p):
           for m in link_re.finditer(s):
               if m.group(1) not in approved:
                   print(f"LINK:{p}:{n}:{m.group(1)}")
                   hits += 1
   print(f"c10_hits={hits}")
   sys.exit(1 if hits else 0)
   PY
   ```
