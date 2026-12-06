# 10.1 環境構築・アダプタ設置手順（`setup-vm.md`）

## 1. 汎用コア ＋ プロジェクトアダプタ構成（C10）
- **汎用コア**：`.agents/`, `agents/harness-*.agent.md`, `scripts/harness.py`, `scripts/pmo.py`, `scripts/boundary_runner.py`, `systemd/harness-*`
- **プロジェクトアダプタ**：`config/adapter.yml` または `--adapter <id>` / `HARNESS_ADAPTER` で切替。新規プロジェクトは `adapters/<project>/adapter.yml` を追加するだけで再利用可能。
- **GCU3 アダプタ（`--adapter gcu3`）構成例**：
  - 製品リポジトリ：`devenv-yoctoproject-platform`（親リポジトリ）
  - AI Harness 実体：`90_common/devenv-ai-harness/`（独立 Git submodule）
  - 製品側設置点（symlink のみ）：`.github/agents`, `.github/hooks`, `.github/skills`, `.agents/`、および `AGENTS.md` の最小参照（`docs/harness-rules.md`）

## 2. 保護対象境界（`adapters/<id>/adapter.yml`）
- `forbidden_product_prefixes` に列挙されたディレクトリ（GCU3 例：`00_`, `10_`〜`80_`）は `.githooks/pre-commit --adapter <id>` によりコミットが遮断される。
- `90_common/tools/build-doxygen` 設定変更は原則行わない（GCU3 アダプタの `adapters/gcu3/check_doxygen_exclusion.py` で非混入を検証）。
- **コミット分離**：ハーネス改修コミット（submodule 内）と、製品リポジトリ側の設置点／submodule 参照更新コミットは必ず別コミットとする。

## 3. 前提要件（Linux / Azure VM Ubuntu）
1. Python `3.10+` (`python3`, `PyYAML`)
2. `bubblewrap` (`bwrap`：`delegate-copilot.sh` 関門1 Hook 非依存事前強制境界に必須。不在時は fail-closed で起動拒否)
3. `git`, `bash`, `systemd --user`（`harness-pmo.service`, `harness-board-watch.timer` 常駐用）

## 4. 設置手順（汎用・GCU3 両対応）
```bash
# 1) 自己診断・アダプタ確認（<id> は default または gcu3 等）
chmod +x scripts/*.sh adapters/gcu3/*.sh .githooks/pre-commit
python3 scripts/harness.py adapter list
python3 scripts/check_team_harness.py --selftest

# 2) submodule 運用時のみ：Git hook 設定と製品側 symlink 設置（7.6）
git config core.hooksPath .githooks
bash scripts/install_symlinks.sh --product-root ../.. --adapter gcu3

# 3) systemd user 常駐化（2.6・2.7、必要に応じて ~/.config/ai-harness/env を配置）
mkdir -p ~/.config/systemd/user ~/.config/ai-harness
# GCU3 の場合: cp adapters/gcu3/systemd.env.example ~/.config/ai-harness/env
cp systemd/harness-pmo.service systemd/harness-board-watch.service systemd/harness-board-watch.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now harness-pmo.service harness-board-watch.timer

# 4) 統合実機検証（bwrap・unittest・symlink・アダプタ別事後検査）
bash scripts/verify_on_vm.sh --adapter gcu3 --product-root ../..
```

## 5. ロールバック・撤去
```bash
bash scripts/install_symlinks.sh --product-root ../.. --adapter gcu3 --remove
systemctl --user disable --now harness-board-watch.timer harness-pmo.service
```
