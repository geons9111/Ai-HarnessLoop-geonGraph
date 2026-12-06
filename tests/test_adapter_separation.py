#!/usr/bin/env python3
"""Adapter Separation Regression Suite — Generic AI Harness Loop Core + adapters/gcu3."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import adapter_loader as al  # noqa: E402
import gcu3  # noqa: E402
import harness  # noqa: E402


def _load_gate4():
    p = REPO_ROOT / ".githooks" / "pre-commit"
    loader = importlib.machinery.SourceFileLoader("gate4_pre_commit_adp_mod", str(p))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestAdapterSeparation(unittest.TestCase):
    def test_adapters_discovered_and_cli_inspectable(self) -> None:
        adapters = al.list_adapters(REPO_ROOT)
        expected_adapters = {
            "default": ("auto", "bwrap_if_available", "manual", "sh", "direct_path"),
            "gcu3": ("linux", "bwrap_required", "systemd_user", "bash", "posix_symlink"),
            "linux-vm": ("linux", "bwrap_required", "systemd_user", "bash", "posix_symlink"),
            "wsl": ("wsl", "bwrap_if_available", "systemd_user_optional", "bash", "posix_symlink"),
            "windows": ("windows", "process_snapshot", "background_python", "powershell", "direct_path"),
        }
        for aid in expected_adapters:
            self.assertIn(aid, adapters)
        self.assertEqual(al.resolve_adapter_id(REPO_ROOT), "default")

        p_list = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "harness.py"), "adapter", "list"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(p_list.returncode, 0, msg=p_list.stderr)
        data_list = json.loads(p_list.stdout)
        self.assertEqual(data_list["active_adapter"], "default")
        for aid in expected_adapters:
            self.assertIn(aid, data_list["adapters"])

        for aid, (exp_os, exp_conf, exp_daemon, exp_shell, exp_sym) in expected_adapters.items():
            p_show = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "harness.py"), "adapter", "show", "--adapter", aid],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_show.returncode, 0, msg=p_show.stderr)
            data_show = json.loads(p_show.stdout)
            self.assertEqual(data_show["adapter_id"], aid)
            rt = data_show.get("runtime", {})
            self.assertEqual(rt.get("os"), exp_os, msg=f"{aid} runtime.os")
            self.assertEqual(rt.get("confinement_mode"), exp_conf, msg=f"{aid} runtime.confinement_mode")
            self.assertEqual(rt.get("daemon_manager"), exp_daemon, msg=f"{aid} runtime.daemon_manager")
            self.assertEqual(rt.get("shell"), exp_shell, msg=f"{aid} runtime.shell")
            self.assertEqual(rt.get("symlink_strategy"), exp_sym, msg=f"{aid} runtime.symlink_strategy")
            if aid == "gcu3":
                self.assertIn("00_", data_show["forbidden_product_prefixes"])
                self.assertIn("adapters/gcu3/check_doxygen_exclusion.py", data_show["post_build_checks"])

    def test_gate4_custom_adapter_isolation_without_core_edits(self) -> None:
        g4 = _load_gate4()

        # Under default adapter, project-specific GCU3 prefixes are not blocked
        ok_def, reasons_def = g4.verify_gate4_commit(REPO_ROOT, staged_files=["00_custom/file.c"], adapter_id="default")
        self.assertTrue(ok_def, reasons_def)

        # Under gcu3 adapter, 00_ prefix is blocked
        ok_gcu3, reasons_gcu3 = g4.verify_gate4_commit(REPO_ROOT, staged_files=["00_custom/file.c"], adapter_id="gcu3")
        self.assertFalse(ok_gcu3)
        self.assertTrue(any("gate4_forbidden_product_path_staged:00_custom/file.c" in r for r in reasons_gcu3))

        # Verify a third temporary project adapter works via adapters/<id>/adapter.yml alone
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        tmp_repo = pathlib.Path(td.name) / "harness"
        for sub in ("README.md", "docs", "templates", "tools", "skills", "config", "adapters"):
            src = REPO_ROOT / sub
            dst = tmp_repo / sub
            if src.is_dir():
                shutil.copytree(src, dst)
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        # Copy scripts needed by check_team_harness hash verification
        shutil.copytree(REPO_ROOT / "scripts", tmp_repo / "scripts")
        custom_dir = tmp_repo / "adapters" / "firmware_x"
        custom_dir.mkdir(parents=True, exist_ok=True)
        (custom_dir / "adapter.yml").write_text(
            yaml.safe_dump({
                "schema_version": "1.0",
                "adapter_id": "firmware_x",
                "display_name": "Firmware X",
                "harness_rel": "tools/ai-harness",
                "forbidden_product_prefixes": ["hal_locked/"],
            }, sort_keys=False),
            encoding="utf-8",
        )
        ok_bad, reasons_bad = g4.verify_gate4_commit(tmp_repo, staged_files=["hal_locked/driver.c"], adapter_id="firmware_x")
        self.assertFalse(ok_bad)
        self.assertTrue(any("gate4_forbidden_product_path_staged:hal_locked/driver.c" in r for r in reasons_bad))
        ok_ok, reasons_ok = g4.verify_gate4_commit(tmp_repo, staged_files=["00_allowed_in_fw_x/app.c"], adapter_id="firmware_x")
        self.assertTrue(ok_ok, reasons_ok)

    def test_gcu3_alias_and_neutral_core_filenames(self) -> None:
        self.assertIs(gcu3.run_tool, harness.run_tool)
        self.assertIs(gcu3.pre_launch_check, harness.pre_launch_check)

        p_alias = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "gcu3.py"), "tool", "list"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(p_alias.returncode, 0, msg=p_alias.stderr)
        tools_data = json.loads(p_alias.stdout)
        self.assertEqual(len(tools_data["tools"]), 7)

        expected_present = [
            "agents/harness-pm.agent.md",
            "agents/harness-jev-sub.agent.md",
            "agents/harness-tool-scout.agent.md",
            ".agents/rules/harness-pm.md",
            "systemd/harness-pmo.service",
            "systemd/harness-board-watch.service",
            "systemd/harness-board-watch.timer",
            "adapters/gcu3/adapter.yml",
            "adapters/gcu3/check_doxygen_exclusion.py",
            "adapters/gcu3/extract_vm_legacy_readonly.sh",
            "adapters/default/adapter.yml",
            "adapters/linux-vm/adapter.yml",
            "adapters/wsl/adapter.yml",
            "adapters/windows/adapter.yml",
            "adapters/windows/pmo.ps1",
            "adapters/windows/verify_on_windows.ps1",
        ]
        for rel in expected_present:
            self.assertTrue((REPO_ROOT / rel).is_file(), msg=f"Missing refactored file: {rel}")

        removed = [
            "agents/gcu3-pm.agent.md",
            "agents/gcu3-jev-sub.agent.md",
            "agents/gcu3-tool-scout.agent.md",
            ".agents/rules/gcu3-pm.md",
            "systemd/gcu3-pmo.service",
            "systemd/gcu3-board-watch.service",
            "systemd/gcu3-board-watch.timer",
            "scripts/check_doxygen_exclusion.py",
            "scripts/extract_vm_legacy_readonly.sh",
        ]
        for rel in removed:
            self.assertFalse((REPO_ROOT / rel).exists(), msg=f"Legacy GCU3 core path still exists: {rel}")


if __name__ == "__main__":
    unittest.main()
