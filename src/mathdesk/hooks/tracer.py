"""AgentRx-style structured JSONL execution trace collector."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def resolve_hook_context(
    db: Any,
    payload: dict[str, Any] | None = None,
    *,
    cwd: Path | None = None,
    branch: str = "",
) -> tuple[str, str | None, str]:
    """Resolve `(run_id, lease_id, attribution)` for PreToolUse/PostToolUse/Stop hooks.

    Avoids dumping tool calls into `unassigned.jsonl` when MCP/CLI subagents do not export
    `MATHDESK_RUN_ID` / `MATHDESK_LEASE_ID` into their shell environment.
    """
    pl = payload or {}
    env_run = (os.getenv("MATHDESK_RUN_ID") or "").strip()
    env_lease = (os.getenv("MATHDESK_LEASE_ID") or "").strip() or None
    if env_run:
        return env_run, env_lease, "env"
    if env_lease and db is not None:
        lease = db.get_lease(env_lease)
        if lease:
            return lease["run_id"], lease["id"], "env_lease"

    if db is None:
        return "unassigned", env_lease, "unassigned"

    active = db.get_active_leases()
    if not active:
        return "unassigned", env_lease, "unassigned"

    # 1. Match Claude/Gemini hook payload session_id
    hook_sess = str(pl.get("session_id") or "").strip()
    if hook_sess:
        for l in active:
            if l.get("session_id") == hook_sess:
                return l["run_id"], l["id"], "session"

    # 2. Match worktree_path against payload cwd or process cwd
    eff_cwd = Path(str(pl.get("cwd") or cwd or Path.cwd())).resolve()
    cwd_str = str(eff_cwd)
    for l in active:
        wt = (l.get("worktree_path") or "").strip()
        if wt:
            try:
                wt_resolved = str(Path(wt).resolve())
                if cwd_str == wt_resolved or cwd_str.startswith(wt_resolved + os.sep):
                    return l["run_id"], l["id"], "worktree"
            except OSError:
                pass

    # 3. Match file_path / command against active lease allowed_paths or claim_id
    tool_in = pl.get("tool_input") or pl.get("input") or {}
    target_path = str(tool_in.get("file_path") or tool_in.get("path") or "").strip()
    command = str(tool_in.get("command") or "").strip()
    haystack = f"{target_path} {command}".strip()
    if haystack:
        # Check allowed_paths first
        for l in active:
            for ap in l.get("allowed_paths") or []:
                if ap and ap in haystack:
                    return l["run_id"], l["id"], "path"
        # Check claim_id (e.g. L47, E41) from the lease's task
        conn = db._connect()
        try:
            for l in active:
                trow = conn.execute("SELECT claim_id FROM tasks WHERE id = ?", (l["task_id"],)).fetchone()
                cid = (trow["claim_id"] or "").strip() if trow else ""
                if cid and cid in haystack:
                    return l["run_id"], l["id"], "claim_ref"
        finally:
            conn.close()

    # 4. Match current git branch against active lease branch
    if branch:
        branch_matches = [l for l in active if (l.get("branch") or "").strip() == branch]
        if len(branch_matches) == 1:
            return branch_matches[0]["run_id"], branch_matches[0]["id"], "branch"

    # 5. Sole active lease on the desk
    if len(active) == 1:
        return active[0]["run_id"], active[0]["id"], "sole_active"

    # 6. Most recent active lease for the same model/harness if identifiable, else unassigned
    return "unassigned", env_lease, "unassigned"


def append_trace_event(
    traces_dir: Path,
    run_id: str,
    event_type: str,
    payload: dict[str, Any],
) -> Path:
    traces_dir.mkdir(parents=True, exist_ok=True)
    trace_file = traces_dir / f"{run_id}.jsonl"
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "run_id": run_id,
        "event": event_type,
        **payload,
    }
    with trace_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return trace_file


def load_trace(traces_dir: Path, run_id: str) -> list[dict[str, Any]]:
    trace_file = traces_dir / f"{run_id}.jsonl"
    if not trace_file.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in trace_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return events


def list_recent_traces(traces_dir: Path, limit: int = 20) -> list[dict[str, Any]]:
    if not traces_dir.is_dir():
        return []
    files = sorted(traces_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    result = []
    for f in files[:limit]:
        events = load_trace(traces_dir, f.stem)
        result.append(
            {
                "run_id": f.stem,
                "event_count": len(events),
                "last_ts": events[-1]["ts"] if events else "",
                "events": events[-25:],
            }
        )
    return result


def append_router_decision(
    traces_dir: Path,
    run_id: str,
    *,
    task_id: str,
    role: str,
    subkind: str = "",
    tier: int = 1,
    assigned_model: str,
    quota_headroom_pct: float,
    stop_reason: str = "leased",
    tokens_in: int = 0,
    tokens_cached: int = 0,
    tokens_out: int = 0,
    cache_sticky: bool = False,
) -> Path:
    """Write a compact shadow-telemetry router_decision record to .mathdesk/traces/<run_id>.jsonl."""
    return append_trace_event(
        traces_dir,
        run_id or "router",
        "router_decision",
        {
            "task_id": task_id,
            "role": role,
            "subkind": subkind,
            "tier": int(tier),
            "assigned_model": assigned_model,
            "quota_headroom_pct": round(float(quota_headroom_pct), 4),
            "stop_reason": stop_reason,
            "tokens_in": int(tokens_in),
            "tokens_cached": int(tokens_cached),
            "tokens_out": int(tokens_out),
            "cache_sticky": bool(cache_sticky),
        },
    )
