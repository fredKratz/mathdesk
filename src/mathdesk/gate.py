"""Gate 1 enforcement: a Lean proof only reaches the desk, or a passing review, if the gate accepts it.

Everything here fails closed. The gate must exit 0, print an accepting JSON verdict and report the
axioms used. Anything less is a rejection.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mathdesk.config import ProjectConfig
from mathdesk.db import DeskDB
from mathdesk.hooks.tracer import append_trace_event
from mathdesk.lean import _find_bin, run_gate1_check
from mathdesk.models import TRANSLATION_CHECK_LABEL, Role, Verdict

STANDARD_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
AXIOMS_RE = re.compile(r"'([^']+(?:'+[^' ]*)*)' (?:depends on axioms:\s*\[([^\]]*)\]|does not depend on any axioms)")
LANE_RE = re.compile(r"[A-Za-z0-9][\w.-]*")
SCOPE_RE = re.compile(r"^\s*(?:noncomputable\s+)?(namespace|section|end)\b[ \t]*([\w.']*)")
THEOREM_RE = re.compile(r"^\s*(?:@\[[^\]]*\]\s*)*(?:(?:private|protected|noncomputable)\s+)*(?:theorem|lemma)\s+([\w.']+)")


class GateRefused(ValueError):
    """The gate did not accept the proof, so nothing was recorded."""


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _reject(reason: str, **extra: Any) -> dict[str, Any]:
    return {"verdict": "rejected", "reason": reason, "axioms": [], **extra}


def _parse_axioms(text: str) -> dict[str, set[str]]:
    """Map each declaration in `#print axioms` output to the axioms it uses."""
    found: dict[str, set[str]] = {}
    for name, axioms in AXIOMS_RE.findall(text):
        found.setdefault(name, set()).update(a.strip() for a in axioms.split(",") if a.strip())
    return found


def _axioms_from_report(report: dict[str, Any], lane: str) -> list[str] | None:
    """Axioms from a gate's JSON: a top-level `axioms` list, or ci/check.py's `lanes.<lane>.axiom_lines`."""
    if isinstance(report.get("axioms"), list):
        return sorted({str(a) for a in report["axioms"]})
    lane_report = (report.get("lanes") or {}).get(lane) or {}
    found = _parse_axioms("\n".join(lane_report.get("axiom_lines") or []))
    return sorted(set().union(*found.values())) if found else None


def _run_command_gate(cfg: ProjectConfig, lane: str, lean_file: str) -> dict[str, Any]:
    if not LANE_RE.fullmatch(lane):
        return _reject(f"claim ID {lane!r} cannot be passed to the gate command")
    # Placeholders are filled after splitting and no shell is used, so names cannot inject arguments.
    argv = [part.replace("{lane}", lane).replace("{file}", lean_file) for part in shlex.split(cfg.gate_command)]
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        res = subprocess.run(argv, cwd=cfg.repo_path, env=env, capture_output=True, text=True, check=False)
    except OSError as exc:
        return _reject(f"gate command could not be run: {exc}")
    output = res.stdout + res.stderr
    try:
        report = json.loads(res.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        report = None
    if not isinstance(report, dict):
        return _reject(f"gate printed no JSON verdict (exit {res.returncode})", output=output)
    if res.returncode != 0 or report.get("verdict") != "accepted":
        why = report.get("reason") or (((report.get("lanes") or {}).get(lane)) or {}).get("reason")
        detail = f": {why}" if why else ""
        return _reject(f"gate verdict {report.get('verdict')!r}, exit {res.returncode}{detail}", output=output)
    axioms = _axioms_from_report(report, lane)
    if axioms is None:
        return _reject(f"gate accepted but reported no axioms for {lane}", output=output)
    return {"verdict": "accepted", "axioms": axioms, "output": output}


def _theorem_names(source: str) -> list[str]:
    """Full names of the theorems in a Lean file, following `namespace`, `section` and `end`."""
    scopes: list[tuple[str, str]] = []
    names: list[str] = []
    for line in source.splitlines():
        if m := SCOPE_RE.match(line):
            if m.group(1) == "end":
                if scopes:
                    scopes.pop()
            else:
                scopes.append((m.group(1), m.group(2)))
        elif m := THEOREM_RE.match(line):
            names.append(".".join([n for kind, n in scopes if kind == "namespace"] + [m.group(1)]))
    return names


def _run_builtin_gate(cfg: ProjectConfig, lean_file: str, wanted: list[str]) -> dict[str, Any]:
    """Source policy, a Lean build, and `#print axioms` for the claim's theorems."""
    policy = run_gate1_check(cfg.repo_path, lean_file, cfg.pinned_statement_file, run_lean_build=False)
    if policy["verdict"] != "accepted":
        return _reject(policy["reason"])
    source = (cfg.repo_path / lean_file).read_text(encoding="utf-8")
    if "#exit" in source:
        return _reject("restricted token found: #exit")

    theorems = _theorem_names(source)
    names = theorems
    if wanted:
        names = [t for t in theorems if any(t == w or t.endswith(f".{w}") for w in wanted)]
        missing = [w for w in wanted if not any(t == w or t.endswith(f".{w}") for t in theorems)]
        if missing:
            return _reject(f"not a theorem in {lean_file}: {', '.join(missing)}")
    if not names:
        return _reject(f"no theorem found in {lean_file}")

    lake = _find_bin("lake")
    if lake is None:
        return _reject("lake not found, so the proof could not be checked")
    first_audit_line = len(source.splitlines()) + 1
    audited = "\n".join([*source.splitlines(), *(f"#print axioms {n}" for n in names)]) + "\n"
    workspace = Path(cfg.lts_lean_project).expanduser() if cfg.lts_lean_project else cfg.repo_path
    with tempfile.TemporaryDirectory() as tmp:
        scratch = Path(tmp) / Path(lean_file).name
        scratch.write_text(audited, encoding="utf-8")
        res = subprocess.run(
            [lake, "env", "lean", "--json", str(scratch)], cwd=workspace, capture_output=True, text=True, check=False
        )
    output = res.stdout + res.stderr
    if res.returncode != 0:
        return _reject("Lean compilation failed", output=output)
    audit_text = []
    for line in res.stdout.splitlines():
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        # Only trust messages from the lines added above, not ones the proof file printed itself.
        if isinstance(message, dict) and (message.get("pos") or {}).get("line", 0) >= first_audit_line:
            audit_text.append(str(message.get("data", "")))
    found = _parse_axioms("\n".join(audit_text))
    unaudited = [n for n in names if n not in found]
    if unaudited:
        return _reject(f"Lean reported no axioms for {', '.join(unaudited)}", output=output)
    return {"verdict": "accepted", "axioms": sorted(set().union(*found.values())), "output": output}


def run_claim_gate(cfg: ProjectConfig, claim: dict[str, Any]) -> dict[str, Any]:
    """Run Gate 1 on a claim's Lean file. The verdict is accepted, rejected or not_applicable."""
    lean_file = claim["lean_file"]
    if lean_file and not lean_file.endswith(".lean"):
        return {"verdict": "not_applicable", "reason": f"{lean_file} is not a Lean file", "axioms": []}
    if not lean_file:
        return _reject(
            f"claim {claim['id']} has no Lean file recorded. Set it with "
            f"`mathdesk claim set-lean {claim['id']} <file.lean>`"
        )
    path = cfg.repo_path / lean_file
    if not path.is_file():
        return _reject(f"Lean file not found: {lean_file}")

    before = _sha256(path)
    if cfg.gate_command:
        res = _run_command_gate(cfg, claim["id"], lean_file)
    else:
        res = _run_builtin_gate(cfg, lean_file, claim["lean_decls"])
    res |= {"file": lean_file, "file_sha256": before, "command": cfg.gate_command or "built-in"}
    if res["verdict"] != "accepted":
        return res
    if not path.is_file() or _sha256(path) != before:
        return {**res, "verdict": "rejected", "reason": f"{lean_file} changed while the gate was running"}
    if extra := set(res["axioms"]) - STANDARD_AXIOMS:
        return {**res, "verdict": "rejected", "reason": f"non-standard axioms: {', '.join(sorted(extra))}"}
    return res


def _enforce(cfg: ProjectConfig, db: DeskDB, lease: dict[str, Any], claim: dict[str, Any]) -> dict[str, Any]:
    """Run the gate for a lease, log it, and raise GateRefused unless it passes or does not apply."""
    db.heartbeat(lease["id"])  # a gate run can take minutes
    gate = run_claim_gate(cfg, claim)
    output = gate.pop("output", "")
    cfg.traces_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    log = cfg.traces_dir / f"gate-{lease['id']}-{stamp}.log"
    log.write_text(json.dumps(gate, indent=2) + "\n\n" + output, encoding="utf-8")
    append_trace_event(cfg.traces_dir, lease["run_id"], "gate_run", {**gate, "log": str(log)})
    if gate["verdict"] == "rejected":
        raise GateRefused(f"Gate 1 rejected {claim['id']}: {gate['reason']}. Nothing was recorded. Log: {log}")
    return gate


def _lease_claim(db: DeskDB, lease: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    task = next(t for t in db.list_tasks() if t["id"] == lease["task_id"])
    return task, db.get_claim(task["claim_id"]) if task["claim_id"] else None


def gated_author_submit(
    cfg: ProjectConfig,
    db: DeskDB,
    *,
    lease_id: str,
    commit_sha: str,
    summary: str,
    claimed_axioms: list[str] | None = None,
) -> dict[str, Any]:
    """Submit work. An author's Lean claim must pass Gate 1, and the axioms recorded are the gate's."""
    gate: dict[str, Any] = {"verdict": "not_applicable", "reason": "not an author submission on a claim", "axioms": []}
    lease = db.get_lease(lease_id)
    if lease and lease["status"] == "active" and lease["role"] == Role.AUTHOR:
        _, claim = _lease_claim(db, lease)
        if claim:
            gate = _enforce(cfg, db, lease, claim)
    res = db.submit_author_outcome(
        lease_id=lease_id,
        commit_sha=commit_sha,
        summary=summary,
        axioms=gate["axioms"],
        gate1_passed=True if gate["verdict"] == "accepted" else None,
        gate=gate,
    )
    res["gate"] = gate
    if claimed_axioms and gate["verdict"] == "accepted" and set(claimed_axioms) - {"none"} != set(gate["axioms"]):
        res["warning"] = (
            f"The axioms you gave ({', '.join(claimed_axioms)}) differ from the gate's "
            f"({', '.join(gate['axioms']) or 'none'}). The gate's were recorded."
        )
    return res


def gated_review_verdict(
    cfg: ProjectConfig,
    db: DeskDB,
    *,
    lease_id: str,
    verdict: str,
    findings: list[dict[str, str]] | None = None,
    reproduced_commands: str = "",
) -> dict[str, Any]:
    """Record a review. A pass that would grant Gate 2 on a Lean claim re-runs Gate 1 on the submitted file."""
    gate: dict[str, Any] | None = None
    lease = db.get_lease(lease_id)
    passing = verdict in (Verdict.PASS, Verdict.PASS_WITH_FINDINGS)
    # Leases that fail these checks are refused by the database call below.
    if passing and lease and lease["status"] == "active" and lease["role"] == Role.REVIEWER and lease["blind_submitted"]:
        task, claim = _lease_claim(db, lease)
        if claim and claim["lean_file"].endswith(".lean") and TRANSLATION_CHECK_LABEL not in task["title"]:
            submission = db.latest_author_submission(claim["id"])
            if submission is not None:
                recorded = (submission.get("gate") or {}).get("file_sha256")
                if not recorded:
                    raise GateRefused(
                        f"{claim['id']} has no gate record from its author's submission. "
                        "Request changes so the author can resubmit through the gate."
                    )
                path = cfg.repo_path / claim["lean_file"]
                if not path.is_file() or _sha256(path) != recorded:
                    raise GateRefused(
                        f"{claim['lean_file']} has changed since the author submitted it. Nothing was recorded."
                    )
            gate = _enforce(cfg, db, lease, claim)
            if submission is not None and gate["file_sha256"] != recorded:
                raise GateRefused(f"{claim['lean_file']} has changed since the author submitted it. Nothing was recorded.")
    res = db.submit_review_verdict(
        lease_id=lease_id, verdict=verdict, findings=findings, reproduced_commands=reproduced_commands, gate=gate
    )
    return {**res, "gate": gate}
