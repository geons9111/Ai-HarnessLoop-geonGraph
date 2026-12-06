#!/usr/bin/env python3
"""Render PM status.yml, per-Leader board.yml (3 partitions), and events.jsonl into a standalone HTML dashboard.

Strictly read-only on .agents/.tasks/<task_id>/ — preserves single-writer boundaries.
Designed for Antigravity right side-pane artifacts (Stage 1) and later Stage 2 MCP App aux_pane reuse.
"""
from __future__ import annotations

import argparse
import html
import json
import pathlib
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import yaml

ANOMALY_TYPES: List[Tuple[str, str, str]] = [
    ("plan_delayed", "계획 지연", "declared planned_end 초과"),
    ("report_missing", "보고 누락", "verifying/finished 상태에 handoff 미존재"),
    ("process_exited", "프로세스 이탈", "active run PID 소실 및 result.yml 없음"),
    ("no_progress", "무진전 (3창)", "board_watch 3창 연속 진행·로그 증가 없음"),
    ("unobservable", "관측 불능", "실행 프로세스/하트비트 관측 불가"),
]


def _load_yaml_optional(path: pathlib.Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def _load_events_optional(path: pathlib.Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    out: List[Dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except json.JSONDecodeError:
            continue
    return out


def collect_task_snapshot(task_root: pathlib.Path, task_id: str) -> Dict[str, Any]:
    """Collect read-only snapshot of task-request.yml, status.yml, boards, and events.jsonl."""
    task_root = task_root.resolve()
    task_dir = task_root / ".agents" / ".tasks" / task_id
    if not task_dir.is_dir():
        raise FileNotFoundError(f"Task directory not found: {task_dir}")

    req_doc = _load_yaml_optional(task_dir / "task-request.yml")
    status_doc = _load_yaml_optional(task_dir / "status.yml")
    if not status_doc:
        raise FileNotFoundError(f"status.yml missing or empty: {task_dir / 'status.yml'}")

    events = _load_events_optional(task_dir / "events.jsonl")

    req_asg_by_id = {
        a.get("assignment_id"): a
        for a in req_doc.get("assignments", [])
        if isinstance(a, dict) and a.get("assignment_id")
    }
    st_asg_by_id = {
        a.get("assignment_id"): a
        for a in status_doc.get("assignments", [])
        if isinstance(a, dict) and a.get("assignment_id")
    }

    asg_ids: List[str] = []
    for aid in list(st_asg_by_id.keys()) + list(req_asg_by_id.keys()):
        if aid and aid not in asg_ids:
            asg_ids.append(aid)
    asg_dir_root = task_dir / "assignments"
    if asg_dir_root.is_dir():
        for child in sorted(asg_dir_root.iterdir()):
            if child.is_dir() and child.name not in asg_ids:
                asg_ids.append(child.name)

    boards: List[Dict[str, Any]] = []
    for aid in asg_ids:
        bdoc = _load_yaml_optional(task_dir / "assignments" / aid / "board.yml")
        st_asg = st_asg_by_id.get(aid, {})
        req_asg = req_asg_by_id.get(aid, {})

        decl_items = [
            it for it in (bdoc.get("declared_plan") or {}).get("items", []) if isinstance(it, dict)
        ]
        obs_items = [
            it for it in (bdoc.get("observed_actuals") or {}).get("items", []) if isinstance(it, dict)
        ]
        obs_by_step = {str(it.get("step_id")): it for it in obs_items if it.get("step_id")}

        divergences: List[Dict[str, str]] = []
        for dit in decl_items:
            sid = str(dit.get("step_id") or "")
            dstat = str(dit.get("declared_status") or "")
            oit = obs_by_step.get(sid)
            ostat = str(oit.get("observed_status") or "") if oit else ""
            if dstat == "submitted" and ostat in {"failed", "boundary_rejected", "timed_out", "aborted", "unobservable"}:
                divergences.append({
                    "step_id": sid,
                    "declared": dstat,
                    "observed": ostat,
                    "reason": "Leader가 제출 완료로 신고했으나 PMO 실측은 실패/차단 상태",
                })
            elif dstat == "in_progress" and ostat == "passed":
                divergences.append({
                    "step_id": sid,
                    "declared": dstat,
                    "observed": ostat,
                    "reason": "PMO 실측은 통과(passed)이나 Leader 신고 상태 미갱신",
                })

        boards.append({
            "assignment_id": aid,
            "leader_skill": bdoc.get("leader_skill") or req_asg.get("skill_name") or "unassigned",
            "objective": req_asg.get("objective") or "",
            "write_scope": req_asg.get("write_scope") or [],
            "status": st_asg.get("status") or "unknown",
            "plan_version": st_asg.get("plan_version") or (bdoc.get("declared_plan") or {}).get("plan_version") or 1,
            "runs_used": st_asg.get("runs_used", 0),
            "max_runs": st_asg.get("max_runs", (req_asg.get("budget") or {}).get("max_runs", 4)),
            "active_run_id": st_asg.get("active_run_id"),
            "latest_run_id": st_asg.get("latest_run_id"),
            "no_progress_streak": st_asg.get("no_progress_streak", 0),
            "board_present": bool(bdoc),
            "absolute_rules_ref": bdoc.get("absolute_rules_ref") or {},
            "declared_plan": bdoc.get("declared_plan") or {"items": []},
            "observed_actuals": bdoc.get("observed_actuals") or {"items": []},
            "issues": bdoc.get("issues") or [],
            "divergences": divergences,
        })

    anomaly_counts: Dict[str, int] = {k: 0 for k, _, _ in ANOMALY_TYPES}
    for ev in events:
        et = str(ev.get("event_type") or "")
        if et in anomaly_counts:
            anomaly_counts[et] += 1

    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "task_root": str(task_root),
        "task_id": task_id,
        "task_request": req_doc,
        "status": status_doc,
        "boards": boards,
        "events": events,
        "anomaly_counts": anomaly_counts,
    }


def _status_badge(status: Any) -> str:
    s = str(status or "unknown")
    if s in {"passed", "pass", "completed", "verified_closed"}:
        cls = "text-[var(--success)] border-[var(--success)]"
    elif s in {"failed", "fail", "error", "aborted", "boundary_rejected", "escalated", "unobservable"}:
        cls = "text-[var(--error)] border-[var(--error)]"
    elif s in {"running", "verifying", "in_progress", "submitted", "pending_rerun", "timed_out", "waiting_human", "paused_budget", "paused_improvement", "open"}:
        cls = "text-[var(--warning)] border-[var(--warning)]"
    else:
        cls = "text-[var(--muted-foreground)] border-[var(--border)]"
    return f'<span class="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium border bg-[var(--content)] {cls}">{html.escape(s)}</span>'


def _budget_bar(label: str, used: int, limit: int, chart_token: str) -> str:
    safe_limit = max(1, int(limit or 1))
    pct = min(100, int(round((int(used or 0) / safe_limit) * 100)))
    return (
        f'<div class="p-3 rounded-lg bg-[var(--content)] border border-[var(--border)] space-y-1.5">'
        f'  <div class="flex items-center justify-between gap-2 text-xs">'
        f'    <span class="text-[var(--muted-foreground)]">{html.escape(label)}</span>'
        f'    <span class="font-mono tabular-nums font-medium text-[var(--foreground)]">{int(used or 0)} / {int(limit or 0)}</span>'
        f'  </div>'
        f'  <div class="w-full h-2 rounded-full bg-[var(--background)] border border-[var(--border)] overflow-hidden">'
        f'    <div class="h-full rounded-full" style="width:{pct}%;background:{chart_token};"></div>'
        f'  </div>'
        f'</div>'
    )


def render_dashboard_html(snapshot: Dict[str, Any], *, title: Optional[str] = None) -> str:
    """Render collected task snapshot into a self-contained standalone HTML page."""
    tid = str(snapshot["task_id"])
    req = snapshot.get("task_request") or {}
    st = snapshot.get("status") or {}
    boards = snapshot.get("boards") or []
    events = snapshot.get("events") or []
    anomaly_counts = snapshot.get("anomaly_counts") or {}

    lease = st.get("pm_lease") or {}
    usage = st.get("usage") or {}
    budget = req.get("budget") or {}
    gate3 = st.get("gate3_latest") or {}
    crs = st.get("current_result_set") or {}
    req_runs = crs.get("required_runs") or []

    page_title = title or f"geonGraph 상황보고판 · {tid}"

    req_runs_rows = ""
    for rr in req_runs:
        if not isinstance(rr, dict):
            continue
        rsha = str(rr.get("result_sha256") or "null")
        rsha_short = rsha[:18] + "..." if len(rsha) > 20 else rsha
        req_runs_rows += (
            f'<tr class="border-b border-[var(--border)]">'
            f'<td class="py-2 pr-3 font-mono text-xs">{html.escape(str(rr.get("assignment_id", "")))}</td>'
            f'<td class="py-2 pr-3 font-mono text-xs">{html.escape(str(rr.get("step_id", "")))}</td>'
            f'<td class="py-2 pr-3 font-mono text-xs">{html.escape(str(rr.get("run_id", "")))}</td>'
            f'<td class="py-2 pr-3">{_status_badge(rr.get("run_status"))}</td>'
            f'<td class="py-2 pr-3 font-mono text-xs">{html.escape(str(rr.get("facts_verified")))}</td>'
            f'<td class="py-2 font-mono text-xs text-[var(--muted-foreground)]" title="{html.escape(rsha)}">{html.escape(rsha_short)}</td>'
            f'</tr>'
        )
    if not req_runs_rows:
        req_runs_rows = '<tr><td colspan="6" class="py-3 text-xs text-[var(--muted-foreground)]">등록된 required_runs가 없습니다.</td></tr>'

    board_cards_html = ""
    for b in boards:
        rules = b.get("absolute_rules_ref") or {}
        prohibited = rules.get("prohibited_summary") or []
        prohibited_pills = "".join(
            f'<span class="px-2 py-0.5 rounded text-xs bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]">{html.escape(str(p))}</span>'
            for p in prohibited
        ) or '<span class="text-xs text-[var(--muted-foreground)]">등록된 금지 요약 없음</span>'

        decl_items = (b.get("declared_plan") or {}).get("items") or []
        decl_rows = ""
        for it in decl_items:
            if not isinstance(it, dict):
                continue
            decl_rows += (
                f'<tr class="border-b border-[var(--border)]">'
                f'<td class="py-2 pr-3 font-mono text-xs">{html.escape(str(it.get("step_id", "")))}</td>'
                f'<td class="py-2 pr-3 text-xs">{html.escape(str(it.get("work_name", "")))}</td>'
                f'<td class="py-2 pr-3 font-mono text-xs">{html.escape(str(it.get("owner", "")))}</td>'
                f'<td class="py-2 pr-3 font-mono text-xs text-[var(--muted-foreground)]">{html.escape(str(it.get("model", "")))}</td>'
                f'<td class="py-2 pr-3 font-mono text-xs text-[var(--muted-foreground)]">{html.escape(str(it.get("planned_end", "")))}</td>'
                f'<td class="py-2">{_status_badge(it.get("declared_status"))}</td>'
                f'</tr>'
            )
        if not decl_rows:
            decl_rows = '<tr><td colspan="6" class="py-2 text-xs text-[var(--muted-foreground)]">선언된 계획 항목이 없습니다.</td></tr>'

        obs_items = (b.get("observed_actuals") or {}).get("items") or []
        obs_rows = ""
        for it in obs_items:
            if not isinstance(it, dict):
                continue
            hb = it.get("long_running_build_heartbeat")
            hb_txt = json.dumps(hb, ensure_ascii=False) if isinstance(hb, dict) else str(hb or "-")
            obs_rows += (
                f'<tr class="border-b border-[var(--border)]">'
                f'<td class="py-2 pr-3 font-mono text-xs">{html.escape(str(it.get("step_id", "")))}</td>'
                f'<td class="py-2 pr-3 font-mono text-xs">{html.escape(str(it.get("latest_run_id", "")))}</td>'
                f'<td class="py-2 pr-3">{_status_badge(it.get("observed_status"))}</td>'
                f'<td class="py-2 pr-3 font-mono text-xs text-[var(--muted-foreground)]">{html.escape(str(it.get("actual_end", "-")))}</td>'
                f'<td class="py-2 pr-3 font-mono text-xs text-[var(--code-foreground)] break-all">{html.escape(str(it.get("progress_evidence_ref", "-")))}</td>'
                f'<td class="py-2 font-mono text-xs text-[var(--muted-foreground)]">{html.escape(hb_txt)}</td>'
                f'</tr>'
            )
        if not obs_rows:
            obs_rows = '<tr><td colspan="6" class="py-2 text-xs text-[var(--muted-foreground)]">PMO 실측 기록이 아직 없습니다.</td></tr>'

        issues = b.get("issues") or []
        issues_html = ""
        for iss in issues:
            if not isinstance(iss, dict):
                continue
            issues_html += (
                f'<div class="p-2.5 rounded-lg bg-[var(--background)] border border-[var(--border)] flex flex-wrap items-center justify-between gap-2 text-xs">'
                f'  <div class="space-y-0.5">'
                f'    <div class="font-mono font-medium">{html.escape(str(iss.get("issue_id", "ISS")))} · {html.escape(str(iss.get("summary", "")))}</div>'
                f'    <div class="text-[var(--muted-foreground)]">대책: {html.escape(str(iss.get("countermeasure", "-")))}</div>'
                f'  </div>'
                f'  {_status_badge(iss.get("verification_result", "open"))}'
                f'</div>'
            )
        if not issues_html:
            issues_html = '<div class="text-xs text-[var(--muted-foreground)]">열린 과제(issues) 없음</div>'

        div_banner = ""
        for dv in b.get("divergences") or []:
            div_banner += (
                f'<div class="p-2.5 rounded-lg bg-[var(--content)] border border-[var(--warning)] text-xs flex flex-wrap items-center justify-between gap-2">'
                f'  <span><strong class="text-[var(--warning)]">신고·실측 괴리 ({html.escape(dv["step_id"])})</strong>: {html.escape(dv["reason"])}</span>'
                f'  <span class="font-mono">declared={html.escape(dv["declared"])} vs observed={html.escape(dv["observed"])}</span>'
                f'</div>'
            )

        board_cards_html += f'''
        <article class="bg-[var(--card)] border border-[var(--card-border)] rounded-xl p-4 space-y-4">
          <div class="flex flex-wrap items-start justify-between gap-3 border-b border-[var(--border)] pb-3">
            <div class="space-y-1 min-w-0">
              <div class="flex flex-wrap items-center gap-2">
                <span class="font-mono text-sm font-semibold">{html.escape(str(b["assignment_id"]))}</span>
                <span class="px-2 py-0.5 rounded bg-[var(--secondary)] text-[var(--secondary-foreground)] text-xs font-mono">{html.escape(str(b["leader_skill"]))}</span>
                {_status_badge(b["status"])}
                {'' if b["board_present"] else '<span class="px-2 py-0.5 rounded border border-[var(--warning)] text-[var(--warning)] text-xs">board.yml 미생성</span>'}
              </div>
              <p class="text-xs text-[var(--muted-foreground)]">{html.escape(str(b["objective"] or "할당 목적 미기록"))}</p>
            </div>
            <div class="flex flex-wrap gap-2 text-xs font-mono">
              <span class="px-2 py-1 rounded bg-[var(--content)] border border-[var(--border)]">plan v{int(b["plan_version"])}</span>
              <span class="px-2 py-1 rounded bg-[var(--content)] border border-[var(--border)]">runs {int(b["runs_used"])}/{int(b["max_runs"])}</span>
              <span class="px-2 py-1 rounded bg-[var(--content)] border border-[var(--border)]">streak {int(b["no_progress_streak"])}</span>
              <span class="px-2 py-1 rounded bg-[var(--content)] border border-[var(--border)]">latest {html.escape(str(b["latest_run_id"] or "-"))}</span>
            </div>
          </div>
          {div_banner}
          <section class="p-3 rounded-lg bg-[var(--content)] border border-[var(--border)] space-y-2">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <h4 class="text-xs font-semibold uppercase tracking-wide text-[var(--muted-foreground)]">구획 1 · absolute_rules_ref (읽기 전용 / 변경 금지)</h4>
              <span class="font-mono text-xs text-[var(--muted-foreground)]">{html.escape(str(rules.get("requirements_doc", "-")))} · commit {html.escape(str(rules.get("harness_readme_commit", "-"))[:12])}</span>
            </div>
            <div class="flex flex-wrap gap-1.5">{prohibited_pills}</div>
          </section>
          <section class="p-3 rounded-lg bg-[var(--content)] border border-[var(--border)] space-y-2">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <h4 class="text-xs font-semibold">구획 2A · declared_plan &amp; issues (단일 writer: {html.escape(str(b["leader_skill"]))})</h4>
              <span class="font-mono text-xs text-[var(--muted-foreground)]">updated {html.escape(str((b.get("declared_plan") or {}).get("updated_at", "-")))}</span>
            </div>
            <div class="w-full overflow-x-auto">
              <table class="w-full text-left border-collapse">
                <thead><tr class="border-b border-[var(--border)] text-xs text-[var(--muted-foreground)]">
                  <th class="py-1.5 pr-3">Step</th><th class="py-1.5 pr-3">작업명</th><th class="py-1.5 pr-3">담당</th><th class="py-1.5 pr-3">모델</th><th class="py-1.5 pr-3">계획 종료</th><th class="py-1.5">신고 상태</th>
                </tr></thead>
                <tbody>{decl_rows}</tbody>
              </table>
            </div>
            <div class="pt-1 space-y-1.5">{issues_html}</div>
          </section>
          <section class="p-3 rounded-lg bg-[var(--content)] border border-[var(--border)] space-y-2">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <h4 class="text-xs font-semibold">구획 2B · observed_actuals (단일 writer: PMO 전용 · 실행 증적 반영)</h4>
              <span class="font-mono text-xs text-[var(--muted-foreground)]">updated {html.escape(str((b.get("observed_actuals") or {}).get("updated_at", "-")))}</span>
            </div>
            <div class="w-full overflow-x-auto">
              <table class="w-full text-left border-collapse">
                <thead><tr class="border-b border-[var(--border)] text-xs text-[var(--muted-foreground)]">
                  <th class="py-1.5 pr-3">Step</th><th class="py-1.5 pr-3">최신 Run</th><th class="py-1.5 pr-3">실측 상태</th><th class="py-1.5 pr-3">실측 종료</th><th class="py-1.5 pr-3">증적 경로</th><th class="py-1.5">빌드 하트비트</th>
                </tr></thead>
                <tbody>{obs_rows}</tbody>
              </table>
            </div>
          </section>
        </article>
        '''

    if not board_cards_html:
        board_cards_html = '<div class="bg-[var(--card)] border border-[var(--card-border)] rounded-xl p-4 text-xs text-[var(--muted-foreground)]">할당된 Skill Leader 상황판이 없습니다.</div>'

    anomaly_cards_html = ""
    max_streak = max([int(b.get("no_progress_streak", 0)) for b in boards] or [0])
    for code, kor_label, desc in ANOMALY_TYPES:
        cnt = int(anomaly_counts.get(code, 0))
        extra = f" · streak {max_streak}" if code == "no_progress" and max_streak > 0 else ""
        tone = "border-[var(--error)] text-[var(--error)]" if cnt > 0 else (
            "border-[var(--warning)] text-[var(--warning)]" if (code == "no_progress" and max_streak > 0) else "border-[var(--border)] text-[var(--success)]"
        )
        anomaly_cards_html += (
            f'<div class="p-3 rounded-lg bg-[var(--content)] border {tone} space-y-1">'
            f'  <div class="flex items-center justify-between gap-2">'
            f'    <span class="text-xs font-semibold">{html.escape(kor_label)}</span>'
            f'    <span class="font-mono text-xs font-bold">{cnt}건{html.escape(extra)}</span>'
            f'  </div>'
            f'  <div class="font-mono text-xs text-[var(--muted-foreground)]">{html.escape(code)}</div>'
            f'  <div class="text-xs text-[var(--muted-foreground)]">{html.escape(desc)}</div>'
            f'</div>'
        )

    snapshot_json = json.dumps(
        {
            "task_id": tid,
            "task_root": snapshot["task_root"],
            "request_version": st.get("request_version", 1),
            "lease_id": lease.get("lease_id", ""),
            "lease_epoch": lease.get("lease_epoch", 1),
            "assignments": [b["assignment_id"] for b in boards],
            "events": events,
        },
        ensure_ascii=False,
    ).replace("</", "<\\/")

    rs_hash = str(crs.get("result_set_hash") or "null")
    rs_hash_short = rs_hash[:22] + "..." if len(rs_hash) > 24 else rs_hash

    return f'''<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{html.escape(page_title)}</title>
  <script src="https://www.gstatic.com/antigravity/web/dev/tailwindcss.min.js"></script>
</head>
<body class="bg-[var(--background)] text-[var(--foreground)] antialiased m-0 p-4 md:p-6">
  <div class="max-w-5xl mx-auto space-y-4 min-w-0">
    <!-- Top Header -->
    <header class="bg-[var(--card)] border border-[var(--card-border)] rounded-xl p-4 space-y-3">
      <div class="flex flex-wrap items-start justify-between gap-3">
        <div class="space-y-1 min-w-0">
          <div class="flex flex-wrap items-center gap-2">
            <h1 class="text-base font-bold tracking-tight">geonGraph PM · 리더 상황보고판</h1>
            <span class="font-mono text-xs px-2 py-0.5 rounded bg-[var(--content)] border border-[var(--border)]">{html.escape(tid)}</span>
            {_status_badge(st.get("task_status"))}
            <span class="font-mono text-xs text-[var(--muted-foreground)]">req v{int(st.get("request_version", 1))}</span>
          </div>
          <p class="text-xs text-[var(--muted-foreground)]">단일 writer 불변 규칙(status.yml=PMO / declared_plan·issues=Leader / observed_actuals=PMO) 기반 읽기 전용 관제판 · Stage 1 (Stage 2 MCP App aux_pane 연동 대비)</p>
        </div>
        <div class="text-right text-xs font-mono text-[var(--muted-foreground)]">
          <div>updated: {html.escape(str(st.get("updated_at", "-")))}</div>
          <div>rendered: {html.escape(str(snapshot["generated_at"]))}</div>
        </div>
      </div>

      <!-- View Tabs -->
      <nav class="flex flex-wrap gap-2 pt-1 border-t border-[var(--border)] overflow-x-auto whitespace-nowrap" aria-label="상황판 구획 전환">
        <button data-tab="all" class="tab-btn px-3 py-1.5 rounded-lg text-xs font-medium bg-[var(--primary)] text-[var(--primary-foreground)]">전체 상황</button>
        <button data-tab="pm" class="tab-btn px-3 py-1.5 rounded-lg text-xs font-medium bg-[var(--secondary)] text-[var(--secondary-foreground)] border border-[var(--border)]">PM 현황 · 예산</button>
        <button data-tab="leaders" class="tab-btn px-3 py-1.5 rounded-lg text-xs font-medium bg-[var(--secondary)] text-[var(--secondary-foreground)] border border-[var(--border)]">리더 상황판 (3구획)</button>
        <button data-tab="watch" class="tab-btn px-3 py-1.5 rounded-lg text-xs font-medium bg-[var(--secondary)] text-[var(--secondary-foreground)] border border-[var(--border)]">5종 감시 · 이벤트 ({len(events)})</button>
        <button data-tab="intervene" class="tab-btn px-3 py-1.5 rounded-lg text-xs font-medium bg-[var(--secondary)] text-[var(--secondary-foreground)] border border-[var(--border)]">PM 직접 개입</button>
      </nav>
    </header>

    <!-- Section 1: PM Global Status -->
    <section data-section="pm" class="section-block bg-[var(--card)] border border-[var(--card-border)] rounded-xl p-4 space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <h2 class="text-sm font-semibold">1. PM 전체 상황판 (status.yml · 단일 writer: PMO)</h2>
        <span class="text-xs font-mono text-[var(--muted-foreground)]">result_set_hash: <span title="{html.escape(rs_hash)}">{html.escape(rs_hash_short)}</span></span>
      </div>

      <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
        <div class="p-3 rounded-lg bg-[var(--content)] border border-[var(--border)] space-y-1 text-xs">
          <div class="text-[var(--muted-foreground)] font-medium">활성 PM Lease (pm_lease)</div>
          <div class="font-mono font-semibold">{html.escape(str(lease.get("holder_client", "-")))} · epoch {int(lease.get("lease_epoch", 0))}</div>
          <div class="font-mono text-[var(--muted-foreground)] break-all">{html.escape(str(lease.get("lease_id", "-")))}</div>
          <div class="font-mono text-[var(--muted-foreground)]">session: {html.escape(str(lease.get("holder_session_id", "-")))}</div>
        </div>
        <div class="p-3 rounded-lg bg-[var(--content)] border border-[var(--border)] space-y-1 text-xs">
          <div class="text-[var(--muted-foreground)] font-medium">Gate 3 최신 판정 (gate3_latest)</div>
          <div class="flex items-center gap-2">{_status_badge(gate3.get("overall_status") or "not_run")} <span class="font-mono">{html.escape(str(gate3.get("evidence_id") or "-"))}</span></div>
          <div class="font-mono text-[var(--muted-foreground)]">executed: {html.escape(str(gate3.get("executed_at") or "-"))}</div>
          <div class="text-[var(--muted-foreground)]">target_git_root: <span class="font-mono">{html.escape(str(req.get("target_git_root", "-")))}</span></div>
        </div>
        <div class="p-3 rounded-lg bg-[var(--content)] border border-[var(--border)] space-y-1 text-xs">
          <div class="text-[var(--muted-foreground)] font-medium">작업 목적 · 일시중지 사유</div>
          <div class="text-[var(--foreground)]">{html.escape(str(req.get("purpose", "-")))}</div>
          <div class="font-mono text-[var(--muted-foreground)]">pause_reason: {html.escape(str(st.get("pause_reason")))}</div>
        </div>
      </div>

      <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
        {_budget_bar("총 실행 횟수 (runs_total)", usage.get("runs_total", 0), budget.get("max_runs_total", 12), "var(--chart-1)")}
        {_budget_bar("경과 시간 (wall_minutes)", usage.get("wall_minutes_elapsed", 0), budget.get("max_wall_minutes", 120), "var(--chart-2)")}
        {_budget_bar("외부 모델 호출 (external_calls)", usage.get("external_calls_used", 0), budget.get("max_external_calls", 10), "var(--chart-3)")}
      </div>

      <div class="p-3 rounded-lg bg-[var(--content)] border border-[var(--border)] space-y-2">
        <h3 class="text-xs font-semibold text-[var(--muted-foreground)]">필수 결과 세트 (current_result_set.required_runs)</h3>
        <div class="w-full overflow-x-auto">
          <table class="w-full text-left border-collapse">
            <thead><tr class="border-b border-[var(--border)] text-xs text-[var(--muted-foreground)]">
              <th class="py-1.5 pr-3">Assignment</th><th class="py-1.5 pr-3">Step</th><th class="py-1.5 pr-3">Run ID</th><th class="py-1.5 pr-3">Status</th><th class="py-1.5 pr-3">facts_verified</th><th class="py-1.5">result_sha256</th>
            </tr></thead>
            <tbody>{req_runs_rows}</tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- Section 2: Skill Leader 3-Partition Boards -->
    <section data-section="leaders" class="section-block space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2 px-1">
        <h2 class="text-sm font-semibold">2. Skill Leader 상황보고판 (3구획 권한 분리 · board.yml)</h2>
        <span class="text-xs text-[var(--muted-foreground)]">총 {len(boards)}개 할당</span>
      </div>
      {board_cards_html}
    </section>

    <!-- Section 3: 5-Way Anomaly Watch + Events Timeline -->
    <section data-section="watch" class="section-block bg-[var(--card)] border border-[var(--card-border)] rounded-xl p-4 space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <h2 class="text-sm font-semibold">3. board_watch 5종 이상 감시 · events.jsonl 이력</h2>
        <div class="flex flex-wrap gap-1.5">
          <button data-evfilter="all" class="ev-filter-btn px-2.5 py-1 rounded text-xs font-medium bg-[var(--primary)] text-[var(--primary-foreground)]">전체</button>
          <button data-evfilter="alert" class="ev-filter-btn px-2.5 py-1 rounded text-xs font-medium bg-[var(--secondary)] text-[var(--secondary-foreground)] border border-[var(--border)]">경고·오류</button>
          <button data-evfilter="watch" class="ev-filter-btn px-2.5 py-1 rounded text-xs font-medium bg-[var(--secondary)] text-[var(--secondary-foreground)] border border-[var(--border)]">5종 감시</button>
          <button data-evfilter="pm" class="ev-filter-btn px-2.5 py-1 rounded text-xs font-medium bg-[var(--secondary)] text-[var(--secondary-foreground)] border border-[var(--border)]">PM/게이트</button>
        </div>
      </div>
      <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-2.5">
        {anomaly_cards_html}
      </div>
      <div id="events-list" class="space-y-2"></div>
    </section>

    <!-- Section 4: PM / Leader Intervention Command Builder -->
    <section data-section="intervene" class="section-block bg-[var(--card)] border border-[var(--card-border)] rounded-xl p-4 space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <h2 class="text-sm font-semibold">4. PM · 리더 직접 개입 도구 (inbox 명령 / CLI 빌더)</h2>
        <span class="text-xs text-[var(--muted-foreground)]">상황판 직접 수정 금지 · 정식 inbox/CLI 경로만 생성</span>
      </div>
      <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-2.5 text-xs">
        <label class="space-y-1 block">
          <span class="text-[var(--muted-foreground)]">개입 동작</span>
          <select id="act-kind" class="w-full px-2.5 py-1.5 rounded bg-[var(--content)] border border-[var(--border)] text-[var(--foreground)]">
            <option value="handover">PM 세션 인수 (handover)</option>
            <option value="approve_rerun">재실행 승인 (approve_rerun)</option>
            <option value="abort_run">실행 중단 (abort-run)</option>
            <option value="stop_gate">Gate 3 재심사 (stop_gate)</option>
          </select>
        </label>
        <label class="space-y-1 block">
          <span class="text-[var(--muted-foreground)]">Assignment ID</span>
          <input id="act-asg" type="text" value="{html.escape(boards[0]["assignment_id"] if boards else "ASG-01")}" class="w-full px-2.5 py-1.5 rounded bg-[var(--content)] border border-[var(--border)] font-mono text-[var(--foreground)]" />
        </label>
        <label class="space-y-1 block">
          <span class="text-[var(--muted-foreground)]">Step / Run ID</span>
          <input id="act-target" type="text" value="STEP-01" class="w-full px-2.5 py-1.5 rounded bg-[var(--content)] border border-[var(--border)] font-mono text-[var(--foreground)]" />
        </label>
        <label class="space-y-1 block">
          <span class="text-[var(--muted-foreground)]">Session / Client</span>
          <input id="act-session" type="text" value="antigravity:session-002" class="w-full px-2.5 py-1.5 rounded bg-[var(--content)] border border-[var(--border)] font-mono text-[var(--foreground)]" />
        </label>
      </div>
      <div class="p-3 rounded-lg bg-[var(--content)] border border-[var(--border)] space-y-2">
        <div class="flex items-center justify-between gap-2">
          <span class="text-xs font-medium text-[var(--muted-foreground)]">생성된 실행 명령 · inbox YAML 미리보기</span>
          <button id="copy-cmd-btn" class="px-2.5 py-1 rounded text-xs font-medium bg-[var(--primary)] text-[var(--primary-foreground)]">명령 복사</button>
        </div>
        <pre id="cmd-preview" class="text-xs font-mono text-[var(--code-foreground)] whitespace-pre-wrap break-all m-0"></pre>
      </div>
    </section>
  </div>

  <script id="board-data" type="application/json">{snapshot_json}</script>
  <script>
    (function () {{
      const dataEl = document.getElementById("board-data");
      const DATA = JSON.parse(dataEl ? dataEl.textContent : "{{}}");
      const events = Array.isArray(DATA.events) ? DATA.events : [];
      const anomalySet = new Set(["plan_delayed", "report_missing", "process_exited", "no_progress", "unobservable"]);
      const pmSet = new Set(["handover", "pm_command_accepted", "pm_command_rejected", "gate3_executed", "task_completed", "task_aborted", "rerun_approved"]);

      // 1. Tab switching
      const tabBtns = document.querySelectorAll(".tab-btn");
      const sections = document.querySelectorAll(".section-block");
      tabBtns.forEach((btn) => {{
        btn.addEventListener("click", () => {{
          const target = btn.getAttribute("data-tab");
          tabBtns.forEach((b) => {{
            const active = b === btn;
            b.className = active
              ? "tab-btn px-3 py-1.5 rounded-lg text-xs font-medium bg-[var(--primary)] text-[var(--primary-foreground)]"
              : "tab-btn px-3 py-1.5 rounded-lg text-xs font-medium bg-[var(--secondary)] text-[var(--secondary-foreground)] border border-[var(--border)]";
          }});
          sections.forEach((sec) => {{
            const name = sec.getAttribute("data-section");
            sec.style.display = (target === "all" || target === name) ? "" : "none";
          }});
        }});
      }});

      // 2. Events filtering & rendering
      const evContainer = document.getElementById("events-list");
      const evBtns = document.querySelectorAll(".ev-filter-btn");
      let activeFilter = "all";

      function esc(s) {{
        return String(s == null ? "" : s)
          .replace(/&/g, "&amp;")
          .replace(/</g, "&lt;")
          .replace(/>/g, "&gt;")
          .replace(/"/g, "&quot;");
      }}

      function renderEvents() {{
        const filtered = events.filter((ev) => {{
          if (activeFilter === "alert") return ev.severity === "warn" || ev.severity === "error";
          if (activeFilter === "watch") return anomalySet.has(ev.event_type);
          if (activeFilter === "pm") return pmSet.has(ev.event_type);
          return true;
        }});
        if (!filtered.length) {{
          evContainer.innerHTML = '<div class="p-3 rounded-lg bg-[var(--content)] border border-[var(--border)] text-xs text-[var(--muted-foreground)]">표시할 이벤트가 없습니다.</div>';
          return;
        }}
        evContainer.innerHTML = filtered.slice().reverse().map((ev) => {{
          const sev = ev.severity || "info";
          const sevCls = sev === "error"
            ? "text-[var(--error)] border-[var(--error)]"
            : (sev === "warn" ? "text-[var(--warning)] border-[var(--warning)]" : "text-[var(--success)] border-[var(--border)]");
          const refs = [ev.assignment_id, ev.run_id].filter(Boolean).join(" / ");
          return (
            '<div class="p-2.5 rounded-lg bg-[var(--content)] border border-[var(--border)] flex flex-wrap items-start justify-between gap-2 text-xs">' +
              '<div class="space-y-0.5 min-w-0">' +
                '<div class="flex flex-wrap items-center gap-2">' +
                  '<span class="font-mono text-[var(--muted-foreground)]">#' + esc(ev.seq) + '</span>' +
                  '<span class="px-1.5 py-0.5 rounded border font-mono ' + sevCls + '">' + esc(sev) + '</span>' +
                  '<span class="font-mono font-semibold">' + esc(ev.event_type) + '</span>' +
                  (refs ? '<span class="font-mono text-[var(--muted-foreground)]">' + esc(refs) + '</span>' : '') +
                '</div>' +
                '<div>' + esc(ev.summary) + '</div>' +
                (ev.evidence_ref ? '<div class="font-mono text-[var(--code-foreground)] break-all">' + esc(ev.evidence_ref) + '</div>' : '') +
              '</div>' +
              '<span class="font-mono text-[var(--muted-foreground)]">' + esc(ev.ts) + '</span>' +
            '</div>'
          );
        }}).join("");
      }}

      evBtns.forEach((btn) => {{
        btn.addEventListener("click", () => {{
          activeFilter = btn.getAttribute("data-evfilter") || "all";
          evBtns.forEach((b) => {{
            const active = b === btn;
            b.className = active
              ? "ev-filter-btn px-2.5 py-1 rounded text-xs font-medium bg-[var(--primary)] text-[var(--primary-foreground)]"
              : "ev-filter-btn px-2.5 py-1 rounded text-xs font-medium bg-[var(--secondary)] text-[var(--secondary-foreground)] border border-[var(--border)]";
          }});
          renderEvents();
        }});
      }});
      renderEvents();

      // 3. PM / Leader command builder
      const actKind = document.getElementById("act-kind");
      const actAsg = document.getElementById("act-asg");
      const actTarget = document.getElementById("act-target");
      const actSession = document.getElementById("act-session");
      const cmdPreview = document.getElementById("cmd-preview");
      const copyBtn = document.getElementById("copy-cmd-btn");

      function buildCommand() {{
        const kind = actKind.value;
        const asg = (actAsg.value || "ASG-01").trim();
        const tgt = (actTarget.value || "STEP-01").trim();
        const sessRaw = (actSession.value || "antigravity:session-002").trim();
        const parts = sessRaw.split(":");
        const client = parts[0] || "antigravity";
        const sessionId = parts[1] || "session-002";
        const root = DATA.task_root || ".";
        const tid = DATA.task_id || "HRN-20261206-001";

        if (kind === "handover") {{
          return 'bash scripts/pmo.sh handover --task-root "' + root + '" --task-id "' + tid + '" --client "' + client + '" --session-id "' + sessionId + '"';
        }}
        if (kind === "abort_run") {{
          const runId = tgt.startsWith("RUN-") ? tgt : "RUN-001";
          return 'python3 scripts/pmo.py abort-run --task-root "' + root + '" --task-id "' + tid + '" --run-id "' + runId + '" --reason manual_abort';
        }}
        if (kind === "stop_gate") {{
          return 'python3 scripts/stop_gate.py --task-root "' + root + '" --task-id "' + tid + '"';
        }}
        return (
          '# inbox/CMD-rerun.yml 작성 후 pmo.sh submit 실행\\n' +
          'action: "approve_rerun"\\n' +
          'task_id: "' + tid + '"\\n' +
          'request_version: ' + (DATA.request_version || 1) + '\\n' +
          'sender_role: "pm"\\n' +
          'sender_client: "' + client + '"\\n' +
          'sender_id: "' + sessionId + '"\\n' +
          'lease_id: "' + (DATA.lease_id || "LEASE-...") + '"\\n' +
          'lease_epoch: ' + (DATA.lease_epoch || 1) + '\\n' +
          'target_assignment_id: "' + asg + '"\\n' +
          'target_step_id: "' + tgt + '"\\n' +
          '# 실행:\\n' +
          'bash scripts/pmo.sh submit --task-root "' + root + '" --task-id "' + tid + '" --command-file inbox/CMD-rerun.yml'
        );
      }}

      function refreshCmd() {{
        cmdPreview.textContent = buildCommand();
      }}
      [actKind, actAsg, actTarget, actSession].forEach((el) => el.addEventListener("input", refreshCmd));
      refreshCmd();

      copyBtn.addEventListener("click", async () => {{
        try {{
          await navigator.clipboard.writeText(cmdPreview.textContent || "");
          copyBtn.textContent = "복사됨";
          setTimeout(() => {{ copyBtn.textContent = "명령 복사"; }}, 1500);
        }} catch (_err) {{
          copyBtn.textContent = "수동 선택 복사";
        }}
      }});
    }})();
  </script>
</body>
</html>
'''


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Render read-only geonGraph PM & Skill Leader status dashboard HTML")
    parser.add_argument("--task-root", required=True, help="Root containing .agents/.tasks/<task-id>/")
    parser.add_argument("--task-id", required=True, help="Task ID (e.g. HRN-20261206-001)")
    parser.add_argument("--output", required=True, help="Output HTML file path")
    parser.add_argument("--title", default=None, help="Optional page title")
    args = parser.parse_args(argv)

    snap = collect_task_snapshot(pathlib.Path(args.task_root), args.task_id)
    html_out = render_dashboard_html(snap, title=args.title)
    out_path = pathlib.Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html_out, encoding="utf-8", newline="\n")
    print(json.dumps({"ok": True, "task_id": args.task_id, "output": str(out_path), "boards": len(snap["boards"]), "events": len(snap["events"])}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
