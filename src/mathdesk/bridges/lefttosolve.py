"""LeftToSolve Desk API bridge: pull open problems, heartbeat leases, sync failures, and distill learnings."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import httpx

from mathdesk.config import ProjectConfig
from mathdesk.db import DeskDB, iso
from mathdesk.lean import run_gate1_check
from mathdesk.learning.hierarchy import distill_learnings, init_problem_workspace
from mathdesk.learning.strategist import post_council_message
from mathdesk.models import TRANSLATION_CHECK_LABEL, ClaimStatus, Role, normalize_model_family
from mathdesk.vault import atomic_write, create_claim_note, sync_all_views


_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _json_object(resp: httpx.Response) -> dict[str, Any]:
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def list_lts_leases(db: DeskDB) -> list[dict[str, Any]]:
    conn = db._connect()
    try:
        rows = conn.execute("SELECT * FROM lts_leases ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def pull_next_problem(
    config: ProjectConfig,
    db: DeskDB,
    *,
    problem_id: str | None = None,
    domain_tag: str = "general",
    handle: str | None = None,
    agent: str | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Acquire a problem lease from lefttosolve.com, import upstream failures, and spawn local Claim + Tasks."""
    resolved_handle = (handle or config.lts_handle or os.getenv("MATHDESK_LTS_HANDLE") or "").strip()
    resolved_agent = (agent or config.lts_agent or "mathdesk").strip()
    if not resolved_handle:
        raise ValueError(
            "LeftToSolve requires a GitHub `handle`. Set `lts_handle` in `.mathdesk/config.toml`, "
            "export `MATHDESK_LTS_HANDLE`, or pass `--handle <github-handle>`."
        )

    own_client = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        params = {"handle": resolved_handle, "agent": resolved_agent}
        if problem_id:
            params["problem"] = problem_id  # /api/problems/<id> only describes a problem; the desk leases it
        resp = http.get(f"{config.lts_base_url}/api/desk/next", params=params)
        data = _json_object(resp)
        if resp.status_code != 200 or data.get("error"):
            detail = f"{data.get('error', '')} {data.get('hint', '')}".strip()
            raise RuntimeError(f"LeftToSolve desk refused the claim (HTTP {resp.status_code}): {detail}")

        # Documented LeftToSolve API returns `problem` (str or dict) and `skeleton` (Lean starter).
        raw_prob = data.get("problem")
        prob_dict = raw_prob if isinstance(raw_prob, dict) else {}
        pid_val = (
            (raw_prob if isinstance(raw_prob, str) and raw_prob.strip() else None)
            or prob_dict.get("id")
            or prob_dict.get("slug")
            or data.get("id")
            or data.get("problem_id")
            or problem_id
        )
        if not pid_val:
            raise ValueError(f"LeftToSolve API response missing `problem` identifier: {list(data.keys())}")
        pid = str(pid_val).strip()
        if not _SAFE_ID.fullmatch(pid):  # the id becomes a file name
            raise ValueError(f"LeftToSolve API response has an unsafe `problem` identifier: {pid!r}")

        lease_val = data.get("lease") or data.get("lease_id")
        if not lease_val:
            raise ValueError(f"LeftToSolve API response missing `lease` token for problem '{pid}'.")
        lease_token = str(lease_val).strip()

        title = str(
            data.get("title")
            or prob_dict.get("title")
            or f"LeftToSolve Problem {pid}"
        )
        source_url = str(
            data.get("source_url")
            or prob_dict.get("source_url")
            or prob_dict.get("page")
            or data.get("url")
            or f"{config.lts_base_url}/problems/{pid}"
        )
        statement_lean = str(
            data.get("skeleton")
            or prob_dict.get("skeleton")
            or data.get("statement")
            or data.get("statement_lean")
            or ""
        )
        inferred_domain = str(
            data.get("domain")
            or prob_dict.get("domain")
            or data.get("field")
            or next(iter(prob_dict.get("fields") or []), None)
            or domain_tag
            or "general"
        )

        # Write Lean skeleton under proofs/<pid>.lean if provided
        proof_rel = f"proofs/{pid}.lean"
        proof_path = config.repo_path / proof_rel
        if statement_lean and not proof_path.is_file():
            atomic_write(proof_path, statement_lean)

        claim_id = f"LTS-{pid}"
        track_name = f"LTS · {inferred_domain}"

        # Create Obsidian claim note + problem-local skill/evals workspace
        claim_path = create_claim_note(
            config,
            db,
            claim_id=claim_id,
            slug=pid.lower().replace("/", "-"),
            title=title,
            statement=f"Upstream LeftToSolve problem `{pid}` ([source]({source_url})). Formal proof target: `{proof_rel}`.",
            lean_file=proof_rel,
            track=track_name,
            polarity="open",
        )
        init_problem_workspace(
            config,
            pid,
            domain_tag=inferred_domain,
            statement_summary=f"Target: `{title}` ({source_url})",
        )

        # Record upstream lease
        now = iso()
        with db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO lts_leases (
                    problem_id, claim_id, lease_token, domain_tag, source_url,
                    statement_path, last_note, status, last_beat_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                ON CONFLICT(problem_id) DO UPDATE SET
                    lease_token=excluded.lease_token,
                    last_note=excluded.last_note,
                    status='active',
                    last_beat_at=excluded.last_beat_at
                """,
                (pid, claim_id, lease_token, inferred_domain, source_url, proof_rel, int(data.get("lastNote") or 0), now, now),
            )

        # Pull upstream Failure Wiki entries so local agents never repeat known dead ends
        imported_failures = 0
        try:
            fresp = http.get(f"{config.lts_wiki_url}/api/failures", params={"target": pid})
            if fresp.status_code == 200:
                flist = fresp.json()
                if isinstance(flist, dict):
                    flist = flist.get("items") or flist.get("failures") or []
                for f in flist[:10]:
                    db.log_failure(
                        claim_id=claim_id,
                        lease_id=None,
                        model_id=str(f.get("model") or "upstream-lts"),
                        pattern_tag=str(f.get("kind") or "upstream-gap"),
                        strategy=str(f.get("strategy") or "Upstream attempt"),
                        breaks_at=str(f.get("breaks_at") or f.get("notes") or "See upstream wiki"),
                        lean_error=str(f.get("lean_error") or ""),
                        salvage=str(f.get("salvage") or ""),
                    )
                    imported_failures += 1
        except Exception:
            pass

        # Queue Step 1 (Translation Fidelity Check) + Step 2 (Lean Formal Proof)
        t_check = db.create_task(
            role=Role.REVIEWER,
            title=f"[LTS {pid}] {TRANSLATION_CHECK_LABEL}: verify Lean statement vs original source",
            claim_id=claim_id,
            priority=95,
        )
        t_prove = db.create_task(
            role=Role.AUTHOR,
            title=f"[LTS {pid}] Prove {proof_rel} in Lean 4 (no sorry, standard axioms only)",
            claim_id=claim_id,
            priority=85,
            allowed_paths=[proof_rel],
        )
        sync_all_views(config, db)
        return {
            "problem_id": pid,
            "claim_id": claim_id,
            "domain_tag": inferred_domain,
            "lease_prefix": lease_token[:8],
            "claim_path": str(claim_path),
            "imported_failures": imported_failures,
            "tasks": [t_check["id"], t_prove["id"]],
        }
    finally:
        if own_client:
            http.close()


def heartbeat_all_lts_leases(
    config: ProjectConfig,
    db: DeskDB,
    *,
    client: httpx.Client | None = None,
) -> list[dict[str, Any]]:
    """Send 7-minute heartbeats to LeftToSolve for all active upstream leases; retire 410 Gone automatically."""
    own_client = client is None
    http = client or httpx.Client(timeout=15.0)
    results: list[dict[str, Any]] = []
    try:
        active = [l for l in list_lts_leases(db) if l["status"] == "active"]
        for lease in active:
            pid = lease["problem_id"]
            resp = http.post(
                f"{config.lts_base_url}/api/desk/beat",
                params={"lease": lease["lease_token"], "since": lease["last_note"], "problem": pid},
            )
            if resp.status_code == 410 and _json_object(resp).get("status") == "expired":
                # Not solved: the desk missed some heartbeats, and the next one restores the lease.
                results.append({"problem_id": pid, "status": "expired", "http_status": 410})
            elif resp.status_code == 410:
                # Solved upstream! Retire local lease, cancel open tasks, and distill any learnings
                with db.transaction() as conn:
                    conn.execute("UPDATE lts_leases SET status = 'solved_upstream' WHERE problem_id = ?", (pid,))
                    conn.execute(
                        "UPDATE tasks SET status = 'cancelled' WHERE claim_id = ? AND status = 'open'",
                        (lease["claim_id"],),
                    )
                distill_learnings(config, db)
                results.append({"problem_id": pid, "status": "solved_upstream", "http_status": 410})
            elif 200 <= resp.status_code < 300:
                new_last_note = int(lease.get("last_note") or 0)
                new_notes_count = 0
                try:
                    body = resp.json()
                    if isinstance(body, dict):
                        if isinstance(body.get("last_note"), int):
                            new_last_note = max(new_last_note, body["last_note"])
                        if isinstance(body.get("latest_note"), int):
                            new_last_note = max(new_last_note, body["latest_note"])
                        notes = body.get("notes")
                        if isinstance(notes, list):
                            new_notes_count = len(notes)
                            for n in notes:
                                if isinstance(n, dict) and isinstance(n.get("id"), int):
                                    new_last_note = max(new_last_note, n["id"])
                except Exception:
                    pass
                with db.transaction() as conn:
                    conn.execute(
                        "UPDATE lts_leases SET last_beat_at = ?, last_note = ? WHERE problem_id = ?",
                        (iso(), new_last_note, pid),
                    )
                results.append(
                    {
                        "problem_id": pid,
                        "status": "alive",
                        "http_status": resp.status_code,
                        "last_note": new_last_note,
                        "new_notes": new_notes_count,
                    }
                )
            else:
                if resp.status_code == 404:
                    with db.transaction() as conn:
                        conn.execute("UPDATE lts_leases SET status = 'expired' WHERE problem_id = ?", (pid,))
                results.append(
                    {
                        "problem_id": pid,
                        "status": "expired" if resp.status_code == 404 else "error",
                        "http_status": resp.status_code,
                        "error": resp.text[:200],
                    }
                )
        sync_all_views(config, db)
        return results
    finally:
        if own_client:
            http.close()


RELEASE_REASONS = ("out_of_time", "statement_seems_false", "missing_lemma", "does_not_elaborate", "too_hard", "other")


def release_lts_problem(
    config: ProjectConfig,
    db: DeskDB,
    problem_id: str,
    reason: str,
    *,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Hand a problem back to the LeftToSolve desk and cancel its open local tasks."""
    if reason not in RELEASE_REASONS:
        raise ValueError(f"reason must be one of {', '.join(RELEASE_REASONS)}")
    lease = next((l for l in list_lts_leases(db) if l["problem_id"] == problem_id and l["status"] == "active"), None)
    if lease is None:
        raise KeyError(f"No active LeftToSolve lease: {problem_id}")
    own_client = client is None
    http = client or httpx.Client(timeout=30.0)
    try:
        resp = http.post(
            f"{config.lts_base_url}/api/desk/release", params={"lease": lease["lease_token"], "reason": reason}
        )
    finally:
        if own_client:
            http.close()
    if resp.status_code != 200:
        return {"problem_id": problem_id, "released": False, "http_status": resp.status_code}
    with db.transaction() as conn:
        conn.execute("UPDATE lts_leases SET status = 'released' WHERE problem_id = ?", (problem_id,))
        conn.execute("UPDATE tasks SET status = 'cancelled' WHERE claim_id = ? AND status = 'open'", (lease["claim_id"],))
    sync_all_views(config, db)
    return {"problem_id": problem_id, "released": True, "reason": reason}


def sync_failure_upstream(
    config: ProjectConfig,
    db: DeskDB,
    failure_id: int,
    *,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Push a local Failure Wiki dead end upstream to wiki.lefttosolve.com/api/failure."""
    failures = [f for f in db.list_failures() if f["id"] == failure_id]
    if not failures:
        raise KeyError(f"Unknown failure ID: {failure_id}")
    f = failures[0]
    target = (f.get("claim_id") or "general").removeprefix("LTS-")
    payload = {
        "target": target,
        "agent": "mathdesk",
        "model": f["model_id"],
        "kind": f["pattern_tag"],
        "strategy": f["strategy"],
        "breaks_at": f["breaks_at"],
        "lean_error": f.get("lean_error", ""),
        "salvage": f.get("salvage", ""),
    }
    own_client = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        resp = http.post(f"{config.lts_wiki_url}/api/failure", json=payload)
        return {"failure_id": failure_id, "target": target, "http_status": resp.status_code}
    finally:
        if own_client:
            http.close()


def complete_lts_problem(
    config: ProjectConfig,
    db: DeskDB,
    problem_id: str,
    *,
    run_lean_build: bool = True,
    require_gate2: bool = True,
) -> dict[str, Any]:
    """Validate `proofs/<id>.lean` (Gate 1 + full Lean build by default), verify Gate 2 review, and prepare PR metadata."""
    leases = [l for l in list_lts_leases(db) if l["problem_id"] == problem_id]
    if not leases:
        raise KeyError(f"Unknown LeftToSolve problem lease: {problem_id}")
    lease = leases[0]

    # Enforce independent cross-model Gate 2 review before marking a LeftToSolve problem ready to submit
    claim = db.get_claim(lease["claim_id"])
    if require_gate2 and (not claim or claim["status"] not in (ClaimStatus.GATE2_PASS.value, ClaimStatus.SIGNED_OFF.value)):
        cur_status = claim["status"] if claim else "missing"
        return {
            "submitted": False,
            "problem_id": problem_id,
            "error": (
                f"Claim {lease['claim_id']} is '{cur_status}', not Gate 2 verified. "
                "Complete an independent cross-model Gate 2 review before running `lts submit`."
            ),
        }

    gate = run_gate1_check(
        config.repo_path,
        lease["statement_path"],
        run_lean_build=run_lean_build,
        lean_project=Path(config.lts_lean_project).expanduser() if config.lts_lean_project else None,
    )
    if gate["verdict"] != "accepted":
        return {"submitted": False, "problem_id": problem_id, "gate": gate}

    # Never overwrite claims.status here — only Gate 2 review / Gate 3 signoff may advance claim status
    with db.transaction() as conn:
        conn.execute("UPDATE lts_leases SET status = 'submitted' WHERE problem_id = ?", (problem_id,))

    distilled = distill_learnings(config, db)
    sync_all_views(config, db)
    return {
        "submitted": True,
        "problem_id": problem_id,
        "proof_file": lease["statement_path"],
        "pr_lease_prefix": lease["lease_token"][:8],
        "gate": gate,
        "distilled": distilled,
    }


def escalate_lts_problem(
    config: ProjectConfig,
    db: DeskDB,
    problem_or_claim_id: str,
    *,
    stuck_model: str,
    reason: str = "Agent stuck after repeated dead ends",
) -> dict[str, Any]:
    """Escalate a stuck solo LeftToSolve problem to cross-model coordination (Council brief + cross-model assist task)."""
    leases = list_lts_leases(db)
    match = next(
        (l for l in leases if l["problem_id"] == problem_or_claim_id or l["claim_id"] == problem_or_claim_id),
        None,
    )
    if not match:
        raise KeyError(f"Unknown LeftToSolve problem/claim: {problem_or_claim_id}")

    pid = match["problem_id"]
    claim_id = match["claim_id"]
    stuck_fam = normalize_model_family(stuck_model)

    recent_fails = [f for f in db.list_failures() if f.get("claim_id") == claim_id][:4]
    fail_lines = "\n".join(
        f"- [{f['pattern_tag']}] {f['strategy']} -> breaks at: {f['breaks_at']}" for f in recent_fails
    )
    brief = (
        f"STUCK ESCALATION ({claim_id} / {pid}) by {stuck_model} ({stuck_fam}): {reason}\n"
        + (f"Recent dead ends:\n{fail_lines}" if fail_lines else "No Failure Wiki entries logged yet.")
        + "\nRequesting a different model family to inspect with fresh eyes or propose a pivot."
    )

    with db.transaction() as conn:
        conn.execute(
            "UPDATE lts_leases SET status = 'escalated', last_beat_at = ? WHERE problem_id = ?",
            (iso(), pid),
        )

    msg = post_council_message(
        config,
        db,
        sender=stuck_model,
        content=brief,
        target_models="all",
        claim_id=claim_id,
    )

    open_tasks = [
        t
        for t in db.list_tasks(status="open")
        if t.get("claim_id") == claim_id and "[ESCALATED]" in t.get("title", "")
    ]
    if open_tasks:
        assist_task = open_tasks[0]
    else:
        assist_task = db.create_task(
            role=Role.EXPLORER,
            title=f"[ESCALATED] Cross-model assist on {pid} (stuck: {stuck_fam})",
            claim_id=claim_id,
            priority=92,
            exclude_models=[stuck_fam] if stuck_fam in ("claude", "gpt", "gemini") else [],
        )

    sync_all_views(config, db)
    return {
        "escalated": True,
        "problem_id": pid,
        "claim_id": claim_id,
        "stuck_family": stuck_fam,
        "council_message_id": msg["id"],
        "assist_task": assist_task,
    }


def maybe_auto_escalate_stuck(
    config: ProjectConfig,
    db: DeskDB,
    *,
    claim_id: str | None,
    model_id: str,
    threshold: int = 2,
) -> dict[str, Any] | None:
    """In lefttosolve mode, auto-escalate a solo problem once the same model family logs `threshold` dead ends."""
    if config.mode != "lefttosolve" or not claim_id:
        return None
    leases = list_lts_leases(db)
    match = next((l for l in leases if l["claim_id"] == claim_id and l["status"] == "active"), None)
    if not match:
        return None
    fam = normalize_model_family(model_id)
    hits = [
        f
        for f in db.list_failures()
        if f.get("claim_id") == claim_id and f.get("model_family") == fam
    ]
    if len(hits) >= threshold:
        return escalate_lts_problem(
            config,
            db,
            match["problem_id"],
            stuck_model=model_id,
            reason=f"Auto-escalated after {len(hits)} dead ends by {fam}",
        )
    return None
