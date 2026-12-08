#!/usr/bin/env python3
"""Unit and CLI tests for PMO Commit-Triggered Git Status Auto-Refresh (HRN-REQ-043).

Covers:
- test_git_01_initial_generation_and_schema: zero-subprocess fingerprint + initial generation + full JSON schema
- test_git_02_noop_cache_hit_when_no_new_commit: cache hit avoids git subprocesses & file rewrites (warm & cold)
- test_git_03_auto_refresh_on_new_commit: detects new commits in super repo and submodule automatically
- test_git_04_force_manual_sync_via_cli: `pmo.py git-sync [--force]` CLI structured JSON output
- test_git_05_failsafe_invalid_repo_symlink_and_daemon_hook: fail-safe behavior on missing/invalid repo, symlink guard, and daemon integration
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from typing import Any, Dict, List
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import pmo  # noqa: E402

TOP_LEVEL_KEYS = {
    "schema_version",
    "repo_root",
    "checked_at",
    "checked_at_utc",
    "commit_fingerprint",
    "head_count",
    "refresh_trigger",
    "active_branch",
    "overall_summary",
    "repositories",
}

REPO_ENTRY_KEYS = {
    "group",
    "included_in_main",
    "name",
    "url",
    "branch",
    "branch_rev",
    "origin_synced",
    "main_rev",
    "main_synced",
    "tree_state",
    "dirty_count",
    "changed_preview",
    "commit_subject",
    "commit_ts",
    "note",
}

KST_TS_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2} KST$")
UTC_TS_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")
FP_HEX16_RE = re.compile(r"^[0-9a-f]{16}$")


def _run_git(cwd: pathlib.Path, args: List[str]) -> str:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Harness Test")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.invalid")
    env.setdefault("GIT_COMMITTER_NAME", "Harness Test")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.invalid")
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr}")
    return proc.stdout.strip()


def _init_git_repo(repo_dir: pathlib.Path, *, branch: str = "main", initial_file: str = "README.md") -> pathlib.Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _run_git(repo_dir, ["init", "-b", branch])
    _run_git(repo_dir, ["config", "user.name", "Harness Test"])
    _run_git(repo_dir, ["config", "user.email", "test@example.invalid"])
    (repo_dir / initial_file).write_text("initial content\n", encoding="utf-8")
    _run_git(repo_dir, ["add", initial_file])
    _run_git(repo_dir, ["commit", "-m", "chore: initial commit"])
    return repo_dir


class TestPmoGitStatus(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._td.name)
        pmo._PMO_GIT_FINGERPRINT_CACHE.clear()

    def tearDown(self) -> None:
        pmo._PMO_GIT_FINGERPRINT_CACHE.clear()
        self._td.cleanup()

    def _create_super_with_submodule(self) -> tuple[pathlib.Path, pathlib.Path]:
        sub_origin = _init_git_repo(self.tmp / "sub_origin", branch="main", initial_file="sub.txt")
        super_dir = _init_git_repo(self.tmp / "super_repo", branch="main", initial_file="root.txt")
        _run_git(
            super_dir,
            ["-c", "protocol.file.allow=always", "submodule", "add", str(sub_origin), "libs/submod"],
        )
        _run_git(super_dir, ["commit", "-m", "feat: add test submodule"])
        return super_dir, super_dir / "libs" / "submod"

    def test_git_01_initial_generation_and_schema(self) -> None:
        super_dir, sub_dir = self._create_super_with_submodule()
        cfg_dir = self.tmp / "config"

        # Add an uncommitted file in super repo so dirty_count / changed_preview are exercised
        (super_dir / "untracked.txt").write_text("pending\n", encoding="utf-8")

        # 1) compute_git_commit_fingerprint MUST NOT spawn any git subprocess
        with mock.patch.object(pmo.subprocess, "run", side_effect=AssertionError("subprocess forbidden")):
            fp = pmo.compute_git_commit_fingerprint(super_dir)
        self.assertTrue(fp["ok"])
        self.assertRegex(fp["fingerprint"], FP_HEX16_RE)
        self.assertEqual(fp["head_count"], 2)
        self.assertIn(".", fp["heads"])
        self.assertIn("libs/submod", fp["heads"])

        # 2) Initial refresh writes atomic pmo-git-status.json with exact schema
        res = pmo.maybe_refresh_pmo_git_status_on_commit(super_dir, cfg_dir, force=False)
        self.assertTrue(res["ok"])
        self.assertTrue(res["refreshed"])
        self.assertEqual(res["refresh_trigger"], "pmo_snapshot")
        self.assertEqual(res["commit_fingerprint"], fp["fingerprint"])
        self.assertEqual(res["head_count"], 2)
        self.assertEqual(res["repository_count"], 2)

        out_file = cfg_dir / "pmo-git-status.json"
        self.assertTrue(out_file.is_file())
        self.assertEqual(list(cfg_dir.glob("*.tmp.*")), [])

        doc: Dict[str, Any] = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertEqual(set(doc.keys()), TOP_LEVEL_KEYS)
        self.assertEqual(doc["schema_version"], "1.0")
        self.assertEqual(doc["repo_root"], str(super_dir.resolve()))
        self.assertRegex(doc["checked_at"], KST_TS_RE)
        self.assertRegex(doc["checked_at_utc"], UTC_TS_RE)
        self.assertEqual(doc["commit_fingerprint"], fp["fingerprint"])
        self.assertEqual(doc["head_count"], 2)
        self.assertEqual(doc["refresh_trigger"], "pmo_snapshot")
        self.assertEqual(doc["active_branch"], "main")
        self.assertIsInstance(doc["overall_summary"], str)
        self.assertTrue(len(doc["overall_summary"]) > 0)
        self.assertEqual(len(doc["repositories"]), 2)

        for entry in doc["repositories"]:
            self.assertEqual(set(entry.keys()), REPO_ENTRY_KEYS)

        super_entry = doc["repositories"][0]
        self.assertEqual(super_entry["group"], "Super")
        self.assertEqual(super_entry["name"], ". (super)")
        self.assertTrue(super_entry["included_in_main"])
        self.assertEqual(super_entry["tree_state"], "dirty")
        self.assertEqual(super_entry["dirty_count"], 1)
        self.assertIn("?? untracked.txt", super_entry["changed_preview"])
        self.assertEqual(super_entry["commit_subject"], "feat: add test submodule")

        sub_entry = doc["repositories"][1]
        self.assertEqual(sub_entry["name"], "libs/submod")
        self.assertTrue(sub_entry["included_in_main"])
        self.assertEqual(sub_entry["tree_state"], "clean")
        self.assertEqual(sub_entry["dirty_count"], 0)
        self.assertEqual(sub_entry["commit_subject"], "chore: initial commit")
        self.assertTrue(sub_dir.is_dir())

    def test_git_02_noop_cache_hit_when_no_new_commit(self) -> None:
        repo_dir = _init_git_repo(self.tmp / "repo_noop")
        cfg_dir = self.tmp / "config"

        first = pmo.maybe_refresh_pmo_git_status_on_commit(repo_dir, cfg_dir, force=False)
        self.assertTrue(first["ok"])
        self.assertTrue(first["refreshed"])

        out_file = cfg_dir / "pmo-git-status.json"
        before_stat = out_file.stat()
        before_bytes = out_file.read_bytes()

        # Warm in-memory cache hit: neither collect_pmo_git_status nor subprocess.run may execute
        with mock.patch.object(pmo, "collect_pmo_git_status", side_effect=AssertionError("should not collect")), \
             mock.patch.object(pmo.subprocess, "run", side_effect=AssertionError("should not run git")):
            second = pmo.maybe_refresh_pmo_git_status_on_commit(repo_dir, cfg_dir, force=False)
        self.assertTrue(second["ok"])
        self.assertFalse(second["refreshed"])
        self.assertEqual(second["reason"], "commit_fingerprint_unchanged")
        self.assertEqual(second["commit_fingerprint"], first["commit_fingerprint"])
        self.assertEqual(out_file.stat().st_mtime_ns, before_stat.st_mtime_ns)
        self.assertEqual(out_file.read_bytes(), before_bytes)

        # Cold process cache (persisted JSON fallback): still zero git subprocesses & zero rewrites
        pmo._PMO_GIT_FINGERPRINT_CACHE.clear()
        with mock.patch.object(pmo, "collect_pmo_git_status", side_effect=AssertionError("should not collect")), \
             mock.patch.object(pmo.subprocess, "run", side_effect=AssertionError("should not run git")):
            third = pmo.maybe_refresh_pmo_git_status_on_commit(repo_dir, cfg_dir, force=False)
        self.assertTrue(third["ok"])
        self.assertFalse(third["refreshed"])
        self.assertEqual(third["reason"], "commit_fingerprint_unchanged")
        self.assertEqual(out_file.read_bytes(), before_bytes)

    def test_git_03_auto_refresh_on_new_commit(self) -> None:
        super_dir, sub_dir = self._create_super_with_submodule()
        cfg_dir = self.tmp / "config"

        initial = pmo.maybe_refresh_pmo_git_status_on_commit(super_dir, cfg_dir, force=False)
        self.assertTrue(initial["refreshed"])
        fp0 = initial["commit_fingerprint"]

        # 1) New commit in super repo triggers automatic refresh
        (super_dir / "root.txt").write_text("second version\n", encoding="utf-8")
        _run_git(super_dir, ["add", "root.txt"])
        _run_git(super_dir, ["commit", "-m", "feat: second super commit"])

        after_super = pmo.maybe_refresh_pmo_git_status_on_commit(super_dir, cfg_dir, force=False)
        self.assertTrue(after_super["ok"])
        self.assertTrue(after_super["refreshed"])
        self.assertEqual(after_super["refresh_trigger"], "pmo_commit_detected")
        self.assertNotEqual(after_super["commit_fingerprint"], fp0)

        doc1 = json.loads((cfg_dir / "pmo-git-status.json").read_text(encoding="utf-8"))
        self.assertEqual(doc1["refresh_trigger"], "pmo_commit_detected")
        self.assertEqual(doc1["repositories"][0]["commit_subject"], "feat: second super commit")

        # 2) New commit inside submodule also changes fingerprint and triggers refresh
        fp1 = after_super["commit_fingerprint"]
        (sub_dir / "sub.txt").write_text("sub v2\n", encoding="utf-8")
        _run_git(sub_dir, ["add", "sub.txt"])
        _run_git(sub_dir, ["commit", "-m", "fix: submodule update"])

        after_sub = pmo.maybe_refresh_pmo_git_status_on_commit(super_dir, cfg_dir, force=False)
        self.assertTrue(after_sub["ok"])
        self.assertTrue(after_sub["refreshed"])
        self.assertEqual(after_sub["refresh_trigger"], "pmo_commit_detected")
        self.assertNotEqual(after_sub["commit_fingerprint"], fp1)

        doc2 = json.loads((cfg_dir / "pmo-git-status.json").read_text(encoding="utf-8"))
        self.assertEqual(doc2["repositories"][1]["commit_subject"], "fix: submodule update")

    def test_git_04_force_manual_sync_via_cli(self) -> None:
        repo_dir = _init_git_repo(self.tmp / "repo_cli")
        cfg_dir = self.tmp / "config_cli"

        # First CLI invocation creates initial snapshot
        p1 = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "pmo.py"),
                "git-sync",
                "--repo-root",
                str(repo_dir),
                "--config-dir",
                str(cfg_dir),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p1.returncode, 0, msg=p1.stderr)
        out1 = json.loads(p1.stdout)
        self.assertTrue(out1["ok"])
        self.assertTrue(out1["refreshed"])
        self.assertEqual(out1["refresh_trigger"], "pmo_snapshot")

        # Second CLI invocation without --force is a cache hit
        p2 = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "pmo.py"),
                "git-sync",
                "--repo-root",
                str(repo_dir),
                "--config-dir",
                str(cfg_dir),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p2.returncode, 0, msg=p2.stderr)
        out2 = json.loads(p2.stdout)
        self.assertTrue(out2["ok"])
        self.assertFalse(out2["refreshed"])
        self.assertEqual(out2["reason"], "commit_fingerprint_unchanged")

        # Third CLI invocation WITH --force refreshes unconditionally with trigger="pmo_manual"
        p3 = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "pmo.py"),
                "git-sync",
                "--repo-root",
                str(repo_dir),
                "--config-dir",
                str(cfg_dir),
                "--force",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p3.returncode, 0, msg=p3.stderr)
        out3 = json.loads(p3.stdout)
        self.assertTrue(out3["ok"])
        self.assertTrue(out3["refreshed"])
        self.assertEqual(out3["refresh_trigger"], "pmo_manual")
        disk_doc = json.loads((cfg_dir / "pmo-git-status.json").read_text(encoding="utf-8"))
        self.assertEqual(disk_doc["refresh_trigger"], "pmo_manual")

    def test_git_05_failsafe_invalid_repo_symlink_and_daemon_hook(self) -> None:
        cfg_dir = self.tmp / "config_failsafe"
        missing_dir = self.tmp / "does_not_exist"
        non_git_dir = self.tmp / "plain_dir"
        non_git_dir.mkdir()

        # 1) Missing and non-git directories never raise and never create snapshot
        res_missing = pmo.maybe_refresh_pmo_git_status_on_commit(missing_dir, cfg_dir, force=False)
        self.assertFalse(res_missing["ok"])
        self.assertFalse(res_missing["refreshed"])
        self.assertEqual(res_missing["reason"], "not_a_git_repository")
        self.assertFalse((cfg_dir / "pmo-git-status.json").exists())

        res_plain = pmo.maybe_refresh_pmo_git_status_on_commit(non_git_dir, cfg_dir, force=True)
        self.assertFalse(res_plain["ok"])
        self.assertFalse(res_plain["refreshed"])
        self.assertEqual(res_plain["reason"], "not_a_git_repository")

        # 2) CLI returns exit 1 with structured JSON on invalid repo
        p_bad = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "pmo.py"),
                "git-sync",
                "--repo-root",
                str(missing_dir),
                "--config-dir",
                str(cfg_dir),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_bad.returncode, 1)
        bad_payload = json.loads(p_bad.stdout)
        self.assertFalse(bad_payload["ok"])
        self.assertEqual(bad_payload["reason"], "not_a_git_repository")

        # 3) Symlink target defense
        repo_dir = _init_git_repo(self.tmp / "repo_sym")
        if hasattr(os, "symlink"):
            sym_cfg = self.tmp / "cfg_sym"
            sym_cfg.mkdir()
            victim = self.tmp / "victim.json"
            victim.write_text('{"keep": true}\n', encoding="utf-8")
            os.symlink(victim, sym_cfg / "pmo-git-status.json")
            with self.assertRaises(pmo.PmoSymlinkError):
                pmo.write_pmo_git_status_atomic(sym_cfg, {"schema_version": "1.0"})
            res_sym = pmo.maybe_refresh_pmo_git_status_on_commit(repo_dir, sym_cfg, force=True)
            self.assertFalse(res_sym["ok"])
            self.assertEqual(victim.read_text(encoding="utf-8"), '{"keep": true}\n')

        # 4) Daemon --once writes pmo-git-status.json on git repo AND stays fail-safe on non-git dir
        hb_git = self.tmp / "hb_git"
        rc_git = pmo._run_daemon_loop(
            repo_root=REPO_ROOT,
            task_root=repo_dir,
            adapter_id=None,
            isolation_driver="mock-strict",
            worker_cmd="true",
            once=True,
            poll_interval=1.0,
            heartbeat_dir=str(hb_git),
            no_heartbeat=False,
        )
        self.assertEqual(rc_git, 0)
        self.assertTrue((hb_git / "pmo-heartbeat.json").is_file())
        self.assertTrue((hb_git / "pmo-git-status.json").is_file())

        hb_nongit = self.tmp / "hb_nongit"
        rc_nongit = pmo._run_daemon_loop(
            repo_root=REPO_ROOT,
            task_root=non_git_dir,
            adapter_id=None,
            isolation_driver="mock-strict",
            worker_cmd="true",
            once=True,
            poll_interval=1.0,
            heartbeat_dir=str(hb_nongit),
            no_heartbeat=False,
        )
        self.assertEqual(rc_nongit, 0)
        self.assertTrue((hb_nongit / "pmo-heartbeat.json").is_file())
        self.assertFalse((hb_nongit / "pmo-git-status.json").exists())


if __name__ == "__main__":
    unittest.main()
