"""AgentRx-style structured JSONL execution trace collector."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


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
