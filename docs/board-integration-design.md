# PMO デーモンハートビート・単一命令入口連携設計書（HRN-REQ-046 / HRN-REQ-041）

## 1. 目的・変更範囲・不変境界

### 1.1 目的と位置付け

本書は、追補要求仕様書 [`board-integration-requirements.md`](board-integration-requirements.md) の第1優先（Phase 1）コア要件の実装契約を定める単一正本（SSOT）である。対象は次の2要件とする。

- **`HRN-REQ-046`**: PMO デーモンの `pmo.pid` 出力、原子的に書き込む 10キーの `pmo-heartbeat.json`、`SIGTERM` / `SIGINT` による正常停止遷移、および4状態の生存判定
- **`HRN-REQ-041`**: `python3 scripts/pmo.py submit --dry-run` によるディスク無変更プレビュー、ならびに 8キー JSON と終了コード `0..3` を使う単一入口との整合

既存の PMO 単一入口と 8キー JSON の基本設計は、[`pmo-doc-lint-integration-design.md`](pmo-doc-lint-integration-design.md) §2 を継承する。本書では、そこからの追加差分のみを規定する。

### 1.2 変更対象ファイル一覧（正本）

| No. | 相対パス | 区分 | 変更内容 |
| --- | --- | --- | --- |
| 1 | `docs/board-integration-requirements.md` | 新規 | `HRN-REQ-041` 〜 `HRN-REQ-048` と `TC-HRN-041` 〜 `TC-HRN-048` を定める追補要求の正本 |
| 2 | `docs/harness-requirements.md` | 変更 | 末尾 §7 に、追補要求と設計書への相互参照（4行）を追加する。§6 既存リスト直前の欠落空行1行のみ補正する。`HRN-REQ-001` 〜 `HRN-REQ-039` は変更しない |
| 3 | `docs/board-integration-design.md` | 新規 | 本設計書 |
| 4 | `docs/pm-protocol.md` | 変更 | §2.1 終了コード表の終了コード `0` 行に、`--dry-run` 時の `"dry_run_ok"` を最小限追記する |
| 5 | `docs/operation.md` | 変更 | §1.1 に `--dry-run` オプションを1行追加し、末尾にデーモンハートビート運用への参照を最小限追記する |
| 6 | `scripts/pmo.py` | 変更 | §2 と §3 の仕様を実装する。§2 はデーモンの `pmo.pid`、`pmo-heartbeat.json`、シグナル終了、`evaluate_pmo_heartbeat` を扱う。§3 は `submit --dry-run` と単発受理可能性検査の拡張を扱う |
| 7 | `tests/test_pmo_heartbeat.py` | 新規 | §5.1 の単体回帰テストとサブプロセス統合回帰テスト（8ケース） |

### 1.3 不変境界と C10 中立性契約（正本）

| 区分 | 対象 | 扱い |
| --- | --- | --- |
| 外部状況板プラグイン | 別リポジトリまたはユーザー環境にあるプラグイン資産一式 | 変更禁止。§2.3、§2.5、§3.3 で確定したインターフェース契約を引き渡すのみとする |
| 次段階（`T.B.D.`）対象 | `HRN-REQ-042` 〜 `HRN-REQ-044` の3タブ用データファイル（`agenda.yml`、`git-status.yml`、`roster.yml`） | コードとスキーマは一切実装しない（[`board-integration-requirements.md`](board-integration-requirements.md) §3.2 参照） |
| ハーネスコア固定資産 | SHA-256 で固定された7ツール、`tools/manifests/*.manifest.yml`、`scripts/stop_gate.py`、`scripts/pmo.sh`、`scripts/render_board_dashboard.py`、その他の `scripts/` 配下スクリプト（`scripts/pmo.py` を除く） | 変更禁止 |
| ハーネスコア固定資産 | `.githooks/pre-commit`、`systemd/harness-*.service`、`systemd/harness-*.timer`、`templates/` | 変更禁止 |
| ハーネスコア固定資産 | `README.md`、`architecture.md`、`.agents/rules/documents.md`、`config/adapter.yml`（`active_adapter: default`） | 変更禁止 |
| アダプタ | `adapters/*`（`adapters/windows/pmo.ps1` を含むすべてのアダプタ） | 変更禁止 |
| 既存テストと上位資産 | 既存の `tests/test_*.py` 全ファイル、および親リポジトリ資産一式 | 変更・参照禁止 |
| C10 中立性 | 本書、追補要求、変更行 | 特定の製品名、ホスト名、個人パスを記載しない。例示には `<hostname>`、`<adapter_id>`、`<workspace_root>`、`<config_dir>`、`<task_id>` を使う |

## 2. PMO デーモン PID・原子的ハートビート仕様（HRN-REQ-046）

### 2.1 CLI オプションと出力先ディレクトリ解決規則

`scripts/pmo.py` の `daemon` サブパーサに、次の2オプションを追加する。

- `--heartbeat-dir <path>`（既定値 `None`）: PID とハートビートの出力先ディレクトリを明示指定する。
- `--no-heartbeat`（`action="store_true"`）: PID とハートビートの出力を無効化する。

起動前に次の引数検証を行い、不正な指定は拒否する（Fail-Closed）。

- `--heartbeat-dir` と `--no-heartbeat` を同時に指定した場合は、`ValueError("conflicting_heartbeat_options")` で拒否する。
- `--heartbeat-dir` に空文字または空白のみが渡された場合は、`ValueError("empty_heartbeat_dir")` で拒否する。
- `--poll-interval` が有限の正数でない場合（`not math.isfinite(poll_interval) or poll_interval <= 0`）は、`ValueError("invalid_poll_interval")` で拒否する。`NaN` / `Infinity` による不正 JSON の出力と、負数での sleep を防ぐための規則である。

出力先 `heartbeat_dir`（`Optional[pathlib.Path]`）は、次の優先順位で解決する。

| 優先 | 条件 | 解決値 |
| --- | --- | --- |
| 1 | `--no-heartbeat` が `True` | `None`（出力しない） |
| 2 | `--heartbeat-dir <path>` を指定済み | `pathlib.Path(<path>).expanduser()` |
| 3 | 環境変数 `HARNESS_CONFIG_DIR` が `.strip()` 後も非空 | `pathlib.Path(os.environ["HARNESS_CONFIG_DIR"].strip()).expanduser()` |
| 4 | 上記すべてが未指定で、常駐モード（`--once` が `False`） | `pathlib.Path.home() / ".config" / "ai-harness"` |
| 5 | 上記すべてが未指定で、単発モード（`--once` が `True`） | `None`（安全隔離規則） |

優先5の安全隔離規則は、既存の単体テスト（`tests/test_sol_static_review_fixes.py` など）が `--once` を呼び出したときに、実稼働中デーモンの `~/.config/ai-harness/pmo.pid` と `pmo-heartbeat.json` を上書きして汚染することを防ぐ。単発モードでハートビートを検証する場合は、`--heartbeat-dir` または `HARNESS_CONFIG_DIR` を明示指定する。

### 2.2 シンボリックリンク防御と原子的書込み契約

`<heartbeat_dir>` の直下に、次の2ファイルを配置する。

- `pmo.pid`: `f"{os.getpid()}\n"`（UTF-8、改行 LF）
- `pmo-heartbeat.json`: UTF-8、改行 LF の整形 JSON（`json.dumps(..., indent=2, ensure_ascii=False, allow_nan=False) + "\n"`）

シンボリックリンクとリパースポイントは、次のように拒否する。

- ディレクトリ作成の前後に、`os.lstat` で次の対象を検査する。
  - `<heartbeat_dir>`
  - その既存の親経路（実体解決前の末端を含む）
  - 既存の `pmo.pid` と `pmo-heartbeat.json`
- 次のいずれかに該当した場合は、`PmoSymlinkError("symlinked_heartbeat_path_forbidden")` を送出し、書込みも削除も一切行わない。
  - `dlc._is_symlink_or_reparse_point(st)` が真である。
  - `<heartbeat_dir>` が通常ディレクトリでない。
  - 出力ファイルが通常ファイルでない。

読み手が書込み途中のファイルを読む Torn Read を防ぐため、出力は次の手順で原子的に置換する。

1. 同じディレクトリ内に、一時ファイル `.<filename>.tmp.<pid>.<uuid8>` を作成する。
2. 一時ファイルに UTF-8 で書き込み、`flush()` と `os.fsync(fd)` を実行する。
3. `os.replace(tmp, target)` で置換する。Windows SMB での読取競合に備え、`PermissionError` 発生時は10ms 間隔で最大10回まで再試行する。
4. ベストエフォートで親ディレクトリを `fsync` する。
5. 一時ファイルの `open`・書込み・`flush()`・`os.fsync(fd)` から `os.replace(tmp, target)` の完了までの全区間を、置換完了フラグ `replaced` で管理する単一の `try / finally` で囲む。置換完了前に `ENOSPC` や `PermissionError` などのいかなる例外が発生しても、`finally` で残った `tmp` を `unlink(missing_ok=True)` で確実に削除し、孤立した一時ファイルを残さない。

### 2.3 pmo-heartbeat.json 10キー固定スキーマと集計規則（正本）

`pmo-heartbeat.json` は、次の10キーを過不足なく持つ。

| No. | キー | JSON 型 | 制約 | 値の意味と算出規則 |
| --- | --- | --- | --- | --- |
| 1 | `schema_version` | `string` | 固定値 `"1.0"` | スキーマ版数 |
| 2 | `pid` | `integer` | `bool` を除く `>= 1` の整数 | `os.getpid()` |
| 3 | `host` | `string` | 非空 | 実行時に `socket.gethostname().strip() or "unknown"` で解決する。ハードコード禁止 |
| 4 | `adapter` | `string` | 非空、`null` 禁止 | `adapter_loader.resolve_adapter_id(repo_r, adapter_id=args.adapter)` で解決する。`--adapter` を省略した場合も、環境変数 `HARNESS_ADAPTER` または `config/adapter.yml` から確定させる |
| 5 | `state` | `string` | `"running"` または `"stopped"` | デーモンの稼働状態 |
| 6 | `started_at_utc` | `string` | `YYYY-MM-DDTHH:MM:SSZ` | 起動時に1回だけ確定する。停止時の最終出力でも同じ値を維持する |
| 7 | `last_tick_utc` | `string` | `YYYY-MM-DDTHH:MM:SSZ` | 出力時点の UTC 時刻。起動直後、各 tick 完了直後、正常停止時に更新する |
| 8 | `tick_interval_sec` | `number` | 有限かつ `> 0` | `args.poll_interval` |
| 9 | `pending_inbox_count` | `integer` | `>= 0` | 有効タスクの各 `inbox/` 直下にある正規ファイル `*.yml` の合計件数 |
| 10 | `active_task_ids` | `array[string]` | 昇順ソート | 有効タスクのうち、`task_status` が非終端状態であるタスクID |

`pending_inbox_count` と `active_task_ids` の集計規則は次のとおりとする。

- **有効タスク**: `task_r / ".agents" / ".tasks"` 配下で初期化済みのタスクディレクトリ。symlink でないディレクトリで、かつ正規ファイルの `status.yml` を持つものに限る。
- **`pending_inbox_count`**: 有効タスクごとに、symlink でない `inbox/` ディレクトリの直下にある正規ファイル `*.yml` を数え、合計する。`processed/`・`rejected/` サブディレクトリ内のファイルと symlink は数えない。
- **`active_task_ids`**: `task_status` が `"completed"` でも `"aborted"` でもないタスク、すなわち `"draft"`、`"queued"`、`"running"`、`"waiting_human"`、`"paused_budget"`、`"paused_improvement"` のいずれかであるタスクを対象とする。
- **読取失敗時**: 個別タスクの `status.yml` が読み取れない、または破損している場合は、集計関数内で当該タスクのみをスキップする。ハートビート出力や正常停止処理をクラッシュさせてはならない。

`pmo-heartbeat.json` の出力例を次に示す。

```json
{
  "schema_version": "1.0",
  "pid": 12345,
  "host": "<hostname>",
  "adapter": "<adapter_id>",
  "state": "running",
  "started_at_utc": "2025-01-01T00:00:00Z",
  "last_tick_utc": "2025-01-01T00:05:00Z",
  "tick_interval_sec": 30.0,
  "pending_inbox_count": 2,
  "active_task_ids": ["HRN-YYYYMMDD-001"]
}
```

### 2.4 デーモンライフサイクルと SIGTERM / SIGINT 正常停止契約

デーモンは、次の4フェーズで動作する。

1. **起動前検証**: `poll_interval`、隔離ドライバ、`eff_worker_cmd`、有効アダプタID、`heartbeat_dir` が symlink でないことを検証する。`eff_worker_cmd` が欠落している場合は、ファイルを作成しないまま `ValueError("missing_worker_command_for_daemon")` を送出する。
2. **起動記録とシグナル登録**:
   - `stop_event = threading.Event()` を用意する。
   - `threading.current_thread() is threading.main_thread()` が真である場合に限り、`SIGINT` と `SIGTERM`（`hasattr(signal, "SIGTERM")` が真の場合）に、`stop_event.set()` を実行するハンドラを登録する。登録した場合は、`finally` で元のハンドラを必ず復元する。非メインスレッドから呼び出された場合は登録を行わず、`signal.signal` による `ValueError` を誘発させない。
   - `heartbeat_dir` が有効な場合は、`pmo.pid` と初回の `pmo-heartbeat.json`（`state: "running"`）を、§2.2 の手順で原子的に書き込む。
3. **周期 Tick と割り込み可能な待機**:
   - 各ループで、初期化済みタスク群に対して `process_inbox` → `dispatch_reserved` を実行する。初回のループのみ、その前に `recover_task` を実行する。
   - 個別タスクの処理中に `stop_event` がセットされても、実行中の1タスク分の原子ロック処理は中断しない。完了させてから、ループ境界で抜ける。
   - ループの末尾で、最新メトリクスを反映した `pmo-heartbeat.json`（`state: "running"`）を原子的に更新する。
   - `--once` の場合は正常停止フェーズへ進む。常駐モードでは `stop_event.wait(timeout=args.poll_interval)` で待機する。シグナルを受信すると、待機は即時に解除される。
4. **正常停止と異常終了の厳格分離**:
   - **正常停止**: `SIGTERM`、`SIGINT`、`KeyboardInterrupt`、または `--once` の完了による停止を指す。次の処理を正常停止時に限り行う。
     - 最新メトリクスと現在時刻の `last_tick_utc` を反映し、`pmo-heartbeat.json` を `state: "stopped"` に原子的に更新する。
     - `pmo.pid` が symlink でない正規ファイルで、記載された PID が `os.getpid()` と一致する場合に限り、`pmo.pid` を `unlink` する。
     - 終了コード `0` を返す。
   - **異常終了**: 未捕捉の致命的例外や `SIGKILL` による終了では、`state: "stopped"` を書き込まない。非ゼロ終了とし、再起動は `systemd` の `Restart=on-failure` などに委ねる。ファイルは `state: "running"` のまま時刻だけが経過するため、観測側は §2.5 の判定で `stale` として正確に検知できる。

```mermaid
%%{init: {"theme":"base","themeVariables":{"darkMode":false,"background":"#ffffff","primaryColor":"#e8f0fe","primaryTextColor":"#000000","primaryBorderColor":"#1f2933","secondaryColor":"#fff4cc","secondaryTextColor":"#000000","secondaryBorderColor":"#1f2933","tertiaryColor":"#eef1f4","tertiaryTextColor":"#000000","tertiaryBorderColor":"#1f2933","lineColor":"#1f2933","textColor":"#000000","mainBkg":"#e8f0fe","nodeBorder":"#1f2933","nodeTextColor":"#000000","clusterBkg":"#eef1f4","clusterBorder":"#1f2933","titleColor":"#000000","edgeLabelBackground":"#e8f0fe","noteBkgColor":"#fff8c4","noteTextColor":"#000000","noteBorderColor":"#1f2933","actorBkg":"#e8f0fe","actorBorder":"#1f2933","actorTextColor":"#000000","actorLineColor":"#1f2933","signalColor":"#1f2933","signalTextColor":"#000000","labelBoxBkgColor":"#e8f0fe","labelBoxBorderColor":"#1f2933","labelTextColor":"#000000","loopTextColor":"#000000","activationBkgColor":"#d0e0ff","activationBorderColor":"#1f2933","labelColor":"#000000","altBackground":"#eef1f4","classText":"#000000","sequenceNumberColor":"#ffffff"}}}%%
flowchart TD
    classDef default fill:#e8f0fe,stroke:#1f2933,color:#000000
    classDef stopnode fill:#fff4cc,stroke:#1f2933,color:#000000
    subgraph docframe[" "]
        N1["起動前検証 poll_interval と隔離ドライバと worker と adapter と heartbeat_dir"]
        N2["検証失敗 ValueError または PmoSymlinkError でファイル未作成のまま終了"]
        N3["シグナル登録 SIGINT と SIGTERM で stop_event を set"]
        N4["pmo.pid と初回ハートビート running を原子的書込み"]
        N5["Tick 実行 recover_task は初回のみ 続いて process_inbox と dispatch_reserved"]
        N6["ハートビート running を原子的更新"]
        N7["once 指定または stop_event がセット済みか"]
        N8["stop_event.wait で poll_interval だけ待機"]
        N9["正常停止 ハートビート stopped を書込み 自 PID 一致時のみ pmo.pid を削除 終了コード 0"]
        N10["異常終了 stopped を書かずに非ゼロ終了 観測側は stale と判定"]
        N1 -->|"失敗"| N2
        N1 -->|"成功"| N3
        N3 --> N4
        N4 --> N5
        N5 --> N6
        N5 -->|"致命的例外"| N10
        N6 --> N7
        N7 -->|"はい"| N9
        N7 -->|"いいえ"| N8
        N8 -->|"タイムアウト"| N5
        N8 -->|"シグナル受信"| N9
    end
    class N9 stopnode
    class N10 stopnode
    style docframe fill:#dde1e5,stroke:#9aa5b1,color:#000000
```

### 2.5 4状態生存判定契約と純粋評価関数 evaluate_pmo_heartbeat

`scripts/pmo.py` に、公開ヘルパ関数 `evaluate_pmo_heartbeat(heartbeat_dir: pathlib.Path, *, now_utc: Optional[datetime] = None) -> Dict[str, Any]` を実装する。返却する辞書の形式は `{"liveness": str, "reason": Optional[str], "pid_file_present": bool, "heartbeat": Optional[Dict[str, Any]]}` とする。

`pmo.pid` は判定の入力に使わない。`pmo.pid` が残っていても、`stale`、`stopped`、`unobservable` の判定を `running` に覆してはならない。`pid_file_present` は、`pmo.pid` の有無を参考情報として返すためだけに使う。

| liveness | 判定条件 |
| --- | --- |
| `unobservable` | `heartbeat_dir` または `pmo-heartbeat.json` が存在しない、非正規ファイル（symlink またはリパースポイント）である、UTF-8 / JSON のパースに失敗した、または §2.3 の10キーの厳格な型検証に失敗した |
| `stopped` | 10キー検証を通過し、かつ `state == "stopped"` |
| `running` | 10キー検証を通過し、`state == "running"`、かつ `(now_dt - last_tick_dt).total_seconds() <= max(3.0 * float(tick_interval_sec), 60.0)` |
| `stale` | 10キー検証を通過し、`state == "running"`、かつ `(now_dt - last_tick_dt).total_seconds() > max(3.0 * float(tick_interval_sec), 60.0)` |

`unobservable` の判定詳細は次のとおりとする。

- JSON のパースは、重複キーを拒否する `dlc._loads_json_strict` に準拠する。
- 10キーの厳格な型検証では、次のいずれかを失敗とする。
  - 未知キーがある、またはキーが欠落している。
  - `schema_version != "1.0"` である。
  - `state` が `"running"` と `"stopped"` のどちらでもない。
  - 数値項目に `bool` が混入している。
  - `tick_interval_sec` が `<= 0` または非有限である。
  - ISO-8601 UTC 形式の時刻をパースできない。

## 3. PM 命令単一入口と --dry-run プレビュー仕様（HRN-REQ-041）

### 3.1 CLI 拡張契約（python3 scripts/pmo.py submit --dry-run）

- `scripts/pmo.py` の `submit` サブパーサに `--dry-run`（`action="store_true"`）を追加し、`submit_command(..., no_tick: bool = False, dry_run: bool = False)` に拡張する。
- `scripts/pmo.sh` と `adapters/windows/pmo.ps1` は不変境界に属するため変更しない（§1.3 参照）。外部状況板ブリッジは、単一の正本入口である `python3 scripts/pmo.py submit` を直接呼び出す。
- `--dry-run` 指定時は Worker を起動しない。そのため、`--worker-cmd` / `HARNESS_WORKER_CMD` が未設定でもエラーにしない。検証するのは、`_resolve_isolation_driver` によるアダプタと隔離設定の妥当性のみとする。
- `--dry-run` と `--no-tick` を同時に指定した場合は、ディスクを一切変更しない `dry_run` を優先する。

### 3.2 ディスク完全無変更（Zero-Disk-Mutation）検証フローと単発受理可能性検査

`dry_run=True` の場合は、次の操作を一切行わない。

- `.pmo.lock` のオープンとロック取得
- `inbox/` や `inbox/rejected/` のディレクトリ作成
- コマンドファイルの掲示
- `events.jsonl` への追記
- `status.yml` の更新

そのうえで、読取専用の処理のみで、次の順に分岐する。

1. `_validate_submit_command_static(command_file, task_id)`: 失敗時は終了コード `2`、`command_outcome: "validation_error"` を返す。
2. `_resolve_isolation_driver(repo_root_res, isolation_driver, adapter_id=adapter_id)`: 失敗時は終了コード `2`、`command_outcome: "validation_error"` を返す。
3. `_ensure_non_symlink_task_paths(task_root_res, task_id)` を実行し、`task-request.yml` と `status.yml` を読み取る。
   - 未初期化タスクは `PmoValidationError` となり、終了コード `2`、`command_outcome: "validation_error"` を返す。
   - symlink を検出した場合は `PmoSymlinkError` となり、終了コード `1`、`command_outcome: "runtime_error"` を返す。
4. `_check_producer_duplicate_locked(task_root_res, task_dir, st_doc, dest_name, cmd_id)` を、ロックを取らずに純粋な読取関数として呼び出す。同名ファイルまたは重複した `command_id` を検出した場合は `PmoConflictError` となり、終了コード `3`、`command_outcome: "conflict_refused"` を返す。
5. 単発受理可能性検査 `_single_shot_admissibility_check` を実行する。シグネチャにはキーワード引数 `repo_root_res: Optional[pathlib.Path] = None` と `task_root_res: Optional[pathlib.Path] = None` を追加し、`submit_command` は `--dry-run` と `--no-tick` のいずれの場合も、実体解決済みの `repo_root_res` と `task_root_res` を渡す。既存の検査（PM リースの照合、`submit_plan`、`run_step`、`approve_rerun`）に加えて、次の検査を読取専用で行う。
   - `submit_request`: `validate_task_request` による検証。`task-request.yml` の読取・検証で送出された例外は `_single_shot_admissibility_check` 内で捕捉し、`(False, ..., "pm_command_rejected")` に正規化して返す。
   - `execute_gate3`: タスクが非終端状態であること、および `request_version` と `expected_result_set_hash` が一致すること
   - `request_complete`: `task_status == "running"` を確認した上で、`_verify_complete_transition_readonly(task_root_res, repo_root_res, task_id, req_doc, st_doc, cmd)` で検証する。`judgment.yml`、`task-report.yml`、`task-plan.yml` などの未存在や構文破損により送出される `(FileNotFoundError, yaml.YAMLError, json.JSONDecodeError, ValueError)` は `_single_shot_admissibility_check` 内で捕捉し、`(False, f"complete_artifact_invalid_or_missing:{exc}", "pm_command_rejected")` に変換して返す。これにより `runtime_error` へ漏洩させず、一貫して終了コード `1`、`command_outcome: "rejected"` に正規化する。
   - `resume_task`: タスクが非終端状態であること

手順5の結果に応じて、ディスクを変更しないまま次の 8キー JSON を返す。

- **不合格時**: 終了コード `1`。`ok: false`、`command_outcome: "rejected"`、`published_path: null`、`reason: <adm_reason>`、`lease_epoch: <current>`、`dispatched: []` を返す。
- **合格時**: 終了コード `0`。`ok: true`、`command_outcome: "dry_run_ok"`、`command_id: <cmd_id>`、`published_path: null`、`reason: null`、`warnings: <warnings>`、`lease_epoch: <current>`、`dispatched: []` を返す。

### 3.3 外部状況板ブリッジ連携用の確定インターフェース対照表（正本）

外部状況板セッション（MCP の `app_submit_pm_command`、Web Bridge の `POST /api/command`）は、次の3つの呼出しモードを使う。

| 呼出しモード | コマンド | 用途 |
| --- | --- | --- |
| プレビュー | `python3 scripts/pmo.py submit --dry-run ...` | ディスクを変更しない事前検証（§3.2 参照） |
| 非同期掲示 | `python3 scripts/pmo.py submit --no-tick ...` | `inbox/` への原子的な掲示のみを行う |
| 同期投入 | `python3 scripts/pmo.py submit ...` | 掲示と同期消費を行う |

出力は常に 8キー JSON（`ok`、`command_outcome`、`command_id`、`published_path`、`reason`、`warnings`、`lease_epoch`、`dispatched`）とする。終了コードと `command_outcome` は、次の表のとおり対応する。

| 終了コード | `command_outcome` | 意味 |
| --- | --- | --- |
| `0` | `"dry_run_ok"` | `--dry-run` の検証を通過した。`published_path` は `null` |
| `0` | `"published_only"` | `--no-tick` で `inbox/` への原子的な掲示が完了した |
| `0` | `"accepted"` | 同期消費で受理が完了した |
| `1` | `"rejected"` | リース不一致、または前提条件不成立により拒否した |
| `1` | `"duplicate_ignored"` | 消費側で重複として無視した |
| `1` | `"runtime_error"` | I/O 異常、symlink の拒否などの実行時異常 |
| `2` | `"validation_error"` | CLI 引数や YAML の静的契約違反、未初期化タスク、不正なアダプタ、同期ディスパッチ時の Worker 未設定 |
| `3` | `"conflict_refused"` | `inbox/`、`processed/`、`rejected/`、`processed_command_ids` のいずれかと、同名ファイルまたは同一 `command_id` が衝突した |

## 4. 既存運用文書の最小同期仕様

`docs/pm-protocol.md` §2.1 の終了コード表では、終了コード `0` の行を次の内容に更新する。

```text
| 0 | "accepted" / "published_only" / "dry_run_ok" | 同期消費で受理完了、--no-tick で掲示完了、または --dry-run でディスク無変更の事前検証通過 |
```

`docs/operation.md` には、次の2点を追記する。

- §1.1 に、`--dry-run`（ディスクを変更しない事前検証プレビュー）の箇条書きを1行追加する。
- 末尾に第6節として、PMO デーモンハートビートの説明を3行以内で追記する。内容は、`HARNESS_CONFIG_DIR` または `--heartbeat-dir` で指定した場所へ `pmo.pid` と `pmo-heartbeat.json` を原子的に出力することとし、詳細は `docs/board-integration-design.md` を参照させる。

## 5. 検証計画

### 5.1 単体・統合テスト仕様（tests/test_pmo_heartbeat.py）

| No. | テスト関数名 | 対象要求 / 検証ID | 検証内容と期待結果 |
| --- | --- | --- | --- |
| 1 | `test_hb_01_daemon_boot_tick_and_sigterm_clean_stop` | `HRN-REQ-046`（`TC-HRN-046-P1`） | サブプロセスで `pmo.py daemon --heartbeat-dir <tmp> --poll-interval 0.2` を起動する。`pmo.pid` と、§2.3 の10キーを持つハートビート（`state == "running"`）が生成され、`evaluate_pmo_heartbeat` の判定が `"running"` になることを確認する。その後 `SIGTERM` を送信し、終了コード `0`、`state == "stopped"`、`started_at_utc` の保持、`pmo.pid` の削除、判定 `"stopped"` を確認する |
| 2 | `test_hb_02_sigint_clean_stop_and_harness_config_dir_env` | `HRN-REQ-046`（`TC-HRN-046-P1`） | 環境変数 `HARNESS_CONFIG_DIR` による出力先の解決を確認する。あわせて、`SIGINT` 送信時に即時停止し、`state == "stopped"` が記録され、`pmo.pid` が削除されることを確認する |
| 3 | `test_hb_03_stale_stopped_unobservable_never_trust_lingering_pid` | `HRN-REQ-046`（`TC-HRN-046-N1`） | 稼働中の PID を記載した `pmo.pid` が残っている状態でも、§2.5 の4状態判定どおりに `"stale"`、`"stopped"`、`"unobservable"` が返り、生存と誤判定されないことを確認する |
| 4 | `test_hb_04_once_mode_isolation_and_option_validation` | `HRN-REQ-046` | §2.1 の検証規則と解決規則、および §2.2 の symlink 拒否を確認する。`--once` 単独では暗黙のホームディレクトリへ書き込まないこと、`--once --heartbeat-dir <tmp>` では `"stopped"` で完了することを含む |
| 5 | `test_hb_05_pending_inbox_and_active_task_metrics` | `HRN-REQ-046` | タスク状態が `running`、`waiting_human`、`completed`、`aborted` の各タスクと、`inbox/` 配下（`processed/`、`rejected/` を含む）を用意する。§2.3 の集計規則どおりに値が算出され、命令の消費後に更新されることを確認する |
| 6 | `test_sub_01_dry_run_zero_disk_mutation_and_8key_json` | `HRN-REQ-041`（`TC-HRN-041-P1`） | `.pmo.lock` や `inbox/` が未作成のタスクに対して、有効な命令とリース不一致の命令をそれぞれ `--dry-run` で投入する。それぞれ終了コード `0`（`"dry_run_ok"`）と終了コード `1`（`"rejected"`）の 8キー JSON が返ることを確認する。また、実行前後でタスクツリー全体のファイル一覧、バイト内容、mtime が完全に一致することを確認する |
| 7 | `test_sub_02_dry_run_duplicate_conflict_and_validation_errors` | `HRN-REQ-041`（`TC-HRN-041-N2`） | 重複する `command_id` や同名ファイルに対して終了コード `3` が返ることを確認する。また、不正な YAML、未初期化タスク、`handover` の指定に対して終了コード `2` が返ることを確認する。いずれの場合もディスクは変更されない |
| 8 | `test_sub_03_single_writer_protected_state_rejection` | `HRN-REQ-041`（`TC-HRN-041-N1`） | `status.yml` や `board.yml` を命令ファイルとして `submit --dry-run` / `submit` に渡した場合に、静的契約違反として終了コード `2` で拒否されることを確認する。あわせて、保護状態ファイルの単一 Writer 境界が維持されることを確認する |

### 5.2 全体回帰・Lint・C10 中立性・不変境界の検証コマンド

既存の全テストと §5.1 の全ケースが PASS することを確認する。`test_adapter_separation.py` も PASS すること。

```bash
python3 -m unittest discover -s tests -v
```

次の文書検証は、いずれも終了コード `0` で完了することを期待値とする。doc lint は `errors: 0` / `warnings: 0`、Markdown lint は `0 issues` であること。

```bash
python3 scripts/doc_lint_check.py --files docs/board-integration-requirements.md docs/board-integration-design.md docs/harness-requirements.md docs/pm-protocol.md docs/operation.md
python3 ../tools/build-lint/lint_runner.py docs/board-integration-requirements.md docs/board-integration-design.md docs/harness-requirements.md docs/pm-protocol.md docs/operation.md
python3 ../tools/build-doxygen/mermaid_init.py --check docs/board-integration-requirements.md docs/board-integration-design.md
```

最後に、次の2点を確認する。

- C10 中立性検査で、新規作成した文書と変更行に特定の製品名、ホスト名、個人パスが0件であること。
- `git status --short` を実行し、§1.2 の7ファイル以外の変更が0件であること。

```bash
git status --short
```

## 6. PMO コミット検知型 Git 状態自動更新（HRN-REQ-043）

### 6.1 概要とゼロサブプロセス指紋検知

PMO デーモン（`daemon`）および単発 `tick` 実行時に、対象ワークスペースのマルチリポジトリ Git 状態を読取専用で自動更新し、`<config_dir>/pmo-git-status.json`（既定 `~/.config/ai-harness/pmo-git-status.json`、環境変数 `HARNESS_CONFIG_DIR` 優先）へ原子的に出力する。

- **ゼロサブプロセス指紋関数 `compute_git_commit_fingerprint(repo_root)`**: `.git/HEAD`、解決先 loose ref または `packed-refs`（worktree 時は `commondir` を含む）、および `.gitmodules` 記載の各サブモジュール HEAD をディスクから直接読み取り、ソート済み `path=head` 列の SHA-256 先頭 16 桁（hex）を算出する。コミット変化が無い通常 tick では `git` サブプロセスを一切起動しない。
- **読取専用収集器 `collect_pmo_git_status(repo_root, refresh_trigger)`**: `. (super)` と `.gitmodules` サブモジュールに対し、`git --no-optional-locks`（タイムアウト付き、ネットワーク `fetch` なし）でブランチ・リビジョン・`origin` / `main` 同期状態・作業ツリー状態（`clean` / `dirty` / `conflict` / `detached`）・変更プレビュー・最新コミット件名と時刻を収集する。
- **原子的書込み `write_pmo_git_status_atomic(config_dir, payload)`**: §2.2 と同一の symlink 防御・一時ファイル・`fsync`・`os.replace` 手順で `pmo-git-status.json` を置換する。

### 6.2 自動更新トリガ・CLI・Fail-Safe 境界

`maybe_refresh_pmo_git_status_on_commit(repo_root, config_dir, force=False)` は、次の3条件のいずれかを満たす場合のみ `collect_pmo_git_status` と原子的更新を実行し、それ以外は無変更のキャッシュヒットとして即時返却する。

| 条件 | `refresh_trigger` | 動作 |
| --- | --- | --- |
| `--force` / `force=True` 指定 | `"pmo_manual"` | 指紋一致でも即時再収集し原子更新する |
| `pmo-git-status.json` 未作成・破損・対象不一致 | `"pmo_snapshot"` | 初回スナップショットを生成する |
| 前回保存値から `commit_fingerprint` が変化 | `"pmo_commit_detected"` | 新規コミットを検知し自動再収集する |
| 上記以外（同一リポジトリ・指紋一致） | 既存値を維持 | サブプロセス起動・ファイル書込みを行わない |

- **デーモン / tick 統合（Fail-Safe）**: `_run_daemon_loop`（`heartbeat_dir` 有効時の起動時と各 tick 末尾）および `tick` 末尾で `try / except` に包んで呼び出す。対象が Git リポジトリでない場合や Git 実行異常時でも、PMO の inbox 消費・ディスパッチ・ハートビート出力を絶対に中断しない。
- **手動同期 CLI**: `python3 scripts/pmo.py git-sync [--repo-root <workspace_root>] [--config-dir <config_dir>] [--force]` を提供し、更新有無・指紋・対象件数を含む構造化 JSON を標準出力へ返す。
- **回帰テスト**: `tests/test_pmo_git_status.py` で初回生成スキーマ、キャッシュヒット無書込み、新規コミット自動更新、`git-sync --force` CLI、無効リポジトリ・symlink 時の Fail-Safe 動作を検証する。
