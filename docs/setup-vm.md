# 10.1 環境構築・アダプタ別設置手順（`setup-vm.md`）

## 1. 汎用コア ＋ 実行環境 / プロジェクトアダプタ構成（C10）
- **汎用コア**：`.agents/`, `agents/harness-*.agent.md`, `scripts/harness.py`, `scripts/pmo.py`, `scripts/boundary_runner.py`, `systemd/harness-*`
- **実行環境 / プロジェクト別アダプタ一覧**（`config/adapter.yml` または `--adapter <id>` / `HARNESS_ADAPTER` で切替）：

| アダプタ ID | 想定環境 | 隔離方式 (`confinement_mode`) | 常駐管理 | 保護ディレクトリ / 固有処理 |
|---|---|---|---|---|
| `default` | 汎用単体・CI | `bwrap_if_available` | 手動 | なし |
| `linux-vm` | Azure VM / Linux 開発サーバ | `bwrap_required`（不在時は fail-closed） | `systemd --user` | なし |
| `wsl` | Windows WSL2 (Ubuntu 等) | `bwrap_if_available` | `systemd --user`（任意） | なし |
| `windows` | Windows 10/11 単体 | `process_snapshot` | PowerShell / Python | `adapters/windows/pmo.ps1`, `verify_on_windows.ps1` |
| `gcu3` | GCU3 製品開発（Azure VM） | `bwrap_required` | `systemd --user` | `90_common/devenv-ai-harness`, `00_`〜`80_` 保護, Doxygen 除外検査 |

## 2. 環境別クイックスタート

### A. Linux VM / 開発サーバ（`--adapter linux-vm`）
```bash
chmod +x scripts/*.sh adapters/gcu3/*.sh .githooks/pre-commit
python3 scripts/harness.py adapter show --adapter linux-vm
mkdir -p ~/.config/systemd/user ~/.config/ai-harness
cp systemd/harness-pmo.service systemd/harness-board-watch.service systemd/harness-board-watch.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now harness-pmo.service harness-board-watch.timer
bash scripts/verify_on_vm.sh --adapter linux-vm
```

### B. WSL2（`--adapter wsl`）
```bash
chmod +x scripts/*.sh .githooks/pre-commit
bash scripts/verify_on_vm.sh --adapter wsl
```

### C. Windows 単体（`--adapter windows`）
```powershell
powershell -ExecutionPolicy Bypass -File adapters\windows\verify_on_windows.ps1
powershell -ExecutionPolicy Bypass -File adapters\windows\pmo.ps1 help
```

### D. GCU3 製品リポジトリ組込み（`--adapter gcu3`、C10 — 隔離事前点検 → Sol/PM 承認 → 切替設置）
1. **隔離済み試用 checkout での事前点検**（本番製品ツリー無変更、`verify_on_vm.sh` は事前点検用であり切替承認そのものではない）：
```bash
# 例: /tmp/trial_product_checkout 等の隔離コピー上で事前点検を実施
bash scripts/install_symlinks.sh --product-root /tmp/trial_product_checkout --adapter gcu3
bash scripts/verify_on_vm.sh --adapter gcu3 --product-root /tmp/trial_product_checkout
```
2. **Sol 確認・PM 切替承認後の本番設置**（PM 承認後のみ製品側設置点と常駐サービスを有効化）：
```bash
cd 90_common/devenv-ai-harness
chmod +x scripts/*.sh adapters/gcu3/*.sh .githooks/pre-commit
git config core.hooksPath .githooks
bash scripts/install_symlinks.sh --product-root ../.. --adapter gcu3
mkdir -p ~/.config/systemd/user ~/.config/ai-harness
cp adapters/gcu3/systemd.env.example ~/.config/ai-harness/env
cp systemd/harness-pmo.service systemd/harness-board-watch.service systemd/harness-board-watch.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now harness-pmo.service harness-board-watch.timer
bash scripts/verify_on_vm.sh --adapter gcu3 --product-root ../..
```

## 3. 保護対象境界・ロールバック
- `forbidden_product_prefixes` に列挙されたディレクトリ（GCU3 例：`00_`, `10_`〜`80_`）は `.githooks/pre-commit --adapter <id>` によりコミットを遮断する。
- **コミット分離**：ハーネス改修コミット（submodule 内）と、製品リポジトリ側の設置点／submodule 参照更新コミットは別コミットとする。
- **撤去**：
  ```bash
  bash scripts/install_symlinks.sh --product-root ../.. --adapter gcu3 --remove
  systemctl --user disable --now harness-board-watch.timer harness-pmo.service
  ```
