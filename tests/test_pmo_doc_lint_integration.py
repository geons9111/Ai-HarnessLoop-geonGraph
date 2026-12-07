#!/usr/bin/env python3
"""Comprehensive ST unit and fixture tests for PMO single-entrypoint & doc/lint gate integration (§5.1).

Covers all 11 ST cases:
- ST-PMO-01..05
- ST-DOC-01..02
- ST-LINT-01
- ST-ADP-01
- ST-G23-01
- ST-G4-01
"""
from __future__ import annotations

import errno
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import adapter_loader as al  # noqa: E402
import boundary_runner as br  # noqa: E402
import contract_validator as cv  # noqa: E402
import doc_lint_check as dlc  # noqa: E402
import plan_template as pt  # noqa: E402
import pmo  # noqa: E402
import stop_gate as sg  # noqa: E402

STRUCTURED_8_KEYS = {
    "ok",
    "command_outcome",
    "command_id",
    "published_path",
    "reason",
    "warnings",
    "lease_epoch",
    "dispatched",
}


def _make_readonly_writable(func: Any, path: str, _exc_info: Any) -> None:
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
    except OSError:
        pass
    func(path)


def _load_gate4_module() -> Any:
    hook_path = REPO_ROOT / ".githooks" / "pre-commit"
    loader = importlib.machinery.SourceFileLoader("gate4_pre_commit_mod", str(hook_path))
    spec = importlib.util.spec_from_loader("gate4_pre_commit_mod", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _copy_minimal_harness(dst: pathlib.Path) -> pathlib.Path:
    for sub in ("README.md", "docs", "templates", "tools", "config", "adapters", "scripts", ".githooks"):
        src = REPO_ROOT / sub
        target = dst / sub
        if src.is_dir():
            shutil.copytree(
                src,
                target,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
            )
        elif src.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
    (dst / "skills" / "sample-skill").mkdir(parents=True, exist_ok=True)
    (dst / "skills" / "sample-skill" / "SKILL.md").write_text("# Sample Skill\n", encoding="utf-8")
    (dst / "architecture.md").write_text("# Test Architecture\n", encoding="utf-8")
    return dst


def _write_yaml(path: pathlib.Path, doc: Dict[str, Any]) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8", newline="\n")
    return path


def _setup_task(
    root: pathlib.Path,
    task_id: str = "HRN-20261207-101",
    *,
    target_repo_kind: str = "harness_submodule",
    target_git_root: str = "90_common/devenv-ai-harness",
    write_scope: Optional[List[str]] = None,
    plan_version: int = 1,
) -> pathlib.Path:
    tdir = root / ".agents" / ".tasks" / task_id
    tdir.mkdir(parents=True, exist_ok=True)
    scopes = write_scope or ["docs/**"]
    req = {
        "schema_version": "1.0",
        "task_id": task_id,
        "request_version": 1,
        "created_at": "2026-12-07T00:00:00Z",
        "updated_at": "2026-12-07T00:00:00Z",
        "lease_id": "LEASE-20261207T000000Z-pm01",
        "lease_epoch": 1,
        "purpose": "Generic integration test task",
        "target_repo_kind": target_repo_kind,
        "target_git_root": target_git_root,
        "read_scope": ["docs/**"],
        "write_scope": scopes,
        "acceptance": ["All checks pass"],
        "prohibited": ["No out-of-scope edits"],
        "priority": "normal",
        "required_approvals": [],
        "budget": {"max_wall_minutes": 30, "max_runs_total": 8, "max_external_calls": 4},
        "assignments": [
            {
                "assignment_id": "ASG-01",
                "skill_name": "skill-a",
                "objective": "Execute test step",
                "required": True,
                "depends_on": [],
                "write_scope": scopes,
                "budget": {"max_wall_minutes": 30, "max_runs": 4},
            }
        ],
        "answers": [],
    }
    _write_yaml(tdir / "task-request.yml", req)
    pmo.init_task(
        root,
        task_id,
        lease_id="LEASE-20261207T000000Z-pm01",
        holder_client="antigravity",
        holder_session_id="session-001",
    )
    ppath = pt.write_plan_scaffold(root, task_id, "ASG-01", plan_version=plan_version)
    pdoc = cv.load_yaml_strict(ppath)
    pdoc["leader_skill"] = "skill-a"
    pdoc["steps"][0]["write_scope"] = scopes
    pdoc["steps"][0]["expected_artifacts"] = []
    pdoc["steps"][0]["verification"]["checks"] = []
    _write_yaml(ppath, pdoc)
    return tdir


def _make_cmd_doc(
    task_id: str,
    command_id: str,
    *,
    action: str,
    sender_role: str = "pm",
    sender_id: str = "session-001",
    sender_client: Optional[str] = "antigravity",
    lease_id: Optional[str] = "LEASE-20261207T000000Z-pm01",
    lease_epoch: Optional[int] = 1,
    request_version: int = 1,
    target_assignment_id: Optional[str] = None,
    target_step_id: Optional[str] = None,
    expected_result_set_hash: Optional[str] = None,
    payload_ref: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "schema_version": "1.0",
        "command_id": command_id,
        "task_id": task_id,
        "created_at": "2026-12-07T00:05:00Z",
        "sender_role": sender_role,
        "sender_id": sender_id,
        "sender_client": sender_client,
        "lease_id": lease_id,
        "lease_epoch": lease_epoch,
        "action": action,
        "request_version": request_version,
        "target_assignment_id": target_assignment_id,
        "target_step_id": target_step_id,
        "expected_result_set_hash": expected_result_set_hash,
        "payload_ref": payload_ref,
    }


def _handoff_worker_cmd(extra_py: str = "") -> str:
    code = (
        "import os, pathlib, yaml; "
        "tr = pathlib.Path(os.environ['HARNESS_TASK_ROOT']); "
        "tid = os.environ['HARNESS_TASK_ID']; "
        "rid = os.environ['HARNESS_RUN_ID']; "
        "aid = os.environ['HARNESS_ASSIGNMENT_ID']; "
        "sid = os.environ['HARNESS_STEP_ID']; "
        + extra_py
        + "hp = tr / '.agents' / '.tasks' / tid / 'runs' / rid / 'handoff.yml'; "
        "hp.write_text(yaml.safe_dump({'schema_version': '1.0', 'task_id': tid, 'request_version': 1, "
        "'assignment_id': aid, 'step_id': sid, 'run_id': rid, 'claimed_status': 'completed'}), encoding='utf-8')"
    )
    return f'{sys.executable} -c "{code}"'


def _run_pmo_cli(argv: List[str], *, cwd: Optional[pathlib.Path] = None, env: Optional[Dict[str, str]] = None) -> Tuple[int, Dict[str, Any], str]:
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "pmo.py"), *argv],
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    data = json.loads(proc.stdout) if proc.stdout.strip() else {}
    return proc.returncode, data, proc.stderr


class TestPmoDocLintIntegration(unittest.TestCase):
    def _tmp_dir(self) -> pathlib.Path:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(lambda d=td: (shutil.rmtree(d.name, onerror=_make_readonly_writable), d.cleanup()))
        return pathlib.Path(td.name)

    # ------------------------------------------------------------------
    # ST-PMO-01
    # ------------------------------------------------------------------
    def test_st_pmo_01_submit_handover_safety_and_static_contract(self) -> None:
        base = self._tmp_dir()
        task_root = base / "workspace"
        task_root.mkdir()
        task_id = "HRN-20261207-101"
        tdir = _setup_task(task_root, task_id)

        # 1. Relative --command-file resolved against CWD (outside repo/task_root)
        caller_cwd = base / "caller_cwd"
        caller_cwd.mkdir()
        cmd_rel_file = caller_cwd / "CMD-20261207T000500Z-pm01-001.yml"
        _write_yaml(
            cmd_rel_file,
            _make_cmd_doc(
                task_id,
                "CMD-20261207T000500Z-pm01-001",
                action="pause_task",
                payload_ref=f".agents/.tasks/{task_id}/task-request.yml",
            ),
        )
        rc, out, _ = _run_pmo_cli(
            [
                "submit",
                "--repo-root", str(REPO_ROOT),
                "--task-root", str(task_root),
                "--task-id", task_id,
                "--command-file", "CMD-20261207T000500Z-pm01-001.yml",
                "--isolation-driver", "mock-strict",
                "--no-tick",
            ],
            cwd=caller_cwd,
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(set(out.keys()), STRUCTURED_8_KEYS)
        self.assertEqual(out["command_outcome"], "published_only")
        self.assertTrue((tdir / "inbox" / cmd_rel_file.name).is_file())

        # 2. POSIX leaf FIFO, leaf symlink, intermediate symlink -> exit 2 without blocking
        if hasattr(os, "mkfifo"):
            fifo_p = caller_cwd / "CMD-20261207T000501Z-fifo.yml"
            os.mkfifo(fifo_p)
            rc_f, out_f, _ = _run_pmo_cli(
                [
                    "submit", "--repo-root", str(REPO_ROOT), "--task-root", str(task_root),
                    "--task-id", task_id, "--command-file", str(fifo_p), "--no-tick",
                ],
                cwd=caller_cwd,
            )
            self.assertEqual(rc_f, 2, out_f)
            self.assertEqual(set(out_f.keys()), STRUCTURED_8_KEYS)
            self.assertEqual(out_f["command_outcome"], "validation_error")

        sym_leaf = caller_cwd / "CMD-20261207T000502Z-sym.yml"
        os.symlink(cmd_rel_file, sym_leaf)
        rc_sl, out_sl, _ = _run_pmo_cli(
            [
                "submit", "--repo-root", str(REPO_ROOT), "--task-root", str(task_root),
                "--task-id", task_id, "--command-file", sym_leaf.name, "--no-tick",
            ],
            cwd=caller_cwd,
        )
        self.assertEqual(rc_sl, 2, out_sl)

        real_dir = caller_cwd / "real_dir"
        real_dir.mkdir()
        inner_cmd = real_dir / "CMD-20261207T000503Z-inner.yml"
        shutil.copy2(cmd_rel_file, inner_cmd)
        sym_parent = caller_cwd / "sym_parent"
        os.symlink(real_dir, sym_parent)
        rc_sp, out_sp, _ = _run_pmo_cli(
            [
                "submit", "--repo-root", str(REPO_ROOT), "--task-root", str(task_root),
                "--task-id", task_id, "--command-file", "sym_parent/CMD-20261207T000503Z-inner.yml", "--no-tick",
            ],
            cwd=caller_cwd,
        )
        self.assertEqual(rc_sp, 2, out_sp)

        # 3. Simulated Windows junction (st_file_attributes & FILE_ATTRIBUTE_REPARSE_POINT)
        junc_dir = caller_cwd / "junc_dir"
        junc_dir.mkdir()
        junc_file = junc_dir / "CMD-20261207T000504Z-junc.yml"
        shutil.copy2(cmd_rel_file, junc_file)
        real_lstat = os.lstat

        def _fake_lstat(p: Any) -> Any:
            st = real_lstat(p)
            if pathlib.Path(p).name == "junc_dir":
                return SimpleNamespace(
                    st_mode=stat.S_IFDIR | 0o755,
                    st_file_attributes=0x0400,
                    st_reparse_tag=0xA0000003,
                )
            return st

        with mock.patch.object(dlc, "_use_nt_lstat_mode", return_value=True), mock.patch.object(dlc.os, "lstat", side_effect=_fake_lstat):
            rc_j, out_j = pmo.submit_command(
                repo_root=REPO_ROOT,
                task_root=task_root,
                task_id=task_id,
                command_file=str(junc_file),
                no_tick=True,
            )
            self.assertEqual(rc_j, 2, out_j)
            self.assertEqual(out_j["command_outcome"], "validation_error")

        # 4. Symlinked inbox / processed / rejected -> zero external writes & exit 1 runtime_error
        for target_sub in ("inbox", "inbox/processed", "inbox/rejected"):
            ws_s = base / f"ws_sym_{target_sub.replace('/', '_')}"
            ws_s.mkdir()
            td_s = _setup_task(ws_s, task_id)
            ext_dir = base / f"ext_{target_sub.replace('/', '_')}"
            ext_dir.mkdir()
            sub_p = td_s / target_sub
            if sub_p.exists():
                shutil.rmtree(sub_p)
            sub_p.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(ext_dir, sub_p)
            rc_e, out_e = pmo.submit_command(
                repo_root=REPO_ROOT,
                task_root=ws_s,
                task_id=task_id,
                command_file=str(cmd_rel_file),
                isolation_driver="mock-strict",
                no_tick=True,
            )
            self.assertEqual(rc_e, 1, out_e)
            self.assertEqual(out_e["command_outcome"], "runtime_error")
            self.assertEqual(list(ext_dir.iterdir()), [])

        # 5. Uninitialized task, static matrix violations, handover in submit, unknown CLI options, broken YAML adapter
        rc_uninit, out_uninit, _ = _run_pmo_cli(
            [
                "submit", "--repo-root", str(REPO_ROOT), "--task-root", str(task_root),
                "--task-id", "HRN-20261207-999", "--command-file", str(cmd_rel_file), "--no-tick",
            ]
        )
        self.assertEqual(rc_uninit, 2, out_uninit)
        self.assertEqual(set(out_uninit.keys()), STRUCTURED_8_KEYS)

        ho_in_submit = caller_cwd / "CMD-20261207T000505Z-ho.yml"
        _write_yaml(ho_in_submit, _make_cmd_doc(task_id, "CMD-20261207T000505Z-ho", action="handover"))
        rc_ho, out_ho = pmo.submit_command(
            repo_root=REPO_ROOT, task_root=task_root, task_id=task_id, command_file=str(ho_in_submit), no_tick=True
        )
        self.assertEqual(rc_ho, 2, out_ho)
        self.assertIn("handover_requires_dedicated_subcommand", str(out_ho["reason"]))

        rc_unk, out_unk, _ = _run_pmo_cli(
            ["handover", "--task-root", str(task_root), "--task-id", task_id, "--notes", "bad"]
        )
        self.assertEqual(rc_unk, 2, out_unk)
        self.assertEqual(set(out_unk.keys()), STRUCTURED_8_KEYS)
        self.assertEqual(out_unk["command_outcome"], "validation_error")

        bad_harness = _copy_minimal_harness(base / "bad_harness")
        bad_adp_dir = bad_harness / "adapters" / "broken_yml"
        bad_adp_dir.mkdir(parents=True)
        (bad_adp_dir / "adapter.yml").write_text("schema_version: [unclosed\n", encoding="utf-8")
        cmd2 = caller_cwd / "CMD-20261207T000506Z-pm01-002.yml"
        _write_yaml(
            cmd2,
            _make_cmd_doc(
                task_id, "CMD-20261207T000506Z-pm01-002", action="pause_task",
                payload_ref=f".agents/.tasks/{task_id}/task-request.yml",
            ),
        )
        rc_ba, out_ba = pmo.submit_command(
            repo_root=bad_harness, task_root=task_root, task_id=task_id,
            command_file=str(cmd2), adapter_id="broken_yml", no_tick=True,
        )
        self.assertEqual(rc_ba, 2, out_ba)
        self.assertEqual(out_ba["command_outcome"], "validation_error")

        # 6. submit --no-tick failing lease/precondition -> rejected/ + exit 1; handover --no-tick -> published_only + exit 0
        stale_cmd = caller_cwd / "CMD-20261207T000507Z-stale.yml"
        _write_yaml(
            stale_cmd,
            _make_cmd_doc(
                task_id, "CMD-20261207T000507Z-stale", action="pause_task",
                lease_epoch=99, payload_ref=f".agents/.tasks/{task_id}/task-request.yml",
            ),
        )
        rc_st, out_st = pmo.submit_command(
            repo_root=REPO_ROOT, task_root=task_root, task_id=task_id,
            command_file=str(stale_cmd), isolation_driver="mock-strict", no_tick=True,
        )
        self.assertEqual(rc_st, 1, out_st)
        self.assertEqual(out_st["command_outcome"], "rejected")
        self.assertFalse((tdir / "inbox" / stale_cmd.name).exists())
        self.assertTrue((tdir / "inbox" / "rejected" / stale_cmd.name).is_file())

        rc_hnt, out_hnt = pmo.handover_command(
            repo_root=REPO_ROOT, task_root=task_root, task_id=task_id,
            client="github_copilot", session_id="cop-02", no_tick=True,
        )
        self.assertEqual(rc_hnt, 0, out_hnt)
        self.assertEqual(out_hnt["command_outcome"], "published_only")
        self.assertTrue(pathlib.Path(str(out_hnt["published_path"])).is_file())

    # ------------------------------------------------------------------
    # ST-PMO-02
    # ------------------------------------------------------------------
    def test_st_pmo_02_atomic_link_and_batch_dryrun(self) -> None:
        base = self._tmp_dir()
        task_id = "HRN-20261207-102"

        # 1. os.link publish: no .part left, conflict -> exit 3, unsupported FS -> exit 1
        ws1 = base / "ws1"
        ws1.mkdir()
        tdir1 = _setup_task(ws1, task_id)
        cmd_p = base / "CMD-20261207T001000Z-pm01-001.yml"
        _write_yaml(
            cmd_p,
            _make_cmd_doc(
                task_id, "CMD-20261207T001000Z-pm01-001", action="pause_task",
                payload_ref=f".agents/.tasks/{task_id}/task-request.yml",
            ),
        )
        rc1, out1 = pmo.submit_command(
            repo_root=REPO_ROOT, task_root=ws1, task_id=task_id,
            command_file=str(cmd_p), isolation_driver="mock-strict", no_tick=True,
        )
        self.assertEqual(rc1, 0, out1)
        self.assertEqual([p.name for p in (tdir1 / "inbox").glob("*.part")], [])

        rc_dup, out_dup = pmo.submit_command(
            repo_root=REPO_ROOT, task_root=ws1, task_id=task_id,
            command_file=str(cmd_p), isolation_driver="mock-strict", no_tick=True,
        )
        self.assertEqual(rc_dup, 3, out_dup)
        self.assertEqual(out_dup["command_outcome"], "conflict_refused")

        cmd_p2 = base / "CMD-20261207T001001Z-pm01-002.yml"
        _write_yaml(
            cmd_p2,
            _make_cmd_doc(
                task_id, "CMD-20261207T001001Z-pm01-002", action="pause_task",
                payload_ref=f".agents/.tasks/{task_id}/task-request.yml",
            ),
        )
        with mock.patch.object(pmo.os, "link", side_effect=OSError(errno.EOPNOTSUPP, "no hardlink")):
            rc_fs, out_fs = pmo.submit_command(
                repo_root=REPO_ROOT, task_root=ws1, task_id=task_id,
                command_file=str(cmd_p2), isolation_driver="mock-strict", no_tick=True,
            )
        self.assertEqual(rc_fs, 1, out_fs)
        self.assertEqual(out_fs["command_outcome"], "runtime_error")
        self.assertIn("atomic_publish_unsupported_filesystem", str(out_fs["reason"]))

        # CR1-002 regression: os.write ENOSPC during atomic publish must still unlink .part temp file
        orig_os_write = os.write

        def _enospc_on_part(fd: int, data: Any) -> int:
            if isinstance(data, memoryview):
                raise OSError(errno.ENOSPC, "no space left on device")
            return orig_os_write(fd, data)

        with mock.patch.object(pmo.os, "write", side_effect=_enospc_on_part):
            rc_enospc, out_enospc = pmo.submit_command(
                repo_root=REPO_ROOT, task_root=ws1, task_id=task_id,
                command_file=str(cmd_p2), isolation_driver="mock-strict", no_tick=True,
            )
        self.assertEqual(rc_enospc, 1, out_enospc)
        self.assertEqual(out_enospc["command_outcome"], "runtime_error")
        self.assertEqual([p.name for p in (tdir1 / "inbox").glob("*.part")], [])

        # 2. Branch (a): 00-fifo.yml + 01-broken.yml + 02-unknown-asg.yml + 03-valid-pause.yml -> worker-less tick
        ws_a = base / "ws_a"
        ws_a.mkdir()
        tdir_a = _setup_task(ws_a, task_id)
        inbox_a = tdir_a / "inbox"
        if hasattr(os, "mkfifo"):
            os.mkfifo(inbox_a / "00-fifo.yml")
        (inbox_a / "01-broken.yml").write_text("broken: [yaml\n", encoding="utf-8")
        _write_yaml(
            inbox_a / "02-unknown-asg.yml",
            _make_cmd_doc(
                task_id, "CMD-20261207T001002Z-ldr-001", action="run_step",
                sender_role="skill_leader", sender_id="ldr-01",
                sender_client=None, lease_id=None, lease_epoch=None,
                target_assignment_id="ASG-99", target_step_id="STEP-01",
            ),
        )
        _write_yaml(
            inbox_a / "03-valid-pause.yml",
            _make_cmd_doc(
                task_id, "CMD-20261207T001003Z-pm01-003", action="pause_task",
                payload_ref=f".agents/.tasks/{task_id}/task-request.yml",
            ),
        )
        clean_env = {k: v for k, v in os.environ.items() if k != "HARNESS_WORKER_CMD"}
        rc_ta, out_ta, err_ta = _run_pmo_cli(
            [
                "tick", "--repo-root", str(REPO_ROOT), "--task-root", str(ws_a),
                "--task-id", task_id, "--isolation-driver", "mock-strict",
            ],
            env=clean_env,
        )
        self.assertEqual(rc_ta, 0, f"{out_ta} / {err_ta}")
        self.assertEqual(cv.load_yaml_strict(tdir_a / "status.yml")["task_status"], "waiting_human")
        self.assertTrue((inbox_a / "rejected" / "01-broken.yml").is_file())
        self.assertTrue((inbox_a / "rejected" / "02-unknown-asg.yml").is_file())
        self.assertTrue((inbox_a / "processed" / "03-valid-pause.yml").is_file())

        # 3. Branch (b): 01-submit-plan.yml (plan_version=2) queued -> 02-run-step.yml sync submit (no worker / with worker / --no-tick)
        ws_b = base / "ws_b"
        ws_b.mkdir()
        tdir_b = _setup_task(ws_b, task_id, plan_version=2)
        # status.yml starts with plan_version=1 while task-plan.yml has plan_version=2
        _write_yaml(
            tdir_b / "inbox" / "01-submit-plan.yml",
            _make_cmd_doc(
                task_id, "CMD-20261207T001100Z-ldr-001", action="submit_plan",
                sender_role="skill_leader", sender_id="ldr-01",
                sender_client=None, lease_id=None, lease_epoch=None,
                target_assignment_id="ASG-01",
                payload_ref=f".agents/.tasks/{task_id}/assignments/ASG-01/task-plan.yml",
            ),
        )
        run_step_file = base / "02-run-step.yml"
        _write_yaml(
            run_step_file,
            _make_cmd_doc(
                task_id, "CMD-20261207T001101Z-ldr-002", action="run_step",
                sender_role="skill_leader", sender_id="ldr-01",
                sender_client=None, lease_id=None, lease_epoch=None,
                target_assignment_id="ASG-01", target_step_id="STEP-01",
                payload_ref=f".agents/.tasks/{task_id}/assignments/ASG-01/task-plan.yml",
            ),
        )
        st_before_bytes = (tdir_b / "status.yml").read_bytes()
        ev_before_bytes = (tdir_b / "events.jsonl").read_bytes()
        rc_b_nowork, out_b_nowork, _ = _run_pmo_cli(
            [
                "submit", "--repo-root", str(REPO_ROOT), "--task-root", str(ws_b),
                "--task-id", task_id, "--command-file", str(run_step_file),
                "--isolation-driver", "mock-strict",
            ],
            env=clean_env,
        )
        self.assertEqual(rc_b_nowork, 2, out_b_nowork)
        self.assertEqual(out_b_nowork["reason"], "missing_worker_command_for_dispatch_submit")
        self.assertEqual((tdir_b / "status.yml").read_bytes(), st_before_bytes)
        self.assertEqual((tdir_b / "events.jsonl").read_bytes(), ev_before_bytes)
        self.assertTrue((tdir_b / "inbox" / "01-submit-plan.yml").is_file())
        self.assertFalse((tdir_b / "inbox" / "02-run-step.yml").exists())

        # --no-tick alone rejects against stale status.yml (plan_version 1 vs 2)
        ws_b_nt = base / "ws_b_nt"
        shutil.copytree(ws_b, ws_b_nt)
        rc_b_nt, out_b_nt = pmo.submit_command(
            repo_root=REPO_ROOT, task_root=ws_b_nt, task_id=task_id,
            command_file=str(run_step_file), isolation_driver="mock-strict", no_tick=True,
        )
        self.assertEqual(rc_b_nt, 1, out_b_nt)
        self.assertEqual(out_b_nt["command_outcome"], "rejected")
        self.assertTrue((ws_b_nt / ".agents" / ".tasks" / task_id / "inbox" / "rejected" / "02-run-step.yml").is_file())

        # Sync submit WITH worker consumes both sequentially and dispatches
        rc_b_ok, out_b_ok, err_b_ok = _run_pmo_cli(
            [
                "submit", "--repo-root", str(REPO_ROOT), "--task-root", str(ws_b),
                "--task-id", task_id, "--command-file", str(run_step_file),
                "--isolation-driver", "mock-strict",
                "--worker-cmd", _handoff_worker_cmd(),
            ],
            env=clean_env,
        )
        self.assertEqual(rc_b_ok, 0, f"{out_b_ok} / {err_b_ok}")
        self.assertEqual(out_b_ok["command_outcome"], "accepted")
        self.assertEqual(len(out_b_ok["dispatched"]), 1)
        self.assertEqual(out_b_ok["dispatched"][0]["run_status"], "passed")

        # 4. Branch (c): run_step -> execute_gate3 (corrupt check JSON) -> abort_task without worker
        ws_c = base / "ws_c"
        pos1 = REPO_ROOT / "tests" / "fixtures" / "pos_01_complete"
        shutil.copytree(pos1, ws_c)
        c_tid = "HRN-20261206-001"
        tdir_c = ws_c / ".agents" / ".tasks" / c_tid
        # Reset task_status to running and corrupt the check json on disk
        st_c = cv.load_yaml_strict(tdir_c / "status.yml")
        st_c["task_status"] = "running"
        st_c["processed_command_ids"] = []
        st_c["reserved_attempts"] = {}
        st_c["gate3_latest"] = None
        rs_hash = st_c["current_result_set"]["result_set_hash"]
        _write_yaml(tdir_c / "status.yml", st_c)
        corrupt_chk = tdir_c / "runs" / "RUN-001" / "checks" / "scope_and_lint.check.json"
        corrupt_chk.write_text("{CORRUPT_JSON", encoding="utf-8")

        inbox_c = tdir_c / "inbox"
        inbox_c.mkdir(exist_ok=True)
        for old_f in list(inbox_c.glob("*.yml")):
            old_f.unlink()
        _write_yaml(
            inbox_c / "01-run-step.yml",
            _make_cmd_doc(
                c_tid, "CMD-20261207T001201Z-ldr-001", action="run_step",
                sender_role="skill_leader", sender_id="ldr-01",
                sender_client=None, lease_id=None, lease_epoch=None,
                target_assignment_id="ASG-01", target_step_id="STEP-01",
                payload_ref=f".agents/.tasks/{c_tid}/assignments/ASG-01/task-plan.yml",
            ),
        )
        _write_yaml(
            inbox_c / "02-execute-gate3.yml",
            _make_cmd_doc(
                c_tid, "CMD-20261207T001202Z-pm01-002", action="execute_gate3",
                lease_id=st_c["pm_lease"]["lease_id"],
                lease_epoch=st_c["pm_lease"]["lease_epoch"],
                sender_id=st_c["pm_lease"]["holder_session_id"],
                sender_client=st_c["pm_lease"]["holder_client"],
                expected_result_set_hash=rs_hash,
                payload_ref=f".agents/.tasks/{c_tid}/status.yml",
            ),
        )
        abort_file = base / "03-abort-task.yml"
        _write_yaml(
            abort_file,
            _make_cmd_doc(
                c_tid, "CMD-20261207T001203Z-pm01-003", action="abort_task",
                lease_id=st_c["pm_lease"]["lease_id"],
                lease_epoch=st_c["pm_lease"]["lease_epoch"],
                sender_id=st_c["pm_lease"]["holder_session_id"],
                sender_client=st_c["pm_lease"]["holder_client"],
                payload_ref=f".agents/.tasks/{c_tid}/task-request.yml",
            ),
        )
        st_c_before = (tdir_c / "status.yml").read_bytes()
        # Worker-less sync submit of 03-abort-task.yml MUST refuse without committing 01-run-step.yml
        rc_c_sub, out_c_sub, _ = _run_pmo_cli(
            [
                "submit", "--repo-root", str(REPO_ROOT), "--task-root", str(ws_c),
                "--task-id", c_tid, "--command-file", str(abort_file),
                "--isolation-driver", "mock-strict",
            ],
            env=clean_env,
        )
        self.assertEqual(rc_c_sub, 2, out_c_sub)
        self.assertEqual(out_c_sub["reason"], "missing_worker_command_for_dispatch_submit")
        self.assertEqual((tdir_c / "status.yml").read_bytes(), st_c_before)

        # Worker-less tick with 03-abort-task.yml in inbox also refuses at cutoff without mutating status.yml
        shutil.copy2(abort_file, inbox_c / "03-abort-task.yml")
        proc_tick = subprocess.run(
            [
                sys.executable, str(SCRIPTS_DIR / "pmo.py"), "tick",
                "--repo-root", str(REPO_ROOT), "--task-root", str(ws_c),
                "--task-id", c_tid, "--isolation-driver", "mock-strict",
            ],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(proc_tick.returncode, 0)
        self.assertIn("missing_worker_command_for_dispatch", proc_tick.stderr)
        self.assertEqual((tdir_c / "status.yml").read_bytes(), st_c_before)

        # 5. CR1-001 regression: request_complete failing 6-condition check (judgment mismatch) followed by run_step
        ws_d = base / "ws_d_cr1001"
        shutil.copytree(pos1, ws_d)
        tdir_d = ws_d / ".agents" / ".tasks" / c_tid
        st_d = cv.load_yaml_strict(tdir_d / "status.yml")
        st_d["task_status"] = "running"
        st_d["processed_command_ids"] = []
        st_d["reserved_attempts"] = {}
        rs_hash_d = st_d["current_result_set"]["result_set_hash"]
        _write_yaml(tdir_d / "status.yml", st_d)
        # Break judgment.yml gate3_evidence_id so Condition 4 fails even though gate3_latest is pass and files exist
        jdg_d = cv.load_yaml_strict(tdir_d / "judgment.yml")
        jdg_d["gate3_evidence_id"] = "GATE3-MISMATCH-9999"
        _write_yaml(tdir_d / "judgment.yml", jdg_d)
        inbox_d = tdir_d / "inbox"
        for old_f in list(inbox_d.glob("*.yml")):
            old_f.unlink()
        _write_yaml(
            inbox_d / "01-request-complete.yml",
            _make_cmd_doc(
                c_tid, "CMD-20261207T001301Z-pm01-001", action="request_complete",
                lease_id=st_d["pm_lease"]["lease_id"],
                lease_epoch=st_d["pm_lease"]["lease_epoch"],
                sender_id=st_d["pm_lease"]["holder_session_id"],
                sender_client=st_d["pm_lease"]["holder_client"],
                expected_result_set_hash=rs_hash_d,
                payload_ref=f".agents/.tasks/{c_tid}/judgment.yml",
            ),
        )
        run_after_comp = base / "02-run-step-after-comp.yml"
        _write_yaml(
            run_after_comp,
            _make_cmd_doc(
                c_tid, "CMD-20261207T001302Z-ldr-002", action="run_step",
                sender_role="skill_leader", sender_id="ldr-01",
                sender_client=None, lease_id=None, lease_epoch=None,
                target_assignment_id="ASG-01", target_step_id="STEP-01",
                payload_ref=f".agents/.tasks/{c_tid}/assignments/ASG-01/task-plan.yml",
            ),
        )
        st_d_before = (tdir_d / "status.yml").read_bytes()
        rc_d_sub, out_d_sub, _ = _run_pmo_cli(
            [
                "submit", "--repo-root", str(REPO_ROOT), "--task-root", str(ws_d),
                "--task-id", c_tid, "--command-file", str(run_after_comp),
                "--isolation-driver", "mock-strict",
            ],
            env=clean_env,
        )
        self.assertEqual(rc_d_sub, 2, out_d_sub)
        self.assertEqual(out_d_sub["reason"], "missing_worker_command_for_dispatch_submit")
        self.assertEqual((tdir_d / "status.yml").read_bytes(), st_d_before)

    # ------------------------------------------------------------------
    # ST-PMO-03
    # ------------------------------------------------------------------
    def test_st_pmo_03_duplicates_and_non_overwrite_archive(self) -> None:
        base = self._tmp_dir()
        task_id = "HRN-20261207-103"
        tdir = _setup_task(base, task_id)
        inbox = tdir / "inbox"

        # Producer duplicate -> exit 3
        c1 = base / "CMD-20261207T001500Z-dup.yml"
        _write_yaml(
            c1,
            _make_cmd_doc(
                task_id, "CMD-20261207T001500Z-dup", action="pause_task",
                payload_ref=f".agents/.tasks/{task_id}/task-request.yml",
            ),
        )
        rc1, out1 = pmo.submit_command(
            repo_root=REPO_ROOT, task_root=base, task_id=task_id,
            command_file=str(c1), isolation_driver="mock-strict", no_tick=True,
        )
        self.assertEqual(rc1, 0, out1)
        # Different filename, same command_id -> exit 3
        c1_alias = base / "alias-dup.yml"
        shutil.copy2(c1, c1_alias)
        rc_dup, out_dup = pmo.submit_command(
            repo_root=REPO_ROOT, task_root=base, task_id=task_id,
            command_file=str(c1_alias), isolation_driver="mock-strict", no_tick=True,
        )
        self.assertEqual(rc_dup, 3, out_dup)
        self.assertEqual(out_dup["command_outcome"], "conflict_refused")

        # Consumer same-batch duplicate (two filenames, identical command_id)
        (inbox / c1.name).unlink()
        same_cid = "CMD-20261207T001501Z-batchdup"
        doc_dup = _make_cmd_doc(
            task_id, same_cid, action="pause_task",
            payload_ref=f".agents/.tasks/{task_id}/task-request.yml",
        )
        _write_yaml(inbox / "01-first.yml", doc_dup)
        _write_yaml(inbox / "02-second.yml", doc_dup)
        outs = pmo.process_inbox(base, REPO_ROOT, task_id)
        self.assertEqual(len(outs), 2)
        self.assertTrue(outs[0]["accepted"])
        self.assertFalse(outs[1]["accepted"])
        self.assertEqual(outs[1]["reason"], "duplicate_command_ignored")
        self.assertTrue((inbox / "processed" / "01-first.yml").is_file())
        self.assertTrue((inbox / "processed" / "02-second.yml").is_file())

        # Non-overwrite archive when same filename already exists in processed/
        orig_marker = (inbox / "processed" / "01-first.yml").read_text(encoding="utf-8")
        _write_yaml(
            inbox / "01-first.yml",
            _make_cmd_doc(
                task_id, "CMD-20261207T001502Z-third", action="resume_task",
                payload_ref=f".agents/.tasks/{task_id}/task-request.yml",
            ),
        )
        pmo.process_inbox(base, REPO_ROOT, task_id)
        self.assertEqual((inbox / "processed" / "01-first.yml").read_text(encoding="utf-8"), orig_marker)
        dup_archived = list((inbox / "processed").glob("01-first.dup-*.yml"))
        self.assertEqual(len(dup_archived), 1)

    # ------------------------------------------------------------------
    # ST-PMO-04
    # ------------------------------------------------------------------
    def test_st_pmo_04_handover_sync_and_should_dispatch_lock_boundary(self) -> None:
        base = self._tmp_dir()
        task_id = "HRN-20261207-104"
        tdir = _setup_task(base, task_id)
        clean_env = {k: v for k, v in os.environ.items() if k != "HARNESS_WORKER_CMD"}

        # Seed one PM-authorized reservation and one independent skill_leader reservation
        st = cv.load_yaml_strict(tdir / "status.yml")
        st["reserved_attempts"] = {
            "ASG-01:STEP-01:1:1": {
                "run_id": "RUN-001", "state": "reserved", "command_id": "CMD-20261207T000100Z-pm1",
                "request_version": 1, "authorized_by_role": "pm",
                "lease_id": "LEASE-20261207T000000Z-pm01", "lease_epoch": 1,
                "sender_id": "session-001", "sender_client": "antigravity",
                "leader_skill": None, "assignment_id": "ASG-01", "plan_version": 1,
                "run_token": f"{task_id}:RUN-001", "reserved_at": "2026-12-07T00:01:00Z",
                "dispatched_at": None, "worker_ref": None,
            },
            "ASG-01:STEP-01:1:2": {
                "run_id": "RUN-002", "state": "reserved", "command_id": "CMD-20261207T000101Z-ldr1",
                "request_version": 1, "authorized_by_role": "skill_leader",
                "lease_id": None, "lease_epoch": None, "sender_id": None, "sender_client": None,
                "leader_skill": "skill-a", "assignment_id": "ASG-01", "plan_version": 1,
                "run_token": f"{task_id}:RUN-002", "reserved_at": "2026-12-07T00:01:01Z",
                "dispatched_at": None, "worker_ref": None,
            },
        }
        _write_yaml(tdir / "status.yml", st)

        # 1. Sync handover without worker -> lease_epoch=2, PM resv cancelled, leader resv preserved
        rc_h, out_h, err_h = _run_pmo_cli(
            [
                "handover", "--repo-root", str(REPO_ROOT), "--task-root", str(base),
                "--task-id", task_id, "--client", "github_copilot", "--session-id", "session-002",
            ],
            env=clean_env,
        )
        self.assertEqual(rc_h, 0, f"{out_h} / {err_h}")
        self.assertEqual(out_h["command_outcome"], "accepted")
        self.assertEqual(out_h["lease_epoch"], 2)
        self.assertEqual(out_h["dispatched"], [])
        st2 = cv.load_yaml_strict(tdir / "status.yml")
        self.assertEqual(st2["reserved_attempts"]["ASG-01:STEP-01:1:1"]["state"], "cancelled")
        self.assertEqual(st2["reserved_attempts"]["ASG-01:STEP-01:1:2"]["state"], "reserved")

        # 2. Non-dispatch sync submit with pending reservation + HARNESS_WORKER_CMD fallback -> dispatches
        pause_f = base / "CMD-20261207T002000Z-pm02-001.yml"
        _write_yaml(
            pause_f,
            _make_cmd_doc(
                task_id, "CMD-20261207T002000Z-pm02-001", action="resume_task",
                sender_id="session-002", sender_client="github_copilot",
                lease_id=st2["pm_lease"]["lease_id"], lease_epoch=2,
                payload_ref=f".agents/.tasks/{task_id}/task-request.yml",
            ),
        )
        env_with_worker = dict(clean_env)
        env_with_worker["HARNESS_WORKER_CMD"] = _handoff_worker_cmd()
        rc_s, out_s, err_s = _run_pmo_cli(
            [
                "submit", "--repo-root", str(REPO_ROOT), "--task-root", str(base),
                "--task-id", task_id, "--command-file", str(pause_f),
                "--isolation-driver", "mock-strict",
            ],
            env=env_with_worker,
        )
        self.assertEqual(rc_s, 0, f"{out_s} / {err_s}")
        self.assertEqual(len(out_s["dispatched"]), 1)
        self.assertEqual(out_s["dispatched"][0]["run_id"], "RUN-002")

        # 3. Locked should_dispatch==False vs concurrent post-lock reservation race
        pause_f2 = base / "CMD-20261207T002001Z-pm02-002.yml"
        _write_yaml(
            pause_f2,
            _make_cmd_doc(
                task_id, "CMD-20261207T002001Z-pm02-002", action="pause_task",
                sender_id="session-002", sender_client="github_copilot",
                lease_id=st2["pm_lease"]["lease_id"], lease_epoch=2,
                payload_ref=f".agents/.tasks/{task_id}/task-request.yml",
            ),
        )
        orig_proc = pmo._process_inbox_locked

        def _proc_then_inject_after(*args: Any, **kwargs: Any) -> Tuple[List[Dict[str, Any]], bool]:
            outs, sd = orig_proc(*args, **kwargs)
            self.assertFalse(sd)
            # Simulate another writer adding a reservation right after lock release
            st_cur = cv.load_yaml_strict(tdir / "status.yml")
            st_cur["reserved_attempts"]["ASG-01:STEP-01:1:99"] = {
                "run_id": "RUN-099", "state": "reserved", "command_id": "CMD-20261207T002002Z-late",
                "request_version": 1, "authorized_by_role": "skill_leader",
                "lease_id": None, "lease_epoch": None, "sender_id": None, "sender_client": None,
                "leader_skill": "skill-a", "assignment_id": "ASG-01", "plan_version": 1,
                "run_token": f"{task_id}:RUN-099", "reserved_at": "2026-12-07T00:02:00Z",
                "dispatched_at": None, "worker_ref": None,
            }
            _write_yaml(tdir / "status.yml", st_cur)
            return outs, sd

        with mock.patch.object(pmo, "_process_inbox_locked", side_effect=_proc_then_inject_after), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HARNESS_WORKER_CMD", None)
            rc_r, out_r = pmo.submit_command(
                repo_root=REPO_ROOT, task_root=base, task_id=task_id,
                command_file=str(pause_f2), isolation_driver="mock-strict", worker_cmd=None,
            )
        self.assertEqual(rc_r, 0, out_r)
        self.assertEqual(out_r["dispatched"], [])

        # 4. process_inbox public return type preserved as List[Dict]
        ret = pmo.process_inbox(base, REPO_ROOT, task_id)
        self.assertIsInstance(ret, list)

    # ------------------------------------------------------------------
    # ST-PMO-05
    # ------------------------------------------------------------------
    def test_st_pmo_05_pmo_sh_wrapper(self) -> None:
        if os.name == "nt" or not shutil.which("bash"):
            self.skipTest("bash required for ST-PMO-05")
        base = self._tmp_dir()
        task_id = "HRN-20261207-105"
        _setup_task(base, task_id)
        ext_cwd = base / "outside_cwd"
        ext_cwd.mkdir()

        pmo_sh = str(SCRIPTS_DIR / "pmo.sh")
        clean_env = {k: v for k, v in os.environ.items() if k != "HARNESS_WORKER_CMD"}

        # wait from outside CWD
        p_w = subprocess.run(
            ["bash", pmo_sh, "wait", "--task-root", str(base), "--task-id", task_id, "--session-id", "session-001"],
            cwd=str(ext_cwd), env=clean_env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(p_w.returncode, 0, p_w.stderr)
        self.assertTrue(json.loads(p_w.stdout)["ok"])

        # handover from outside CWD
        p_h = subprocess.run(
            [
                "bash", pmo_sh, "handover", "--task-root", str(base), "--task-id", task_id,
                "--client", "github_copilot", "--session-id", "session-002",
            ],
            cwd=str(ext_cwd), env=clean_env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(p_h.returncode, 0, p_h.stderr)
        ho_json = json.loads(p_h.stdout)
        self.assertEqual(ho_json["command_outcome"], "accepted")
        self.assertEqual(ho_json["lease_epoch"], 2)

        # submit with relative --command-file and HARNESS_WORKER_CMD fallback
        st = cv.load_yaml_strict(base / ".agents" / ".tasks" / task_id / "status.yml")
        rel_cmd = ext_cwd / "CMD-20261207T002500Z-pm02-001.yml"
        _write_yaml(
            rel_cmd,
            _make_cmd_doc(
                task_id, "CMD-20261207T002500Z-pm02-001", action="pause_task",
                sender_id="session-002", sender_client="github_copilot",
                lease_id=st["pm_lease"]["lease_id"], lease_epoch=2,
                payload_ref=f".agents/.tasks/{task_id}/task-request.yml",
            ),
        )
        env_w = dict(clean_env)
        env_w["HARNESS_WORKER_CMD"] = _handoff_worker_cmd()
        p_s = subprocess.run(
            [
                "bash", pmo_sh, "submit", "--task-root", str(base), "--task-id", task_id,
                "--command-file", rel_cmd.name, "--isolation-driver", "mock-strict",
            ],
            cwd=str(ext_cwd), env=env_w, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(p_s.returncode, 0, p_s.stderr)
        self.assertEqual(json.loads(p_s.stdout)["command_outcome"], "accepted")

        # Missing value, duplicate option, unknown option -> exit 2
        for bad_args in (
            ["submit", "--task-id"],
            ["submit", "--task-id", task_id, "--task-id", task_id, "--command-file", "x.yml"],
            ["submit", "--task-id", task_id, "--command-file", "x.yml", "--no-tick", "--no-tick"],
            ["handover", "--task-id", task_id, "--unknown-flag", "1"],
        ):
            p_bad = subprocess.run(
                ["bash", pmo_sh, *bad_args],
                cwd=str(ext_cwd), env=clean_env, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(p_bad.returncode, 2, msg=f"args={bad_args} stdout={p_bad.stdout}")

    # ------------------------------------------------------------------
    # ST-DOC-01
    # ------------------------------------------------------------------
    def test_st_doc_01_hygiene_rules_and_nonblocking_read(self) -> None:
        adapter = al.load_adapter(REPO_ROOT, adapter_id="default")
        policy = al.resolve_doc_lint_policy(REPO_ROOT, adapter_id="default")

        # 1. Valid mermaid with rgb(0, 0, 0) and escaped entities passes with 0 errors and 0 warnings
        good_md = "\n".join([
            "# Good Doc",
            "",
            "```mermaid",
            dlc.STANDARD_MERMAID_INIT,
            "flowchart LR",
            '  subgraph docframe[" "]',
            '    A["x #59; y #35; z #quot; &amp;"] -->|"edge"| B["ok"]',
            "  end",
            "  style A fill:#e8f0fe,color:rgb(0, 0, 0),stroke:#1f2933",
            "  style docframe fill:#dde1e5,stroke:#9aa5b1,color:#000000",
            "```",
        ]).encode("utf-8")
        rc_g, rep_g = dlc.run_doc_lint_engine(
            policy=policy, root_kind="harness", adapter=adapter, effective_harness_rel=".",
            blobs={"notes/good.md": good_md},
        )
        self.assertEqual(rc_g, 0, rep_g)
        self.assertEqual(rep_g["metrics"]["errors"], 0)
        self.assertEqual(rep_g["metrics"]["warnings"], 0)

        # 2. Unquoted ASCII label A[Simple], raw ; and raw #, light fill color -> error
        bad_md = "\n".join([
            "```mermaid",
            dlc.STANDARD_MERMAID_INIT,
            "flowchart TD",
            '  subgraph docframe[" "]',
            "    A[Simple] --> B[\"x; y\"]",
            '    C["x # y"]',
            "  end",
            "  style A fill:#ffffff,color:#eeeeee",
            "  style docframe fill:#dde1e5,color:#000000",
            "```",
        ]).encode("utf-8")
        rc_b, rep_b = dlc.run_doc_lint_engine(
            policy=policy, root_kind="harness", adapter=adapter, effective_harness_rel=".",
            blobs={"notes/bad.md": bad_md},
        )
        self.assertEqual(rc_b, 1, rep_b)
        codes_b = [f["code"] for f in rep_b["findings"]]
        self.assertEqual(codes_b.count("DOC_MERMAID_UNQUOTED_LABEL"), 3, rep_b)
        self.assertIn("DOC_MERMAID_FILL_NO_DARK_COLOR", codes_b)

        # 3. Warning-only rules: dotted arrow label, missing/blank-prefixed/altered init, missing frame, seq quoted text
        warn_md = "\n".join([
            "```mermaid",
            "",
            dlc.STANDARD_MERMAID_INIT,
            "flowchart LR",
            '  A["a"] -.label.-> B["b"]',
            "```",
            "",
            "```mermaid",
            "sequenceDiagram",
            '  participant A as "Alice"',
            '  A->>B: "hello"',
            '  Note over A: "quoted note"',
            "```",
            "",
            "```mermaid",
            "%%{init: {\"theme\":\"dark\"}}%%",
            "stateDiagram-v2",
            "  [*] --> Idle",
            "```",
        ]).encode("utf-8")
        rc_w, rep_w = dlc.run_doc_lint_engine(
            policy=policy, root_kind="harness", adapter=adapter, effective_harness_rel=".",
            blobs={"notes/warn.md": warn_md},
        )
        self.assertEqual(rc_w, 0, rep_w)
        wcodes = [f["code"] for f in rep_w["findings"]]
        self.assertIn("DOC_MERMAID_DOTTED_ARROW_LABEL", wcodes)
        self.assertIn("DOC_MERMAID_MISSING_STANDARD_INIT", wcodes)
        self.assertIn("DOC_MERMAID_MISSING_FRAME", wcodes)
        self.assertIn("DOC_MERMAID_SEQ_QUOTED_TEXT", wcodes)
        # stateDiagram-v2 must not trigger MISSING_FRAME (only flowchart + sequenceDiagram = 2)
        self.assertEqual(wcodes.count("DOC_MERMAID_MISSING_FRAME"), 2)

        # 4. CommonMark container boundary (blockquote auto-closes fence when '>' ends; 4-space close ignored)
        cm_md = "\n".join([
            "> ```mermaid",
            f"> {dlc.STANDARD_MERMAID_INIT}",
            "> flowchart LR",
            '>   subgraph docframe[" "]',
            '>     A["ok"]',
            ">   end",
            ">   style docframe fill:#dde1e5,color:#000000",
            "    ```",
            "Outside fence after quote ends: .agents/.tasks/HRN-20261207-001/status.yml",
        ]).encode("utf-8")
        rc_cm, rep_cm = dlc.run_doc_lint_engine(
            policy=policy, root_kind="harness", adapter=adapter, effective_harness_rel=".",
            blobs={"spec/cm.md": cm_md},
        )
        self.assertEqual(rc_cm, 1, rep_cm)
        self.assertIn("DOC_TASK_RECORD_REF_FORBIDDEN", [f["code"] for f in rep_cm["findings"]])

        # 5. Invalid UTF-8 -> DOC_LINT_INVALID_UTF8 (fail, rc=1)
        rc_u, rep_u = dlc.run_doc_lint_engine(
            policy=policy, root_kind="harness", adapter=adapter, effective_harness_rel=".",
            blobs={"notes/bad_utf8.md": b"\xff\xfe\x80"},
        )
        self.assertEqual(rc_u, 1, rep_u)
        self.assertEqual(rep_u["findings"][0]["code"], "DOC_LINT_INVALID_UTF8")

        # 6. POSIX dir_fd non-following non-blocking read: leaf FIFO, leaf symlink, parent symlink -> exit 2
        tmp = self._tmp_dir()
        real_f = tmp / "real.md"
        real_f.write_text("# ok\n", encoding="utf-8")
        if hasattr(os, "mkfifo"):
            os.mkfifo(tmp / "leaf_fifo.md")
            rc_f, rep_f = dlc.run_doc_lint_engine(
                policy=policy, root_kind="harness", adapter=adapter, effective_harness_rel=".",
                target_root=tmp, file_rels=["leaf_fifo.md"],
            )
            self.assertEqual(rc_f, 2, rep_f)
            self.assertEqual(rep_f["findings"][0]["code"], "DOC_LINT_NON_REGULAR_FILE")

        os.symlink(real_f, tmp / "leaf_sym.md")
        rc_ls, rep_ls = dlc.run_doc_lint_engine(
            policy=policy, root_kind="harness", adapter=adapter, effective_harness_rel=".",
            target_root=tmp, file_rels=["leaf_sym.md"],
        )
        self.assertEqual(rc_ls, 2, rep_ls)
        self.assertEqual(rep_ls["findings"][0]["code"], "DOC_LINT_NON_REGULAR_FILE")

        sub_real = tmp / "sub_real"
        sub_real.mkdir()
        (sub_real / "doc.md").write_text("# ok\n", encoding="utf-8")
        os.symlink(sub_real, tmp / "sub_sym")
        rc_ps, rep_ps = dlc.run_doc_lint_engine(
            policy=policy, root_kind="harness", adapter=adapter, effective_harness_rel=".",
            target_root=tmp, file_rels=["sub_sym/doc.md"],
        )
        self.assertEqual(rc_ps, 2, rep_ps)
        self.assertEqual(rep_ps["findings"][0]["code"], "DOC_LINT_NON_REGULAR_FILE")

    # ------------------------------------------------------------------
    # ST-DOC-02
    # ------------------------------------------------------------------
    def test_st_doc_02_task_ref_and_harness_product_equivalence(self) -> None:
        base = self._tmp_dir()
        h_root = _copy_minimal_harness(base / "tools" / "harness")
        parent_adp = h_root / "adapters" / "sample_parent"
        parent_adp.mkdir(parents=True)
        _write_yaml(
            parent_adp / "adapter.yml",
            {
                "schema_version": "1.0",
                "adapter_id": "sample_parent",
                "display_name": "Sample Parent",
                "product_repo_name": None,
                "harness_rel": "tools/harness",
                "doc_lint": {
                    "formal_doc_prefixes": ["formal/"],
                    "task_ref_exempt_prefixes": ["formal/drafts/"],
                },
            },
        )
        adapter = al.load_adapter(h_root, adapter_id="sample_parent")
        policy = al.resolve_doc_lint_policy(h_root, adapter_id="sample_parent")

        # Forbidden references vs non-matches
        forbidden_cases = [
            "[direct](.agents/.tasks/HRN-20261207-001/status.yml)",
            "[dotdot](foo/../.agents/tasks/HRN-20261207-001)",
            "[parent](../../.agents/.tasks/HRN-20261207-001/report.yml#L10)",
            "[refdef]: ../.agents/.tasks/HRN-20261207-001/status.yml",
            "See prose .agents/.tasks/HRN-20261207-001/status.yml here.",
        ]
        for idx, line in enumerate(forbidden_cases):
            rc, rep = dlc.run_doc_lint_engine(
                policy=policy, root_kind="product", adapter=adapter, effective_harness_rel="tools/harness",
                blobs={f"formal/f{idx}.md": (line + "\n").encode("utf-8")},
            )
            self.assertEqual(rc, 1, msg=f"case {idx}: {rep}")
            self.assertIn("DOC_TASK_RECORD_REF_FORBIDDEN", [f["code"] for f in rep["findings"]])

        safe_doc = "\n".join([
            "4-digit suffix: .agents/.tasks/HRN-20261207-0010/status.yml",
            "Placeholder: .agents/.tasks/<task_id>/status.yml and .agents/.tasks/HRN-YYYYMMDD-NNN",
            "Inline code: `.agents/.tasks/HRN-20261207-001/status.yml`",
            "Multi-backtick: ``.agents/.tasks/HRN-20261207-001/status.yml``",
            "External URL: https://example.com/.agents/.tasks/HRN-20261207-001/status.yml",
            "```text",
            ".agents/.tasks/HRN-20261207-001/status.yml",
            "```",
        ]).encode("utf-8")
        rc_safe, rep_safe = dlc.run_doc_lint_engine(
            policy=policy, root_kind="product", adapter=adapter, effective_harness_rel="tools/harness",
            blobs={"formal/safe.md": safe_doc},
        )
        self.assertEqual(rc_safe, 0, rep_safe)

        # Harness vs product equivalence for harness-internal docs under same parent adapter
        sample_blob = b"See .agents/.tasks/HRN-20261207-001/status.yml\n"
        for rel_inside, expected_rc in (("docs/guide.md", 0), ("README.md", 0), ("notes/spec.md", 1)):
            rc_h, rep_h = dlc.run_doc_lint_engine(
                policy=policy, root_kind="harness", adapter=adapter, effective_harness_rel=".",
                blobs={rel_inside: sample_blob},
            )
            rc_p, rep_p = dlc.run_doc_lint_engine(
                policy=policy, root_kind="product", adapter=adapter, effective_harness_rel="tools/harness",
                blobs={f"tools/harness/{rel_inside}": sample_blob},
            )
            self.assertEqual(rc_h, expected_rc, rep_h)
            self.assertEqual(rc_h, rc_p, msg=f"{rel_inside}: harness={rep_h} product={rep_p}")

        # effective_harness_rel mismatch rejected with ValueError
        with self.assertRaises(ValueError):
            al.resolve_effective_harness_rel(root_kind="product", adapter=adapter, actual_harness_rel="other/path")

        # Temporary task_root with default adapter works
        tmp_task = self._tmp_dir()
        (tmp_task / "clean.md").write_text("# Clean\n", encoding="utf-8")
        def_adp = al.load_adapter(REPO_ROOT, adapter_id="default")
        def_pol = al.resolve_doc_lint_policy(REPO_ROOT, adapter_id="default")
        rc_t, rep_t = dlc.run_doc_lint_engine(
            policy=def_pol, root_kind="harness", adapter=def_adp, effective_harness_rel=".",
            target_root=tmp_task, file_rels=["clean.md"],
        )
        self.assertEqual(rc_t, 0, rep_t)

    # ------------------------------------------------------------------
    # ST-LINT-01
    # ------------------------------------------------------------------
    def test_st_lint_01_external_lint_normalization_and_sanitization(self) -> None:
        base = self._tmp_dir()
        h_root = _copy_minimal_harness(base / "harness")
        req_dir = h_root / "adapters" / "ext_req"
        req_dir.mkdir(parents=True)
        _write_yaml(
            req_dir / "adapter.yml",
            {
                "schema_version": "1.0",
                "adapter_id": "ext_req",
                "display_name": "External Required",
                "harness_rel": ".",
                "doc_lint": {"external_lint": "required"},
            },
        )
        adapter = al.load_adapter(h_root, adapter_id="ext_req")
        policy = al.resolve_doc_lint_policy(h_root, adapter_id="ext_req")

        # (a) Phase 1 external_lint="required" (0 targets included) -> DOC_LINT_EXTERNAL_UNREGISTERED, no spawn
        rc0, rep0 = dlc.run_doc_lint_engine(
            policy=policy, root_kind="harness", adapter=adapter, effective_harness_rel=".",
            blobs={},
        )
        self.assertEqual(rc0, 2, rep0)
        self.assertEqual(rep0["status"], "error")
        self.assertEqual(rep0["failure_classification"], "new_tool_required")
        self.assertEqual(rep0["findings"][0]["code"], "DOC_LINT_EXTERNAL_UNREGISTERED")

        # Standalone CLI exit 2
        clean_md = base / "clean.md"
        clean_md.write_text("# Clean\n", encoding="utf-8")
        p_cli = subprocess.run(
            [
                sys.executable, str(SCRIPTS_DIR / "doc_lint_check.py"),
                "--target-root", str(base), "--harness-root", str(h_root),
                "--adapter", "ext_req", "--root-kind", "harness", "--files", str(clean_md),
            ],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(p_cli.returncode, 2, p_cli.stdout)
        self.assertEqual(json.loads(p_cli.stdout)["failure_classification"], "new_tool_required")

        # Gate 2 Stage 6 vs Stage 1-5 priority preservation
        ws_g2 = base / "ws_g2"
        ws_g2.mkdir()
        _setup_task(ws_g2, "HRN-20261207-201")
        rc_g2, info_g2 = br.run_bounded_step(
            repo_root=h_root, task_root=ws_g2, task_id="HRN-20261207-201",
            assignment_id="ASG-01", step_id="STEP-01", run_id="RUN-001",
            isolation_driver="mock-strict", adapter_id="ext_req",
            worker_cmd=_handoff_worker_cmd(),
        )
        self.assertEqual(rc_g2, 1, info_g2)
        self.assertEqual(info_g2["failure_classification"], "new_tool_required")
        chk1 = json.loads(
            (ws_g2 / ".agents" / ".tasks" / "HRN-20261207-201" / "runs" / "RUN-001" / "checks" / "scope_and_lint.check.json")
            .read_text(encoding="utf-8")
        )
        self.assertEqual(chk1["status"], "error")
        self.assertEqual(chk1["findings"][0]["code"], "DOC_LINT_EXTERNAL_UNREGISTERED")

        # Earlier stage failure (worker exit 1 -> process_crash) keeps process_crash, does not run Stage 6
        rc_g2_crash, info_g2_crash = br.run_bounded_step(
            repo_root=h_root, task_root=ws_g2, task_id="HRN-20261207-201",
            assignment_id="ASG-01", step_id="STEP-01", run_id="RUN-002",
            isolation_driver="mock-strict", adapter_id="ext_req",
            worker_cmd=f'{sys.executable} -c "import sys; sys.exit(1)"',
        )
        self.assertEqual(rc_g2_crash, 1, info_g2_crash)
        self.assertEqual(info_g2_crash["failure_classification"], "process_crash")

        # Gate 4 exit 1 when external_lint=required
        g4 = _load_gate4_module()
        ok_g4, reasons_g4 = g4.verify_gate4_commit(h_root, staged_files=[], adapter_id="ext_req")
        self.assertFalse(ok_g4)
        self.assertTrue(any("DOC_LINT_EXTERNAL_UNREGISTERED" in r for r in reasons_g4), reasons_g4)

        # (b) Injected runner_fn covering markdownlint, lint_runner_path, shellcheck, dup keys, negative rc, timeout, sanitization
        # markdownlint pass / fail / dup keys / rc mismatch / crash / timeout / missing
        rc_mp, rep_mp = dlc.run_doc_lint_engine(
            policy=policy, root_kind="harness", adapter=adapter, effective_harness_rel=".",
            blobs={"docs/a.md": b"# ok\n"},
            runner_fn=lambda **_kw: (0, "[]", ""),
        )
        self.assertEqual(rc_mp, 0, rep_mp)

        md_err_json = json.dumps([{"fileName": "docs/a.md", "lineNumber": 1, "ruleNames": ["MD001"], "ruleDescription": "bad"}])
        rc_mf, rep_mf = dlc.run_doc_lint_engine(
            policy=policy, root_kind="harness", adapter=adapter, effective_harness_rel=".",
            blobs={"docs/a.md": b"# ok\n"},
            runner_fn=lambda **_kw: (1, md_err_json, ""),
        )
        self.assertEqual(rc_mf, 1, rep_mf)
        self.assertEqual(rep_mf["findings"][0]["code"], "DOC_LINT_MD_FINDING")

        # Duplicate JSON keys -> DOC_LINT_OUTPUT_INVALID
        dup_json = '[{"fileName":"a.md","fileName":"b.md","lineNumber":1,"ruleNames":["MD001"],"ruleDescription":"x"}]'
        rc_dk, rep_dk = dlc.run_doc_lint_engine(
            policy=policy, root_kind="harness", adapter=adapter, effective_harness_rel=".",
            blobs={"docs/a.md": b"# ok\n"},
            runner_fn=lambda **_kw: (1, dup_json, ""),
        )
        self.assertEqual(rc_dk, 2, rep_dk)
        self.assertEqual(rep_dk["findings"][0]["code"], "DOC_LINT_OUTPUT_INVALID")

        # Negative rc -> process_crash; Timeout -> timeout; FileNotFoundError -> tool_missing_restore
        rc_neg, rep_neg = dlc.run_doc_lint_engine(
            policy=policy, root_kind="harness", adapter=adapter, effective_harness_rel=".",
            blobs={"docs/a.md": b"# ok\n"},
            runner_fn=lambda **_kw: (-11, "", ""),
        )
        self.assertEqual((rc_neg, rep_neg["failure_classification"]), (2, "process_crash"))

        def _raise_to(**_kw: Any) -> Tuple[int, str, str]:
            raise subprocess.TimeoutExpired("lint", 60)

        rc_to, rep_to = dlc.run_doc_lint_engine(
            policy=policy, root_kind="harness", adapter=adapter, effective_harness_rel=".",
            blobs={"docs/a.md": b"# ok\n"},
            runner_fn=_raise_to,
        )
        self.assertEqual((rc_to, rep_to["failure_classification"]), (2, "timeout"))

        # shellcheck info/style only -> pass(0) with warnings > 0
        sc_info = json.dumps({"comments": [{"file": "scripts/a.sh", "line": 2, "level": "style", "code": 2086, "message": "quote"}]})
        rc_sc_w, rep_sc_w = dlc.run_doc_lint_engine(
            policy=policy, root_kind="harness", adapter=adapter, effective_harness_rel=".",
            blobs={"scripts/a.sh": b"#!/usr/bin/env bash\necho ok\n"},
            runner_fn=lambda **_kw: (1, sc_info, ""),
        )
        self.assertEqual(rc_sc_w, 0, rep_sc_w)
        self.assertEqual(rep_sc_w["metrics"]["warnings"], 1)
        self.assertEqual(rep_sc_w["findings"][0]["code"], "DOC_LINT_SH_FINDING")
        self.assertTrue(rep_sc_w["findings"][0]["message"].startswith("SC2086: "))

        # lint_runner_path SHA-256 verification + rc=0/1/2/3
        fake_runner = h_root / "scripts" / "fake_lint.py"
        fake_runner.write_text("# runner\n", encoding="utf-8")
        good_sha = f"sha256:{hashlib.sha256(fake_runner.read_bytes()).hexdigest()}"
        pol_lr = dict(policy, lint_runner_path=str(fake_runner), lint_runner_sha256="sha256:" + "0" * 64)
        rc_badsha, rep_badsha = dlc.run_doc_lint_engine(
            policy=pol_lr, root_kind="harness", adapter=adapter, effective_harness_rel=".",
            blobs={"docs/a.md": b"# ok\n"},
            runner_fn=lambda **_kw: (0, '{"status":"pass","findings":[]}', ""),
        )
        self.assertEqual(rc_badsha, 2, rep_badsha)
        self.assertEqual(rep_badsha["findings"][0]["code"], "DOC_LINT_OUTPUT_INVALID")

        pol_lr["lint_runner_sha256"] = good_sha
        rc_lr3, rep_lr3 = dlc.run_doc_lint_engine(
            policy=pol_lr, root_kind="harness", adapter=adapter, effective_harness_rel=".",
            blobs={"docs/a.md": b"# ok\n"},
            runner_fn=lambda **_kw: (3, "", "boom"),
        )
        self.assertEqual((rc_lr3, rep_lr3["findings"][0]["code"]), (2, "DOC_LINT_TOOL_ERROR"))

        # Post-sanitization forced upgrade to error(2) on malformed finding
        rc_san, rep_san = dlc.sanitize_findings_and_finalize(
            [{"severity": "warning", "code": "", "message": "bad empty code", "extra": 1}],
            base_status="pass",
            failure_classes=[],
            checked_files=1,
            duration_ms=1,
        )
        self.assertEqual(rc_san, 2, rep_san)
        self.assertEqual(rep_san["status"], "error")
        self.assertEqual(rep_san["failure_classification"], "invalid_output")
        self.assertEqual(rep_san["findings"][0]["code"], "DOC_LINT_OUTPUT_INVALID")

    # ------------------------------------------------------------------
    # ST-ADP-01
    # ------------------------------------------------------------------
    def test_st_adp_01_adapter_loader_strict_and_snapshot(self) -> None:
        base = self._tmp_dir()
        h = _copy_minimal_harness(base / "harness")

        # Broken YAML and invalid UTF-8 -> ValueError
        bad_dir = h / "adapters" / "bad_yaml"
        bad_dir.mkdir(parents=True)
        (bad_dir / "adapter.yml").write_text("schema_version: [broken\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            al.load_adapter(h, adapter_id="bad_yaml")
        (bad_dir / "adapter.yml").write_bytes(b"\xff\xfe\x80")
        with self.assertRaises(ValueError):
            al.load_adapter(h, adapter_id="bad_yaml")

        # Missing/corrupted adapters/default/adapter.yml rejected even when selecting another adapter
        h_nodef = _copy_minimal_harness(base / "harness_nodef")
        other_dir = h_nodef / "adapters" / "other_ok"
        other_dir.mkdir(parents=True)
        _write_yaml(other_dir / "adapter.yml", {"schema_version": "1.0", "adapter_id": "other_ok", "harness_rel": "."})
        (h_nodef / "adapters" / "default" / "adapter.yml").unlink()
        with self.assertRaises(FileNotFoundError):
            al.load_adapter(h_nodef, adapter_id="other_ok")
        (h_nodef / "adapters" / "default" / "adapter.yml").write_text("schema_version: '9.9'\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            al.load_adapter(h_nodef, adapter_id="other_ok")

        # policy_files_snapshot never falls back to worktree
        with self.assertRaises(FileNotFoundError):
            al.load_adapter(h, adapter_id="default", policy_files_snapshot={})

        # Deepcopy isolation
        loaded = al.load_adapter(h, adapter_id="default")
        loaded["doc_lint"]["task_ref_exempt_prefixes"].append("mutated/")
        loaded2 = al.load_adapter(h, adapter_id="default")
        self.assertNotIn("mutated/", loaded2["doc_lint"]["task_ref_exempt_prefixes"])

        # Non-empty extra_doc_checks rejected
        ex_dir = h / "adapters" / "extra_chk"
        ex_dir.mkdir(parents=True)
        _write_yaml(
            ex_dir / "adapter.yml",
            {"schema_version": "1.0", "adapter_id": "extra_chk", "harness_rel": ".", "doc_lint": {"extra_doc_checks": ["x"]}},
        )
        with self.assertRaisesRegex(ValueError, "doc_lint_unapproved_extra_check"):
            al.load_adapter(h, adapter_id="extra_chk")

        # HARNESS_EXTERNAL_LINT validation & downgrade denial
        req_dir = h / "adapters" / "req_ext"
        req_dir.mkdir(parents=True)
        _write_yaml(
            req_dir / "adapter.yml",
            {"schema_version": "1.0", "adapter_id": "req_ext", "harness_rel": ".", "doc_lint": {"external_lint": "required"}},
        )
        with self.assertRaises(ValueError):
            al.resolve_doc_lint_policy(h, adapter_id="default", env={"HARNESS_EXTERNAL_LINT": "bogus"})
        with self.assertRaisesRegex(ValueError, "doc_lint_policy_downgrade_denied"):
            al.resolve_doc_lint_policy(h, adapter_id="req_ext", env={"HARNESS_EXTERNAL_LINT": "off"})
        with self.assertRaisesRegex(ValueError, "doc_lint_policy_downgrade_denied"):
            al.resolve_doc_lint_policy(h, adapter_id="req_ext", cli_overrides={"external_lint": "off"})

        # doc_rules_enabled: false disables hygiene checks
        off_dir = h / "adapters" / "rules_off"
        off_dir.mkdir(parents=True)
        _write_yaml(
            off_dir / "adapter.yml",
            {"schema_version": "1.0", "adapter_id": "rules_off", "harness_rel": ".", "doc_lint": {"doc_rules_enabled": False}},
        )
        adp_off = al.load_adapter(h, adapter_id="rules_off")
        pol_off = al.resolve_doc_lint_policy(h, adapter_id="rules_off")
        rc_off, rep_off = dlc.run_doc_lint_engine(
            policy=pol_off, root_kind="harness", adapter=adp_off, effective_harness_rel=".",
            blobs={"spec/x.md": b".agents/.tasks/HRN-20261207-001/status.yml\n"},
        )
        self.assertEqual(rc_off, 0, rep_off)

    # ------------------------------------------------------------------
    # ST-G23-01
    # ------------------------------------------------------------------
    def test_st_g23_01_gate2_and_immutable_gate3_integration(self) -> None:
        base = self._tmp_dir()
        h = _copy_minimal_harness(base / "harness")
        bad_dir = h / "adapters" / "bad_adp"
        bad_dir.mkdir(parents=True)
        (bad_dir / "adapter.yml").write_text("schema_version: [broken\n", encoding="utf-8")

        # 1. PMO failure surface (status.yml unchanged) vs direct run_bounded_step (rc=3, boundary_rejected, env_error)
        ws1 = base / "ws1"
        ws1.mkdir()
        tdir1 = _setup_task(ws1, "HRN-20261207-301")
        st_before = (tdir1 / "status.yml").read_bytes()
        cmd_f = base / "CMD-20261207T003000Z-pm01.yml"
        _write_yaml(
            cmd_f,
            _make_cmd_doc(
                "HRN-20261207-301", "CMD-20261207T003000Z-pm01", action="pause_task",
                payload_ref=".agents/.tasks/HRN-20261207-301/task-request.yml",
            ),
        )
        rc_pmo, out_pmo = pmo.submit_command(
            repo_root=h, task_root=ws1, task_id="HRN-20261207-301",
            command_file=str(cmd_f), adapter_id="bad_adp", isolation_driver="mock-strict",
        )
        self.assertEqual(rc_pmo, 2, out_pmo)
        self.assertEqual((tdir1 / "status.yml").read_bytes(), st_before)
        self.assertFalse((tdir1 / "runs" / "RUN-001" / "result.yml").exists())

        rc_dir, info_dir = br.run_bounded_step(
            repo_root=h, task_root=ws1, task_id="HRN-20261207-301",
            assignment_id="ASG-01", step_id="STEP-01", run_id="RUN-001",
            isolation_driver="mock-strict", adapter_id="bad_adp",
            worker_cmd=_handoff_worker_cmd(),
        )
        self.assertEqual(rc_dir, 3, info_dir)
        self.assertEqual(info_dir["run_status"], "boundary_rejected")
        self.assertEqual(info_dir["failure_classification"], "env_error")

        # 2. Separate-workspace product_root: missing harness dir rejected pre-launch; present harness dir detects adapter edits/deletions
        prod_adp = h / "adapters" / "prod_x"
        prod_adp.mkdir(parents=True)
        _write_yaml(
            prod_adp / "adapter.yml",
            {"schema_version": "1.0", "adapter_id": "prod_x", "harness_rel": "sub/harness"},
        )
        ws_prod_missing = base / "ws_prod_missing"
        ws_prod_missing.mkdir()
        _setup_task(
            ws_prod_missing, "HRN-20261207-302",
            target_repo_kind="product_root", target_git_root=".", write_scope=["sub/**"],
        )
        rc_pm, info_pm = br.run_bounded_step(
            repo_root=h, task_root=ws_prod_missing, task_id="HRN-20261207-302",
            assignment_id="ASG-01", step_id="STEP-01", run_id="RUN-001",
            isolation_driver="mock-strict", adapter_id="prod_x",
            worker_cmd=_handoff_worker_cmd(),
        )
        self.assertEqual(rc_pm, 3, info_pm)
        self.assertEqual(info_pm["failure_classification"], "env_error")

        # Separate-workspace product_root WITH real sub/harness: deleting default/adapter.yml detected at Stage 6
        ws_prod_ok = base / "ws_prod_ok"
        ws_prod_ok.mkdir()
        _copy_minimal_harness(ws_prod_ok / "sub" / "harness")
        _setup_task(
            ws_prod_ok, "HRN-20261207-303",
            target_repo_kind="product_root", target_git_root=".", write_scope=["sub/**"],
        )
        del_adp_cmd = _handoff_worker_cmd(
            "pathlib.Path(tr / 'sub/harness/adapters/default/adapter.yml').unlink(); "
        )
        rc_pd, info_pd = br.run_bounded_step(
            repo_root=h, task_root=ws_prod_ok, task_id="HRN-20261207-303",
            assignment_id="ASG-01", step_id="STEP-01", run_id="RUN-001",
            isolation_driver="mock-strict", adapter_id="prod_x",
            worker_cmd=del_adp_cmd,
        )
        self.assertEqual(rc_pd, 1, info_pd)
        chk_pd = json.loads(
            (ws_prod_ok / ".agents" / ".tasks" / "HRN-20261207-303" / "runs" / "RUN-001" / "checks" / "scope_and_lint.check.json")
            .read_text(encoding="utf-8")
        )
        self.assertEqual(chk_pd["findings"][0]["code"], "DOC_LINT_ADAPTER_CONFIG_INVALID")

        # 3. Regular .md create & delete pass; in-scope symlink -> DOC_LINT_NON_REGULAR_FILE (error); out-of-scope symlink -> scope_violation
        ws_md = base / "ws_md"
        ws_md.mkdir()
        (ws_md / "docs").mkdir()
        (ws_md / "docs" / "existing.md").write_text("# Old\n", encoding="utf-8")
        _setup_task(ws_md, "HRN-20261207-304", write_scope=["docs/**"])

        rc_cr, info_cr = br.run_bounded_step(
            repo_root=REPO_ROOT, task_root=ws_md, task_id="HRN-20261207-304",
            assignment_id="ASG-01", step_id="STEP-01", run_id="RUN-001",
            isolation_driver="mock-strict",
            worker_cmd=_handoff_worker_cmd(
                "(tr / 'docs/new.md').write_text('# Clean\\n', encoding='utf-8'); "
                "(tr / 'docs/existing.md').unlink(); "
            ),
        )
        self.assertEqual(rc_cr, 0, info_cr)

        rc_in_sym, info_in_sym = br.run_bounded_step(
            repo_root=REPO_ROOT, task_root=ws_md, task_id="HRN-20261207-304",
            assignment_id="ASG-01", step_id="STEP-01", run_id="RUN-002",
            isolation_driver="mock-strict",
            worker_cmd=_handoff_worker_cmd("os.symlink(tr / 'docs/new.md', tr / 'docs/link.md'); "),
        )
        self.assertEqual(rc_in_sym, 1, info_in_sym)
        chk_sym = json.loads(
            (ws_md / ".agents" / ".tasks" / "HRN-20261207-304" / "runs" / "RUN-002" / "checks" / "scope_and_lint.check.json")
            .read_text(encoding="utf-8")
        )
        self.assertEqual(chk_sym["status"], "error")
        self.assertEqual(chk_sym["findings"][0]["code"], "DOC_LINT_NON_REGULAR_FILE")

        (ws_md / "docs" / "link.md").unlink()
        (ws_md / "outside").mkdir()
        (ws_md / "outside" / "target.md").write_text("# Outside\n", encoding="utf-8")
        rc_out_sym, info_out_sym = br.run_bounded_step(
            repo_root=REPO_ROOT, task_root=ws_md, task_id="HRN-20261207-304",
            assignment_id="ASG-01", step_id="STEP-01", run_id="RUN-003",
            isolation_driver="mock-strict",
            worker_cmd=_handoff_worker_cmd("os.symlink(tr / 'outside/target.md', tr / 'outside/outlink.md'); "),
        )
        self.assertEqual(rc_out_sym, 1, info_out_sym)
        self.assertEqual(info_out_sym["failure_classification"], "scope_violation")

        # 4. Immutable stop_gate.py paths A, B, C1, C2, C3, D
        pos1 = REPO_ROOT / "tests" / "fixtures" / "pos_01_complete"
        g3_tid = "HRN-20261206-001"

        # Path A: PMO execute_gate3 precondition mismatch
        ws_a = base / "g3_path_a"
        shutil.copytree(pos1, ws_a)
        td_a = ws_a / ".agents" / ".tasks" / g3_tid
        st_a = cv.load_yaml_strict(td_a / "status.yml")
        st_a["task_status"] = "running"
        st_a["processed_command_ids"] = []
        _write_yaml(td_a / "status.yml", st_a)
        for existing_cmd in list((td_a / "inbox").glob("*.yml")):
            existing_cmd.unlink()
        _write_yaml(
            td_a / "inbox" / "CMD-20261207T004000Z-g3bad.yml",
            _make_cmd_doc(
                g3_tid, "CMD-20261207T004000Z-g3bad", action="execute_gate3",
                sender_id=st_a["pm_lease"]["holder_session_id"],
                sender_client=st_a["pm_lease"]["holder_client"],
                lease_id=st_a["pm_lease"]["lease_id"],
                lease_epoch=st_a["pm_lease"]["lease_epoch"],
                expected_result_set_hash="sha256:" + "0" * 64,
            ),
        )
        outs_a = pmo.process_inbox(ws_a, REPO_ROOT, g3_tid)
        self.assertTrue(any("gate3_precondition_mismatch" in str(o.get("reason")) for o in outs_a), outs_a)

        # Path B: RESULT_SET_HASH_MISMATCH_OR_INCOMPLETE
        ws_b = base / "g3_path_b"
        shutil.copytree(pos1, ws_b)
        st_b = cv.load_yaml_strict(ws_b / ".agents" / ".tasks" / g3_tid / "status.yml")
        st_b["current_result_set"]["result_set_hash"] = "sha256:" + "f" * 64
        _write_yaml(ws_b / ".agents" / ".tasks" / g3_tid / "status.yml", st_b)
        ok_b, _, ev_b = sg.execute_gate3(repo_root=REPO_ROOT, task_root=ws_b, task_id=g3_tid)
        self.assertFalse(ok_b)
        self.assertIn("RESULT_SET_HASH_MISMATCH_OR_INCOMPLETE", [f["code"] for f in ev_b["findings"]])

        # Path C1: MISSING_REQUIRED_CHECK (check_ref status != pass)
        ws_c1 = base / "g3_path_c1"
        shutil.copytree(pos1, ws_c1)
        res_p1 = ws_c1 / ".agents" / ".tasks" / g3_tid / "runs" / "RUN-001" / "result.yml"
        rdoc1 = cv.load_yaml_strict(res_p1)
        rdoc1["facts"]["check_refs"][0]["status"] = "fail"
        _write_yaml(res_p1, rdoc1)
        st_c1 = cv.load_yaml_strict(ws_c1 / ".agents" / ".tasks" / g3_tid / "status.yml")
        st_c1["current_result_set"]["required_runs"][0]["result_sha256"] = cv.file_raw_sha256(res_p1)
        st_c1["current_result_set"]["result_set_hash"] = cv.compute_result_set_hash(
            st_c1["current_result_set"]["required_runs"], expected_required_keys={("ASG-01", "STEP-01")}
        )
        _write_yaml(ws_c1 / ".agents" / ".tasks" / g3_tid / "status.yml", st_c1)
        ok_c1, _, ev_c1 = sg.execute_gate3(repo_root=REPO_ROOT, task_root=ws_c1, task_id=g3_tid)
        self.assertFalse(ok_c1)
        self.assertEqual(ev_c1["checks"]["lint"], "fail")
        self.assertIn("MISSING_REQUIRED_CHECK", [f["code"] for f in ev_c1["findings"]])

        # Path C2: CHECK_FILE_MISSING
        ws_c2 = base / "g3_path_c2"
        shutil.copytree(pos1, ws_c2)
        (ws_c2 / ".agents" / ".tasks" / g3_tid / "runs" / "RUN-001" / "checks" / "scope_and_lint.check.json").unlink()
        ok_c2, _, ev_c2 = sg.execute_gate3(repo_root=REPO_ROOT, task_root=ws_c2, task_id=g3_tid)
        self.assertFalse(ok_c2)
        self.assertEqual(ev_c2["checks"]["lint"], "fail")
        self.assertIn("CHECK_FILE_MISSING", [f["code"] for f in ev_c2["findings"]])

        # Path C3: CHECK_INVALID_OR_ATTRIBUTION_MISMATCH
        ws_c3 = base / "g3_path_c3"
        shutil.copytree(pos1, ws_c3)
        chk_p3 = ws_c3 / ".agents" / ".tasks" / g3_tid / "runs" / "RUN-001" / "checks" / "scope_and_lint.check.json"
        cobj3 = json.loads(chk_p3.read_text(encoding="utf-8"))
        cobj3["status"] = "error"
        chk_p3.write_text(json.dumps(cobj3), encoding="utf-8")
        ok_c3, _, ev_c3 = sg.execute_gate3(repo_root=REPO_ROOT, task_root=ws_c3, task_id=g3_tid)
        self.assertFalse(ok_c3)
        self.assertEqual(ev_c3["checks"]["lint"], "fail")
        self.assertIn("CHECK_INVALID_OR_ATTRIBUTION_MISMATCH", [f["code"] for f in ev_c3["findings"]])

        # Path D: corrupt check JSON -> contract_validator.verify_complete_transition returns invalid_check_json
        ws_d = base / "g3_path_d"
        shutil.copytree(pos1, ws_d)
        chk_pd2 = ws_d / ".agents" / ".tasks" / g3_tid / "runs" / "RUN-001" / "checks" / "scope_and_lint.check.json"
        chk_pd2.write_text("{NOT_JSON", encoding="utf-8")
        check_schema = json.loads((REPO_ROOT / "templates" / "check.schema.json").read_text(encoding="utf-8"))
        ok_d, reason_d = cv.verify_complete_transition(
            ws_d, g3_tid, f".agents/.tasks/{g3_tid}/inbox/CMD-20261206T002500Z-pm01-001.yml",
            ["scope_and_lint"], check_schema,
        )
        self.assertFalse(ok_d)
        self.assertIn("invalid_check_json", reason_d)

    # ------------------------------------------------------------------
    # ST-G4-01
    # ------------------------------------------------------------------
    def test_st_g4_01_gate4_precommit_git_matrix(self) -> None:
        if not shutil.which("git"):
            self.skipTest("git required for ST-G4-01")
        base = self._tmp_dir()

        def _git(repo: pathlib.Path, *args: str, env: Optional[Dict[str, str]] = None, check: bool = True) -> subprocess.CompletedProcess:
            full_env = dict(os.environ if env is None else env)
            full_env.setdefault("GIT_AUTHOR_NAME", "Tester")
            full_env.setdefault("GIT_AUTHOR_EMAIL", "tester@example.com")
            full_env.setdefault("GIT_COMMITTER_NAME", "Tester")
            full_env.setdefault("GIT_COMMITTER_EMAIL", "tester@example.com")
            return subprocess.run(
                ["git", "-C", str(repo), *args],
                env=full_env, capture_output=True, text=True, check=check, timeout=20,
            )

        def _run_hook(hook_repo: pathlib.Path, cwd: pathlib.Path, *, env: Optional[Dict[str, str]] = None, extra_args: Optional[List[str]] = None) -> subprocess.CompletedProcess:
            cmd = [sys.executable, str(hook_repo / ".githooks" / "pre-commit"), *(extra_args or [])]
            return subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=20)

        # 1. Unborn HEAD (initial commit): enumerates all staged additions
        h_unborn = _copy_minimal_harness(base / "h_unborn")
        _git(h_unborn, "init", "-q")
        (h_unborn / "notes").mkdir()
        (h_unborn / "notes" / "bad.md").write_text("See .agents/.tasks/HRN-20261207-001/status.yml\n", encoding="utf-8")
        _git(h_unborn, "add", "-A")
        p_u_bad = _run_hook(h_unborn, h_unborn)
        self.assertEqual(p_u_bad.returncode, 1, p_u_bad.stdout + p_u_bad.stderr)
        self.assertIn("DOC_TASK_RECORD_REF_FORBIDDEN", p_u_bad.stderr)

        (h_unborn / "notes" / "bad.md").write_text("# Clean\n", encoding="utf-8")
        _git(h_unborn, "add", "notes/bad.md")
        p_u_ok = _run_hook(h_unborn, h_unborn)
        self.assertEqual(p_u_ok.returncode, 0, p_u_ok.stdout + p_u_ok.stderr)
        _git(h_unborn, "commit", "-q", "-m", "init")

        # 2. Index has external_lint=required + worktree unstaged off -> blocked; reverse -> passes incl. check_team_harness
        def_p = h_unborn / "adapters" / "default" / "adapter.yml"
        orig_def = yaml.safe_load(def_p.read_text(encoding="utf-8"))
        req_def = dict(orig_def)
        req_def["doc_lint"] = dict(orig_def["doc_lint"], external_lint="required")
        _write_yaml(def_p, req_def)
        _git(h_unborn, "add", "adapters/default/adapter.yml")
        _write_yaml(def_p, orig_def)  # unstaged worktree back to off
        p_idx_req = _run_hook(h_unborn, h_unborn)
        self.assertEqual(p_idx_req.returncode, 1, p_idx_req.stderr)
        self.assertIn("DOC_LINT_EXTERNAL_UNREGISTERED", p_idx_req.stderr)

        # Reverse: index is off, worktree is corrupted/required -> MUST pass!
        _git(h_unborn, "add", "adapters/default/adapter.yml")
        def_p.write_text("schema_version: [broken_in_worktree\n", encoding="utf-8")
        p_idx_off = _run_hook(h_unborn, h_unborn)
        self.assertEqual(p_idx_off.returncode, 0, p_idx_off.stdout + p_idx_off.stderr)
        _write_yaml(def_p, orig_def)

        # 3. Deleting adapters/default/adapter.yml in index while another adapter selected -> rejected
        _git(h_unborn, "rm", "-qf", "adapters/default/adapter.yml")
        p_del_def = _run_hook(h_unborn, h_unborn, extra_args=["--adapter", "windows"])
        self.assertEqual(p_del_def.returncode, 1, p_del_def.stdout + p_del_def.stderr)
        _git(h_unborn, "checkout", "HEAD", "--", "adapters/default/adapter.yml")

        # 4. Path A: 120000 symlink policy file -> rejected
        extra_adp = h_unborn / "adapters" / "sym_adp"
        extra_adp.mkdir(parents=True)
        os.symlink("../default/adapter.yml", extra_adp / "adapter.yml")
        _git(h_unborn, "add", "adapters/sym_adp/adapter.yml")
        p_sym_a = _run_hook(h_unborn, h_unborn)
        self.assertEqual(p_sym_a.returncode, 1, p_sym_a.stderr)
        self.assertIn("non_regular_mode", p_sym_a.stderr)
        _git(h_unborn, "rm", "-qf", "adapters/sym_adp/adapter.yml")

        # 5. Parent repo + real git submodule (Path B): sub_git_env under GIT_DIR/GIT_INDEX_FILE,
        #    120000 in submodule, missing gitlink, harness_rel mismatch, diff.ignoreSubmodules=all + protected 160000 gitlink
        sub_src = _copy_minimal_harness(base / "sub_src")
        pfix_dir = sub_src / "adapters" / "parent_fixture"
        pfix_dir.mkdir(parents=True)
        _write_yaml(
            pfix_dir / "adapter.yml",
            {
                "schema_version": "1.0",
                "adapter_id": "parent_fixture",
                "display_name": "Parent Fixture",
                "harness_rel": "tools/sub_harness",
                "forbidden_product_prefixes": ["locked_dir/"],
            },
        )
        _git(sub_src, "init", "-q")
        _git(sub_src, "add", "-A")
        _git(sub_src, "commit", "-q", "-m", "sub init")

        locked_src = base / "locked_src"
        locked_src.mkdir()
        (locked_src / "f.txt").write_text("locked\n", encoding="utf-8")
        _git(locked_src, "init", "-q")
        _git(locked_src, "add", "-A")
        _git(locked_src, "commit", "-q", "-m", "locked init")

        parent = base / "parent_repo"
        parent.mkdir()
        _git(parent, "init", "-q")
        _git(parent, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_src), "tools/sub_harness")
        _git(parent, "commit", "-q", "-m", "add harness submodule")

        sub_in_parent = parent / "tools" / "sub_harness"
        env_p = dict(os.environ)
        env_p["HARNESS_ADAPTER"] = "parent_fixture"
        env_p["GIT_DIR"] = str(parent / ".git")
        env_p["GIT_INDEX_FILE"] = str(parent / ".git" / "index")
        (parent / "ok.md").write_text("# Parent OK\n", encoding="utf-8")
        _git(parent, "add", "ok.md")
        p_pb_ok = _run_hook(sub_in_parent, parent, env=env_p)
        self.assertEqual(p_pb_ok.returncode, 0, p_pb_ok.stdout + p_pb_ok.stderr)

        # harness_rel mismatch (default adapter on parent repo) -> gate4_adapter_harness_rel_mismatch
        env_mismatch = dict(env_p, HARNESS_ADAPTER="default")
        p_mm = _run_hook(sub_in_parent, parent, env=env_mismatch)
        self.assertEqual(p_mm.returncode, 1, p_mm.stderr)
        self.assertIn("gate4_adapter_harness_rel_mismatch", p_mm.stderr)

        # diff.ignoreSubmodules=all + protected 160000 gitlink under locked_dir/ -> gate4_forbidden_product_path_staged
        _git(parent, "config", "diff.ignoreSubmodules", "all")
        _git(parent, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(locked_src), "locked_dir/sub_locked")
        p_ign = _run_hook(sub_in_parent, parent, env=env_p)
        self.assertEqual(p_ign.returncode, 1, p_ign.stderr)
        self.assertIn("gate4_forbidden_product_path_staged:locked_dir/sub_locked", p_ign.stderr)
        _git(parent, "reset", "-q", "--", "locked_dir/sub_locked", ".gitmodules")

        # Path B 120000 symlink policy file inside submodule commit
        sym_sub_dir = sub_in_parent / "adapters" / "sym_b"
        sym_sub_dir.mkdir(parents=True)
        os.symlink("../default/adapter.yml", sym_sub_dir / "adapter.yml")
        _git(sub_in_parent, "add", "adapters/sym_b/adapter.yml")
        _git(sub_in_parent, "commit", "-q", "-m", "add symlink adapter")
        _git(parent, "add", "tools/sub_harness")
        p_sym_b = _run_hook(sub_in_parent, parent, env=env_p)
        self.assertEqual(p_sym_b.returncode, 1, p_sym_b.stderr)
        self.assertIn("non_regular_mode", p_sym_b.stderr)

        # Missing gitlink in parent index -> gate4_harness_not_in_parent_index
        _git(parent, "update-index", "--force-remove", "tools/sub_harness")
        p_miss = _run_hook(sub_in_parent, parent, env=env_p)
        self.assertEqual(p_miss.returncode, 1, p_miss.stderr)
        self.assertIn("gate4_harness_not_in_parent_index", p_miss.stderr)

        # Git failure (corrupt GIT_DIR) -> fail-closed exit 1
        env_bad_git = dict(os.environ, GIT_DIR=str(base / "nonexistent_git_dir"))
        p_git_fail = _run_hook(h_unborn, h_unborn, env=env_bad_git)
        self.assertEqual(p_git_fail.returncode, 1, p_git_fail.stdout + p_git_fail.stderr)

        # Existing virtual-path verify_gate4_commit compatibility
        g4 = _load_gate4_module()
        ok_v, reasons_v = g4.verify_gate4_commit(REPO_ROOT, staged_files=["00_custom/file.c"], adapter_id="default")
        self.assertTrue(ok_v, reasons_v)


if __name__ == "__main__":
    unittest.main()
