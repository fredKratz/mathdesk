"""AgentRx-style structural trace auditor to catch the Outcome Fallacy."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mathdesk.hooks.tracer import load_trace
from mathdesk.models import Role

# Lean/CI tools, `mathdesk verify`, and repo-local gate scripts such as local-verify.sh or lemma-check.sh.
REPRODUCTION_RE = re.compile(r"check\.py|lake|lean|pytest|mathdesk\s+verify|[\w-]*(?:verify|check)[\w-]*\.(?:sh|py)\b")


@dataclass
class TraceViolation:
    code: str
    severity: str
    message: str


def audit_run_trace(traces_dir: Path, run_id: str, role: str) -> list[TraceViolation]:
    """Audit a run's JSONL trace for procedural violations even if Gate 1 succeeded."""
    events = load_trace(traces_dir, run_id)
    violations: list[TraceViolation] = []

    if not events:
        violations.append(
            TraceViolation(
                code="missing_trace",
                severity="nit",
                message=f"No telemetry trace recorded for run {run_id}.",
            )
        )
        return violations

    event_types = [e.get("event", "") for e in events]

    # Check if any guardrail blocked an action during the run
    blocked = [e for e in events if e.get("event") == "guard_block"]
    for b in blocked:
        violations.append(
            TraceViolation(
                code="guardrail_triggered",
                severity="important",
                message=f"Blocked action during run: {b.get('reason', 'unknown')}",
            )
        )

    if role == Role.REVIEWER:
        if "blind_submitted" not in event_types:
            violations.append(
                TraceViolation(
                    code="missing_blind_reconstruction",
                    severity="important",
                    message="Reviewer trace lacks a recorded blind_submitted event.",
                )
            )
        tool_events = [e for e in events if e.get("event") == "tool_use"]
        if not tool_events:
            violations.append(
                TraceViolation(
                    code="no_tool_telemetry",
                    severity="nit",
                    message=(
                        "No tool use was recorded for this run, so local reproduction cannot be confirmed. "
                        "The PostToolUse hook files it under this run only when MATHDESK_RUN_ID is set to the run ID."
                    ),
                )
            )
        elif not any(REPRODUCTION_RE.search(str(e.get("command", ""))) for e in tool_events):
            violations.append(
                TraceViolation(
                    code="no_local_reproduction",
                    severity="nit",
                    message="Reviewer trace did not show a local Lean/CI reproduction command.",
                )
            )

    return violations


def audit_summary(traces_dir: Path, run_id: str, role: str) -> dict[str, Any]:
    vs = audit_run_trace(traces_dir, run_id, role)
    return {
        "run_id": run_id,
        "role": role,
        "clean": len(vs) == 0,
        "violations": [{"code": v.code, "severity": v.severity, "message": v.message} for v in vs],
    }
