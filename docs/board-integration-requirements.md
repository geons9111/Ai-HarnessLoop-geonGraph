# 観測状況板連携・PMO 運用追補要求仕様書（HRN-REQ-041 〜 HRN-REQ-048）

## 1. 目的と適用境界

本書は、コア要求仕様書 [`harness-requirements.md`](harness-requirements.md)（`HRN-REQ-001` 〜 `HRN-REQ-039`）の完了後に適用する追補要求仕様（`HRN-REQ-041` 〜 `HRN-REQ-048`）の正本です。

本書では、次の3点を確立するための要求を定義します。

- 汎用 AI Harness Loop コア（PMO・タスク契約）と外部共用観測状況板（MCP App・ローカル Web Bridge）との実データ連携
- PM 命令の単一命令入口整合
- マルチプラットフォーム運用

ID 区分と所管境界は次のとおりです。

| ID 区分 | 所管・定義先 | 範囲 |
| --- | --- | --- |
| `HRN-REQ-001` 〜 `HRN-REQ-039` | [`harness-requirements.md`](harness-requirements.md) | 汎用ハーネスコアの基本要求 |
| `HRN-REQ-040` | PM ガバナンス拡張予約 | 状況板上段 `top_mandatory` の PM ヘルス（`ok` / `warn` / `critical`）と事前確認時刻の KST 表示契約のために番号を予約 |
| `HRN-REQ-041`, `HRN-REQ-046` | 本書（要求）＋ [`board-integration-design.md`](board-integration-design.md)（コア実装仕様） | 第1優先（P0）の境界要求 |
| `HRN-REQ-042` 〜 `HRN-REQ-044` | 本書（§3.2 で `T.B.D.` 管理） | PM 統合状況板3タブの外部実データ連携。入力データ様式の確定待ちのため、コアリポジトリ内ではコード・スキーマを実装しない |
| `HRN-REQ-045`, `HRN-REQ-047`, `HRN-REQ-048` | 外部状況板プラグイン（主所管） | マルチプラットフォーム選択、テーマ・ガバナンス整合、ループバック保安、クロス OS 回帰ゲート。本コアリポジトリからは外部プラグインを直接変更しない |

適用境界の原則は次のとおりです。

- Phase 1 コア実装の詳細仕様は、設計正本 [`board-integration-design.md`](board-integration-design.md) に一元化します。対象は `HRN-REQ-046` の 10キー JSON スキーマと `HRN-REQ-041` の `--dry-run` 手順です。本書では要求水準と境界のみを定義し、詳細は再掲しません。
- 状況板は、原則として読取専用の観測者です。状態変更は、[`pm-protocol.md`](pm-protocol.md) が定める単一入口からのみ行います。
- ホスト・アダプタ・パスは、`<hostname>`、`<adapter_id>`、`<workspace_root>`、`<smb_share_root>`、`<local_projects_root>`、`~/.config/ai-harness`（環境変数 `HARNESS_CONFIG_DIR`）の中立プレースホルダで表記します。
- タスク ID は `HRN-YYYYMMDD-001` または `<task_id>` で例示します。

## 2. 機能構成

本追補は、次の4つの機能群で構成されます。

| 機能群 | 内容 | 対応要求 |
| --- | --- | --- |
| ① PM 命令投入の単一入口整合 | 状況板からの命令を `pmo.py submit` 契約へ一本化し、事前検証と結果反映を整合させる | `HRN-REQ-041` |
| ② PM 統合状況板3タブの実データ読取契約 | 現案・承認、Git・ブランチ、チーム・編成の各タブで正規データを読取専用でロードする | `HRN-REQ-042` 〜 `HRN-REQ-044` |
| ③ マルチプラットフォーム対象管理と PMO デーモンハートビート観測 | `targets.json` による対象切替と、`pmo.pid`・`pmo-heartbeat.json` による4状態の生存判定を行う | `HRN-REQ-045`, `HRN-REQ-046` |
| ④ ガバナンス・単一ダークテーマ・ループバック保安・クロス OS 回帰検証 | ルール閾値の単一正本化、UI テーマの一貫性、Fail-Closed 保安、両 OS 回帰ゲートを担う | `HRN-REQ-047`, `HRN-REQ-048` |

ハーネスコア側と外部状況板側のデータ方向と単一 Writer 境界を次の図に示します。

```mermaid
%%{init: {"theme":"base","themeVariables":{"darkMode":false,"background":"#ffffff","primaryColor":"#e8f0fe","primaryTextColor":"#000000","primaryBorderColor":"#1f2933","secondaryColor":"#fff4cc","secondaryTextColor":"#000000","secondaryBorderColor":"#1f2933","tertiaryColor":"#eef1f4","tertiaryTextColor":"#000000","tertiaryBorderColor":"#1f2933","lineColor":"#1f2933","textColor":"#000000","mainBkg":"#e8f0fe","nodeBorder":"#1f2933","nodeTextColor":"#000000","clusterBkg":"#eef1f4","clusterBorder":"#1f2933","titleColor":"#000000","edgeLabelBackground":"#e8f0fe","noteBkgColor":"#fff8c4","noteTextColor":"#000000","noteBorderColor":"#1f2933","actorBkg":"#e8f0fe","actorBorder":"#1f2933","actorTextColor":"#000000","actorLineColor":"#1f2933","signalColor":"#1f2933","signalTextColor":"#000000","labelBoxBkgColor":"#e8f0fe","labelBoxBorderColor":"#1f2933","labelTextColor":"#000000","loopTextColor":"#000000","activationBkgColor":"#d0e0ff","activationBorderColor":"#1f2933","labelColor":"#000000","altBackground":"#eef1f4","classText":"#000000","sequenceNumberColor":"#ffffff"}}}%%
flowchart LR
    classDef default fill:#e8f0fe,stroke:#1f2933,color:#000000
    subgraph docframe[" "]
        UI["外部状況板 単一ダーク UI"]
        BR["外部状況板 pmo.py submit 命令ブリッジ"]
        SEL["外部状況板 targets.json 対象選択器"]
        LD["外部状況板 実データ読取ローダ"]
        PMO["ハーネスコア pmo.py daemon / submit"]
        HB["ハーネスコア pmo.pid と pmo-heartbeat.json"]
        TK["ハーネスコア .agents/.tasks/task_id/"]
        SN["ハーネスコア 読取専用スナップショット群"]
        UI -->|"PM 命令"| BR
        BR -->|"submit または dry-run"| PMO
        PMO -->|"単一 Writer 原子置換"| HB
        PMO -->|"単一 Writer 更新"| TK
        TK -->|"読取専用"| SN
        SEL -->|"対象選択"| LD
        HB -->|"読取専用"| LD
        SN -->|"読取専用"| LD
        LD -->|"描画"| UI
    end
    style docframe fill:#dde1e5,stroke:#9aa5b1,color:#000000
```

境界の要点は次のとおりです。

- 外部状況板からコアへ向かう書込み経路は、命令ブリッジ経由の `pmo.py submit` の1本だけです。
- `pmo.pid`・`pmo-heartbeat.json` とタスク状態の Writer は、PMO デーモンだけです。状況板はそれらを読取専用で参照します。

## 3. 詳細要件（HRN-REQ-041 〜 HRN-REQ-048）

### 3.1 要求一覧

| 要求ID | 領域 | 優先度 | 所管・段階 | 詳細要件 | 単一 Writer・境界 | 検証ID |
| --- | --- | --- | --- | --- | --- | --- |
| `HRN-REQ-041` | 命令入口整合 | P0 | Phase 1（コア＋外部ブリッジ） | 状況板（MCP `app_submit_pm_command` および Web Bridge `POST /api/command`）からの PM 命令投入は、[`pm-protocol.md`](pm-protocol.md) §2.1 の `python3 scripts/pmo.py submit`（交代時は `handover`）単一入口契約と完全に整合しなければならない。事前検証モード（`dry_run: true` / `pmo.py submit --dry-run`）は、ディスクを変更しないプレビュー結果のみを返す。実投入時は、append-only 掲示（`--no-tick` 等）または同期投入の結果を、8キー JSON（`ok`, `command_outcome`, `command_id`, `published_path`, `reason`, `warnings`, `lease_epoch`, `dispatched`）と終了コード `0`〜`3` の意味どおりに UI へ反映しなければならない。`status.yml`・`board.yml` の直接変更は禁止する（コア詳細設計は [`board-integration-design.md`](board-integration-design.md) §3 参照） | Writer: PM（`inbox/` 追記）・消費: PMO 単一 | `TC-HRN-041-P1`, `TC-HRN-041-N1`, `TC-HRN-041-N2` |
| `HRN-REQ-042` | 現案・承認タブ実データ | P0 | Phase 2（様式確定後・外部状況板） | 現案・承認タブは、ハードコードされたサンプルデータではなく、外部正規データファイル（`agenda.yml` 等、§3.2 `T.B.D.`）を読取専用でロードしなければならない。報告確認待ち項目には、AI PM の JEV 判定根拠と一行コメントの双方がそろった検証通過案件のみを表示する。最終確認が完了した項目は一覧から除去し、完了履歴を残さない。データファイルが存在しない場合に限り、明示バッジ（サンプルプレビュー／データ未連携）付きで安全にフォールバックする | Writer: 有効 lease PM・状況板: 読取専用 | `TC-HRN-042-P1`, `TC-HRN-042-P2`, `TC-HRN-042-N1` |
| `HRN-REQ-043` | Git・ブランチ自動収集 | P1 | Phase 2（様式確定後・収集器＋外部状況板） | Git・ブランチタブは、複数リポジトリ（スーパーリポジトリと各サブモジュール、統合対象／除外区分）の次の情報を、読取専用収集器が生成したスナップショット（`git-status.yml`、§3.2 `T.B.D.`）からロードしなければならない。対象は、基準ブランチ、`HEAD` / `origin` / `main` のコミットハッシュ、作業ツリー状態（`clean` / `dirty` / `conflict` / `detached`）、検証結果である。照会基準時刻（`checked_at`）は必ず表示する。閾値（例: 60分）を超過した場合は Stale 警告を表示し、推測した状態を `clean` と表示してはならない | Writer: 読取専用 Git 収集器・状況板: 読取専用 | `TC-HRN-043-P1`, `TC-HRN-043-N1` |
| `HRN-REQ-044` | チーム・編成正本連携 | P1 | Phase 2（様式確定後・外部状況板） | チーム・編成タブは、専任 PL／チーム長と軽量実行ロールについて、次の情報を単一正本（`roster.yml` またはハーネスカタログ、§3.2 `T.B.D.`）からロードしなければならない。対象は、チャネル、許可モデル（主／異種レビュー／昇格と JEV 判定根拠）、担当スキル、専用状況板参照、書込み境界、事前承認ゲート（例: `hardware_approved: true`）、禁止境界である。禁止境界と承認ゲートは、視覚的な警告バッジで分離して強調する。正本に無いモデル・権限を UI が独自に補完・生成してはならない | Writer: 編成正本管理者・状況板: 読取専用 | `TC-HRN-044-P1`, `TC-HRN-044-N1` |
| `HRN-REQ-045` | マルチプラットフォーム選択・性能 | P0 | 外部状況板プラグイン所管 | 共用状況板プラグインは、`targets.json` と UI 選択器を通じて、次の対象をコード変更なしで選択・切替できなければならない。対象は、WSL2（UNC パス）、Linux VM／開発サーバ（SMB 共有・UNC・POSIX `/`）、Windows ローカル（`<local_projects_root>` 直下1階層の自動探索 `scan_children`）である。非有効の待機対象（`enabled: false`）については、全体走査時の `stat` 呼出しを 0 回（遅延 0ms）とすることを保証する。大規模 SMB フォルダ（タスクディレクトリ 400 以上）でも、ディレクトリツリーの `stat` 上限を適用し、スナップショット応答を 5 秒以内に完了しなければならない | Writer: ローカル `targets.json`（gitignored） | `TC-HRN-045-P1`, `TC-HRN-045-P2`, `TC-HRN-045-P3` |
| `HRN-REQ-046` | PMO デーモンハートビート | P0 | Phase 1（コア実装＋外部状況板読取） | Linux VM（`systemd --user`: `harness-pmo.service`）とローカルの PMO デーモン（`python3 scripts/pmo.py daemon`）は、起動時・周期 tick 時・正常終了時（`SIGTERM` / `SIGINT` を含む）に、設定ディレクトリへ次の2ファイルを記録しなければならない。1つは標準 PID ファイル（`pmo.pid`）、もう1つは一時ファイル書込み＋`fsync`＋原子置換で更新する 10キーのハートビートファイル（`pmo-heartbeat.json`）である。設定ディレクトリは `HARNESS_CONFIG_DIR`（既定 `~/.config/ai-harness`）とし、SMB 共有 `<smb_share_root>/.config/ai-harness` 経由の読取にも対応する。状況板の PMO 管制塔は、ハートビート経過時間（`now - last_tick_utc <= max(3 * tick_interval_sec, 60s)`）を基準に `running` / `stale` / `stopped` / `unobservable` を区分表示する。PID ファイルが残っているだけで生存と誤判定してはならない（コア詳細設計は [`board-integration-design.md`](board-integration-design.md) §2 参照） | Writer: PMO デーモン単一・状況板: 読取専用 | `TC-HRN-046-P1`, `TC-HRN-046-N1` |
| `HRN-REQ-047` | ガバナンス・テーマ一貫性 | P1 | 外部状況板プラグイン所管 | `HRN-REQ-040`（上段 `top_mandatory` の PM ヘルス `ok` / `warn` / `critical` と事前確認時刻 KST）と、プラグイン内の常時適用ルール定義（`rules/` 配下）について、閾値と文言を単一正本で一致させなければならない。常時ルールの有効／無効の切替手順も文書化する。UI は全画面（全タブ・バナー・表・ドロップダウン・キャンバス）に単一ダークテーマを一貫適用しなければならない。テーマは VS Code 設定パレットを基準とし、ライトメディアクエリによる上書きを遮断し、外部 CDN 0 件の CSP に準拠する | Writer: プラグイン正本 | `TC-HRN-047-P1`, `TC-HRN-047-P2` |
| `HRN-REQ-048` | 保安・クロス OS 配布・回帰 | P0 | 外部状況板＋コア横断回帰ゲート | Web Bridge は `127.0.0.1` のループバック専用バインドを強制しなければならない。全状態変更エンドポイント（`POST /api/command`, `POST /api/targets`）では、ループバック `Host`、`X-GeonGraph-Client: web-bridge` ヘッダ、同一オリジンのいずれかの検証に失敗した場合、`403` で遮断する。ファイルプレビュー（`GET /api/file`, `app_read_village_file`）は、許可ルート外へのアクセス、`..` による経路脱出、シンボリックリンクによる脱出を遮断し、16 KiB 上限と秘密情報の `[REDACTED]` マスクを強制しなければならない。ローカル設定（`mcp_config.json`, `targets.json`）は `.gitignore` でコミットを遮断する。Windows 11 と Linux VM の双方で自動テスト一式が終了コード `0` で通過することを、リリース判定条件とする | 保安境界: Fail-Closed | `TC-HRN-048-P1`, `TC-HRN-048-N1`, `TC-HRN-048-N2` |

全要求に共通する規則は次のとおりです。

- 読取に失敗した場合や、スキーマが一致しない場合は、推測値で補完してはなりません。明示的なエラー表示を伴う fail-closed 動作とします。
- 状態変更の責務は、表中の単一 Writer にだけ帰属させます。状況板側に新たな Writer を追加してはなりません。

### 3.2 未定事項（T.B.D.）管理表（3タブ実データ入力様式）

外部状況板は、`targets.json` の任意キー `pm_board_dir` を使って、対象ごとの3タブ実データ配置ディレクトリを結び付けます。

`pm_board_dir` の値が未設定の場合、または読み込んだデータがスキーマと一致しない場合は、推測値で補完してはなりません。その場合は、パースエラーバナーで fail-closed 表示します。

```json
{
  "targets": [
    {
      "id": "linux-vm-<target_id>",
      "kind": "linux_vm",
      "root": "<workspace_root>",
      "enabled": true,
      "pm_board_dir": "T.B.D."
    }
  ]
}
```

| 項目 | 状態 | 確定先要件ID | 待ち事項 |
| --- | --- | --- | --- |
| 現案・承認タブの入力ファイル（`agenda.yml`）と `pm_board_dir` 配置スキーマ | `T.B.D.` | `HRN-REQ-042` | 現案・承認データの入力フォーマットと付属 JSON Schema の別途設計確定待ち |
| Git・ブランチタブの読取専用収集スナップショット（`git-status.yml`）スキーマ | `T.B.D.` | `HRN-REQ-043` | マルチリポジトリ Git 状態収集フォーマットと付属 JSON Schema の別途設計確定待ち |
| チーム・編成タブの単一正本（`roster.yml`）スキーマ | `T.B.D.` | `HRN-REQ-044` | チーム編成カタログ入力フォーマットと付属 JSON Schema の別途設計確定待ち |

## 4. 検証マトリクスと実装優先順位（TC-HRN-041 〜 TC-HRN-048）

### 4.1 検証ケース一覧

| 検証ID | 対象要求 | 検証内容（正例 P / 負例 N） | 対象環境 |
| --- | --- | --- | --- |
| `TC-HRN-041-P1`, `TC-HRN-041-N1`, `TC-HRN-041-N2` | `HRN-REQ-041` | `P1`: `--dry-run` でディスクを変更しないプレビューを返すこと、および `pmo.py submit` の 8キー JSON と終了コード `0..3` が整合すること。`N1`: `status.yml`・`board.yml` への直接書込みを拒否すること。`N2`: `command_id` の重複や同名ファイルの衝突を終了コード `3` で拒否すること | Windows + Linux VM |
| `TC-HRN-042-P1`, `TC-HRN-042-P2`, `TC-HRN-042-N1` | `HRN-REQ-042` | `P1`: 実 `agenda` データを描画し、フィルタできること。`P2`: 確認完了案件を一覧から除去すること。`N1`: JEV 判定根拠または一行コメントが欠けた案件について、登録を拒否するか警告すること | Windows + Linux VM |
| `TC-HRN-043-P1`, `TC-HRN-043-N1` | `HRN-REQ-043` | `P1`: 複数リポジトリの `git-status.yml` を読み込み、統合対象区分でのフィルタと検索ができること。`N1`: `checked_at` が閾値を超過した場合に Stale 警告を表示し、`clean` を推測表示しないこと | Windows + Linux VM |
| `TC-HRN-044-P1`, `TC-HRN-044-N1` | `HRN-REQ-044` | `P1`: 専任 PL／軽量ロールの正本をロードし、カード／表の切替と禁止境界バッジの強調ができること。`N1`: 正本に未登録のフィールドを任意に補完しないこと | Windows + Linux VM |
| `TC-HRN-045-P1`, `TC-HRN-045-P2`, `TC-HRN-045-P3` | `HRN-REQ-045` | `P1`: WSL2、Linux VM（SMB / UNC）、Windows の `<local_projects_root>` 直下自動探索で対象を選択できること。`P2`: `enabled: false` の非有効 UNC 対象を 0ms でスキップすること。`P3`: SMB 上のタスクディレクトリが 400 以上でも 5 秒以内に応答すること | Windows + Linux VM |
| `TC-HRN-046-P1`, `TC-HRN-046-N1` | `HRN-REQ-046` | `P1`: `pmo.pid`・`pmo-heartbeat.json` の原子的更新中は `running` と判定し、正常停止時に `stopped` へ遷移すること。`N1`: PID ファイルが残存し、`last_tick_utc` が閾値を超過している場合に `stale` と判定し、生存と誤判定しないこと | Linux VM + Windows SMB |
| `TC-HRN-047-P1`, `TC-HRN-047-P2` | `HRN-REQ-047` | `P1`: `top_mandatory` の KST 事前確認時刻とヘルス閾値が正本と一致すること。`P2`: `data-theme="dark"` が固定され、外部 CDN が 0 件、ライトメディアクエリによる上書きが 0 件であること | Windows + Linux VM |
| `TC-HRN-048-P1`, `TC-HRN-048-N1`, `TC-HRN-048-N2` | `HRN-REQ-048` | `P1`: 両 OS で自動テストが全件 PASS すること。`N1`: 必須ヘッダ欠落時とクロスオリジン `POST` を `403` で遮断すること。`N2`: 経路脱出とシンボリックリンク脱出を遮断し、`[REDACTED]` マスクが適用されること | Windows + Linux VM |

### 4.2 段階的実装優先順位

1. 第1優先（Phase 1・本コアの作業対象）
   - `HRN-REQ-046`: PMO デーモンによる `pmo.pid`・`pmo-heartbeat.json` の出力と、4状態の生存判定
   - `HRN-REQ-041`: `pmo.py submit --dry-run` と 8キー JSON による単一入口整合
   - 詳細仕様は [`board-integration-design.md`](board-integration-design.md) に従います。
2. 第2優先（Phase 2・データ様式確定後）
   - `HRN-REQ-042` 〜 `HRN-REQ-044`: 3タブの実データスキーマ確定と、読取専用収集器の接続
   - §3.2 の `T.B.D.` 項目がすべて確定するまで、着手しません。
3. 第3優先（リリース完了ゲート）
   - `HRN-REQ-045`、`HRN-REQ-047`、`HRN-REQ-048`: 外部プラグインの統合と、クロス OS 回帰試験の通過

各段階の完了条件は次のとおりです。

- 対応する検証ID の正例・負例がすべて PASS していること
- 単一 Writer 境界に違反していないこと

この2条件を満たした段階だけを完了とし、次の段階へ進みます。
