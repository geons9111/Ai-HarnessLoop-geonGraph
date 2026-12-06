# 10.1 Azure VM 環境構築・境界設置手順（`setup-vm.md`）

## 1. 構成と配置（C10）
- 製品リポジトリ：`devenv-yoctoproject-platform`（親リポジトリ）
- AI Harness 実体：`90_common/devenv-ai-harness/`（**独立 Git submodule**）
- 製品側設置点（symlink のみ）：`.github/agents`, `.github/hooks`, `.github/skills`, `.agents/`（`90_common/devenv-ai-harness/` 内実体へリンク）、および `AGENTS.md` の最小参照（`docs/harness-rules.md` §3）

## 2. 変更禁止対象（C9・C10・`HRN-REQ-002`）
- 製品ディレクトリ（`00_input/`, `10_*`〜`80_*` 等）および製品 A-SPICE ID（`SYS`/`SWE`/`SUP`）・追跡表は変更禁止。
- `90_common/tools/build-doxygen` 設定変更は原則行わない（10.3 により現行設定でハーネス配下除外が成立しない場合のみ事前承認例外・別コミット）。
- **コミット分離**：ハーネス改修コミット（submodule 内）と、製品リポジトリ側の設置点／submodule 参照更新コミットは必ず別コミットとする。

## 3. 前提要件（Azure VM Ubuntu / Linux）
1. Python `3.10+` (`python3`, `PyYAML`)
2. `bubblewrap` (`bwrap`：`delegate-copilot.sh` 関門1 Hook 非依存事前強制境界に必須。不在時は fail-closed で起動拒否)
3. `git`, `bash`, `systemd --user`（`gcu3-pmo.service`, `gcu3-board-watch.timer` 常駐用）

## 4. 設置手順（1コマンド設置点構築）
```bash
# 1) submodule 内設置確認と自己診断
cd 90_common/devenv-ai-harness
chmod +x scripts/*.sh .githooks/pre-commit
git config core.hooksPath .githooks
python3 scripts/check_team_harness.py --selftest

# 2) 製品リポジトリ側への非破壊 symlink 設置（7.6）
bash scripts/install_symlinks.sh --product-root ../.. --harness-rel 90_common/devenv-ai-harness

# 3) systemd user 常駐化（2.6・2.7）
mkdir -p ~/.config/systemd/user
cp systemd/gcu3-pmo.service systemd/gcu3-board-watch.service systemd/gcu3-board-watch.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now gcu3-pmo.service gcu3-board-watch.timer

# 4) 統合実機検証（bwrap・unittest・Doxygen 非混入・symlink）
bash scripts/verify_on_vm.sh --product-root ../..
```

## 5. ロールバック・撤去
```bash
bash scripts/install_symlinks.sh --product-root ../.. --remove
systemctl --user disable --now gcu3-board-watch.timer gcu3-pmo.service
```
