"""High-level Strategist & Multi-Agent Research Council (broad chat + structured plan approval)."""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any

from mathdesk.config import ProjectConfig
from mathdesk.db import DeskDB, iso
from mathdesk.models import normalize_model_family
from mathdesk.vault import atomic_write, create_claim_note, sync_all_views


def _slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "subclaim"


def post_council_message(
    config: ProjectConfig,
    db: DeskDB,
    *,
    sender: str,
    content: str,
    target_models: str = "all",
    claim_id: str | None = None,
) -> dict[str, Any]:
    """Post a high-level message to the multi-agent Research Council thread."""
    if not content.strip():
        raise ValueError("Council message content cannot be empty.")
    fam = "human" if sender.strip().lower() in ("human", "user", "george") else normalize_model_family(sender)
    now = iso()
    with db.transaction() as conn:
        cur = conn.execute(
            """
            INSERT INTO council_messages (sender, model_family, target_models, claim_id, content, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (sender, fam, target_models, claim_id, content.strip(), now),
        )
        msg = dict(conn.execute("SELECT * FROM council_messages WHERE id = ?", (cur.lastrowid,)).fetchone())
    render_council_note(config, db)
    _maybe_queue_organic_synthesis(config, db, latest_content=content)
    return msg


PIVOT_KEYWORDS = ("pivot", "breakthrough", "counterexample", "constraint", "refuted", "obstruction")


def _maybe_queue_organic_synthesis(
    config: ProjectConfig, db: DeskDB, *, latest_content: str
) -> dict[str, Any] | None:
    """Organically queue a Strategist synthesis task when Council discussion outpaces formal proposals."""
    proposals = list_strategy_proposals(db)
    last_prop_ts = proposals[0]["created_at"] if proposals else ""
    msgs = list_council_messages(db, limit=200)
    msgs_since = [m for m in msgs if not last_prop_ts or m["created_at"] > last_prop_ts]

    has_pivot_signal = any(k in latest_content.lower() for k in PIVOT_KEYWORDS)
    should_trigger = len(msgs_since) >= 4 or (has_pivot_signal and len(msgs_since) >= 2)
    if not should_trigger:
        return None

    # Avoid duplicate queued synthesis tasks
    active_tasks = [t for t in db.list_tasks() if t["status"] in ("open", "leased")]
    if any("Synthesize Council" in t["title"] for t in active_tasks):
        return None

    task = db.create_task(
        role="strategist",
        title=f"Synthesize Council ({len(msgs_since)} updates since last proposal) into formal Strategy Proposal",
        description=(
            "Council discussion has progressed beyond the last formal Strategy Proposal. "
            "Read `mathdesk council read`, distill the latest findings/pivots, and submit an updated "
            "structured plan via `mathdesk council propose`. Another agent or the human then approves it."
        ),
        priority=92,
    )
    sync_all_views(config, db)
    return task


def list_council_messages(db: DeskDB, limit: int = 50) -> list[dict[str, Any]]:
    """The newest messages, oldest first."""
    conn = db._connect()
    try:
        rows = conn.execute(
            "SELECT * FROM (SELECT * FROM council_messages ORDER BY id DESC LIMIT ?) ORDER BY id", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def create_strategy_proposal(
    config: ProjectConfig,
    db: DeskDB,
    *,
    proposer_model: str,
    proposer_session: str = "",
    title: str,
    rationale: str,
    focus_claim_id: str | None = None,
    proposed_claims: list[dict[str, Any]] | None = None,
    proposed_tasks: list[dict[str, Any]] | None = None,
    max_open_children: int = 3,
    auto_queue_red_team: bool = True,
    auto_approve: bool = False,
) -> dict[str, Any]:
    """Record a high-level Strategist proposal enforcing WIP cap and auto-queuing cross-model Red-Team critique."""
    proposed_claims = proposed_claims or []
    focus_exists = bool(focus_claim_id) and db.get_claim(focus_claim_id) is not None
    if focus_claim_id and not focus_exists and focus_claim_id not in {c.get("id") for c in proposed_claims}:
        raise ValueError(
            f"Unknown focus claim: {focus_claim_id}. Create it with `mathdesk claim add` "
            "or include it in the proposed claims."
        )
    # Enforce WIP / Branching Cap so no Strategist can explode the DAG into unbounded tangents
    if focus_claim_id and proposed_claims:
        existing_open_kids = [
            c
            for c in db.list_claims()
            if c["status"] in ("open", "exploratory", "in_progress")
            and any(focus_claim_id in d for d in c["depends_on"])
        ]
        if len(existing_open_kids) + len(proposed_claims) > max_open_children:
            raise ValueError(
                f"WIP cap exceeded on {focus_claim_id}: {len(existing_open_kids)} open sub-claims + "
                f"{len(proposed_claims)} proposed > max_open_children={max_open_children}. "
                "Close or prune an existing tangent first."
            )

    pid = f"SP-{uuid.uuid4().hex[:8]}"
    fam = normalize_model_family(proposer_model)
    now = iso()
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO strategy_proposals (
                id, proposer_model, proposer_family, focus_claim_id, title, rationale,
                proposed_claims_json, proposed_tasks_json, status, created_at, proposer_session
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'proposed', ?, ?)
            """,
            (
                pid,
                proposer_model,
                fam,
                focus_claim_id,
                title,
                rationale,
                json.dumps(proposed_claims),
                json.dumps(proposed_tasks or []),
                now,
                proposer_session.strip(),
            ),
        )
        row = conn.execute("SELECT * FROM strategy_proposals WHERE id = ?", (pid,)).fetchone()

    if auto_queue_red_team:
        # A focus claim that is itself proposed does not exist until someone approves.
        queue_red_team_critic(
            config,
            db,
            pid,
            proposer_family=fam,
            focus_claim_id=focus_claim_id if focus_exists else None,
            title=title,
        )
    prop = _decode_proposal(row)
    if auto_approve and proposer_session.strip():
        try:
            approval = approve_strategy_proposal(config, db, pid, session_id=proposer_session.strip())
            prop["status"] = "approved"
            prop["approved_by"] = approval.get("approved_by", "")
            prop["auto_approved"] = True
            prop["spawned_claims"] = approval.get("spawned_claims", [])
            prop["spawned_tasks"] = approval.get("spawned_tasks", [])
            return prop
        except PermissionError:
            # Unregistered session: keep proposal saved in 'proposed' state for later approval.
            pass
    render_council_note(config, db)
    return prop


def queue_red_team_critic(
    config: ProjectConfig,
    db: DeskDB,
    proposal_id: str,
    *,
    proposer_family: str = "",
    focus_claim_id: str | None = None,
    title: str = "",
) -> dict[str, Any]:
    """Queue a cross-model Red-Team Strategist critique (excludes proposer_family to prevent groupthink)."""
    exclude = [proposer_family] if proposer_family and proposer_family != "human" else []
    desc = (
        f"Red-Team Critique for proposal {proposal_id} ({title}):\n"
        "1. If every proposed sub-claim succeeds, does it actually close the root conjecture?\n"
        "2. Is this a weak side-case or tangent?\n"
        "3. What is the shortest path back to the main goal (prune, pivot to counterexample, or refine)?\n"
        f"If the plan holds up, approve it: `mathdesk council approve {proposal_id} --session <your session>`. "
        "If not, post what is wrong to the council."
    )
    task = db.create_task(
        role="strategist",
        title=f"Red-Team Critique of {proposal_id} (exclude {proposer_family or 'none'})",
        claim_id=focus_claim_id,
        description=desc,
        priority=94,
        exclude_models=exclude,
    )
    sync_all_views(config, db)
    return task


def reject_strategy_proposal(
    config: ProjectConfig, db: DeskDB, proposal_id: str, reason: str = "Rejected as tangent / meandering"
) -> dict[str, Any]:
    """Human rejection of a Strategy Proposal — feeds negative signal into the UCB1 Strategist router."""
    with db.transaction() as conn:
        row = conn.execute("SELECT * FROM strategy_proposals WHERE id = ?", (proposal_id,)).fetchone()
        if not row:
            raise KeyError(f"Unknown strategy proposal: {proposal_id}")
        conn.execute("UPDATE strategy_proposals SET status = 'rejected' WHERE id = ?", (proposal_id,))
        updated = _decode_proposal(
            conn.execute("SELECT * FROM strategy_proposals WHERE id = ?", (proposal_id,)).fetchone()
        )
    post_council_message(
        config,
        db,
        sender="human",
        target_models="all",
        claim_id=updated.get("focus_claim_id"),
        content=f"Rejected proposal `{proposal_id}` ({updated['title']}): {reason}",
    )
    render_council_note(config, db)
    return updated


def list_strategy_proposals(db: DeskDB) -> list[dict[str, Any]]:
    conn = db._connect()
    try:
        rows = conn.execute(
            "SELECT * FROM strategy_proposals ORDER BY created_at DESC"
        ).fetchall()
        return [_decode_proposal(r) for r in rows]
    finally:
        conn.close()


def _decode_proposal(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["proposed_claims"] = json.loads(d.pop("proposed_claims_json"))
    d["proposed_tasks"] = json.loads(d.pop("proposed_tasks_json"))
    return d


def approve_strategy_proposal(
    config: ProjectConfig, db: DeskDB, proposal_id: str, *, session_id: str | None = None
) -> dict[str, Any]:
    """Create the proposed claims and queue the tasks.

    `session_id` is the approving agent, and None means the human. An agent must be registered, and cannot approve
    a proposal that was rejected.
    """
    approver = "human"
    with db.transaction() as conn:
        if session_id is not None:
            agent = conn.execute(
                "SELECT model_id FROM agent_sessions WHERE session_id = ?", (session_id.strip(),)
            ).fetchone()
            if not agent:
                raise PermissionError(f"Unknown agent session '{session_id}'. Run `mathdesk register` first.")
            approver = f"{agent['model_id']} ({session_id.strip()})"
        row = conn.execute("SELECT * FROM strategy_proposals WHERE id = ?", (proposal_id,)).fetchone()
        if not row:
            raise KeyError(f"Unknown strategy proposal: {proposal_id}")
        prop = _decode_proposal(row)
        if prop["status"] == "approved":
            return {"proposal": prop, "spawned_claims": [], "spawned_tasks": []}
        if session_id is not None:
            if prop["status"] == "rejected":
                raise PermissionError(f"{proposal_id} was rejected. Only the human can approve it now.")
        conn.execute(
            "UPDATE strategy_proposals SET status = 'approved', approved_by = ?, approved_at = ? WHERE id = ?",
            (approver, iso(), proposal_id),
        )

    spawned_claims: list[str] = []
    for c in prop["proposed_claims"]:
        cid = c["id"]
        if db.get_claim(cid) is None:
            create_claim_note(
                config,
                db,
                claim_id=cid,
                slug=_slugify(c.get("title", cid)),
                title=c["title"],
                statement=c.get("statement", "Sub-claim spawned from approved Strategy Proposal."),
                lean_file=c.get("lean_file", config.lean_files[0] if config.lean_files else ""),
                lean_decls=c.get("lean_decls", []),
                depends_on=c.get("depends_on", []),
                track=c.get("track", "Main"),
                polarity=c.get("polarity", "proves"),
            )
            spawned_claims.append(cid)

    spawned_tasks: list[str] = []
    for t in prop["proposed_tasks"]:
        created = db.create_task(
            role=t.get("role", "explorer"),
            title=t["title"],
            claim_id=t.get("claim_id") or prop["focus_claim_id"],
            priority=int(t.get("priority", 80)),
            allowed_paths=t.get("allowed_paths", []),
        )
        spawned_tasks.append(created["id"])

    sync_all_views(config, db)
    render_council_note(config, db)
    return {
        "proposal_id": proposal_id,
        "status": "approved",
        "approved_by": approver,
        "spawned_claims": spawned_claims,
        "spawned_tasks": spawned_tasks,
    }


def render_council_note(config: ProjectConfig, db: DeskDB) -> Path:
    """Atomically render `_Council.md` in Obsidian with the multi-agent thread and Strategy Proposals."""
    path = config.vault_path / "_Council.md"
    msgs = list_council_messages(db, limit=100)
    props = list_strategy_proposals(db)

    msg_md = "\n\n".join(
        f"### `{m['sender']}` → `@{m['target_models']}` · `{m['created_at'][:19]}Z`\n{m['content']}"
        for m in msgs
    ) or "_No council messages yet._"

    prop_md = "\n\n".join(
        f"### `{p['id']}` · **{p['title']}** (`{p['status']}`)\n"
        f"- **Proposer:** `{p['proposer_model']}` · **Focus:** `{p['focus_claim_id'] or 'programme'}`\n"
        + (f"- **Approved by:** `{p['approved_by']}`\n" if p["approved_by"] else "")
        + f"- **Rationale:** {p['rationale']}\n"
        f"- **Proposed sub-claims:** {', '.join(c['id'] for c in p['proposed_claims']) or 'none'}\n"
        f"- **Proposed tasks:** {len(p['proposed_tasks'])}\n"
        for p in props
    ) or "_No strategy proposals yet._"

    content = f"""---
type: research-council
generated_by: mathdesk
---
# {config.project_name} · High-Level Research Council

[[_Problem]] · [[_Dashboard]] · [[_Failures]] · [[_Evals]]

## Strategy Proposals

{prop_md}

## Cross-Model Council Thread

{msg_md}
"""
    atomic_write(path, content)
    return path
