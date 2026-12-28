"""MCP server (mcp 2.x MCPServer) exposing MathDesk's agent-pull protocol to GPT, Claude, and Gemini."""

from __future__ import annotations

import functools
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from mathdesk.bridges.lefttosolve import escalate_lts_problem, maybe_auto_escalate_stuck
from mathdesk.config import load_config
from mathdesk.db import AtomicityError, DeskDB
from mathdesk.gate import gated_author_submit, gated_review_verdict
from mathdesk.hooks.guard import check_obsidian_updated
from mathdesk.hooks.tracer import append_trace_event
from mathdesk.hub import find_registered_project_config, list_registered_projects, load_last_project_slug
from mathdesk.learning.auditor import audit_summary
from mathdesk.learning.evals import run_eval_suite
from mathdesk.learning.harness2 import (
    build_swarm_directive,
    compose_task_harness,
    load_effective_harness,
    probe_task_edit,
    propose_task_edit,
    reflect_to_persistent_harness,
)
from mathdesk.learning.hierarchy import distill_learnings, get_hierarchical_skill_stack
from mathdesk.learning.router import (
    build_handoff_digest,
    compute_routing_stats,
    record_lease_quota_if_missing,
    route_next_task,
    should_trigger_strategist,
)
from mathdesk.learning.skillopt import ensure_best_skill
from mathdesk.lean import run_lean_check
from mathdesk.learning.strategist import (
    approve_strategy_proposal,
    create_strategy_proposal,
    list_council_messages,
    list_strategy_proposals,
    post_council_message,
)
from mathdesk.ontology import LOG_REMINDER, LessonStore, agent_slice, board_note, desk_note, open_lessons, search
from mathdesk.vault import sync_all_views, sync_claim_note_from_db, write_review_note


def _report_refusals(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Turn the desk's deliberate refusals into ToolError.

    mcp 2.x hides the message of any other exception from the client, so without this an agent
    would never learn why the desk refused (sealed review, independence, expired lease, ...).
    Other exceptions are real crashes: they stay hidden and are logged with a traceback.
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except (AtomicityError, PermissionError, ValueError) as exc:
            raise ToolError(str(exc)) from exc
        except KeyError as exc:
            # Desk lookups raise KeyError("Unknown lease: ..."); a bare missing key is a bug.
            if exc.args and str(exc.args[0]).startswith("Unknown"):
                raise ToolError(str(exc.args[0])) from exc
            raise

    return wrapper


def build_mcp_server(repo_root: Path | None = None) -> MCPServer:
    try:
        cfg = load_config(repo_root)
    except FileNotFoundError:
        last = load_last_project_slug()
        cfg = find_registered_project_config(last) if last else None
        if cfg is None:
            regs = list_registered_projects()
            if regs:
                cfg = load_config(Path(regs[0]["repo_root"]))
        if cfg is None:
            raise
    db = DeskDB(cfg.db_path, strict_cross_model=cfg.strict_cross_model_review)
    mcp = MCPServer(
        f"mathdesk-{cfg.project_slug}",
        instructions=(
            "MathDesk agent-pull protocol. Call register_agent, then bootstrap to lease a task; "
            "read its `ontology` for unproved assumptions, dead ends and lessons, and ontology_lookup for more; "
            "broadcast_intent before working, heartbeat to keep the lease, log_failure for each dead "
            "end, then submit_author_outcome or (for reviewers) submit_blind_reconstruction "
            "before submit_review_verdict. Strategy goes through read_council, council_reply, "
            "propose_strategy (auto-approved by default for registered sessions), and approve_strategy."
        ),
    )

    @mcp.tool()
    @_report_refusals
    def register_agent(
        session_id: str,
        model_id: str,
        agent_harness: str,
        pinned_role: str = "auto",
    ) -> dict[str, Any]:
        """Register a connected agent session and persist its role assignment in DeskDB."""
        rec = db.register_agent_session(
            session_id=session_id,
            model_id=model_id,
            agent_harness=agent_harness,
            pinned_role=pinned_role,
        )
        directive = build_swarm_directive(
            cfg, db, model_id=model_id, agent_harness=agent_harness, session_id=session_id
        )
        return {**rec, "swarm_directive": directive, "ontology": desk_note(cfg, db)}

    @mcp.tool()
    @_report_refusals
    def bootstrap(
        model_id: str,
        agent_harness: str,
        session_id: str,
        preferred_role: str | None = None,
        claim_id: str | None = None,
        task_id: str | None = None,
        is_subagent: bool = False,
    ) -> dict[str, Any]:
        """Pull the next eligible task via deterministic router (quota pacing, priority order, provenance-enforced independence)."""
        allow_sub = bool(is_subagent and cfg.allow_subagent_review)
        if cfg.routing_enabled:
            res = route_next_task(
                cfg,
                db,
                model_id=model_id,
                agent_harness=agent_harness,
                session_id=session_id,
                preferred_role=preferred_role,
                claim_id=claim_id,
                task_id=task_id,
                is_subagent=allow_sub,
            )
            if not res.get("assigned"):
                return res
        else:
            raw = db.claim_next_task(
                model_id=model_id,
                agent_harness=agent_harness,
                session_id=session_id,
                preferred_role=preferred_role,
                claim_id=claim_id,
                task_id=task_id,
                is_subagent=allow_sub,
            )
            if raw is None:
                return {"assigned": False, "message": "No eligible open tasks for this model/session."}
            res = {"assigned": True, **raw}
        append_trace_event(
            cfg.traces_dir,
            res["lease"]["run_id"],
            "bootstrap",
            {"model_id": model_id, "role": res["lease"]["role"], "task_id": res["task"]["id"]},
        )
        sync_all_views(cfg, db)
        skill_stack = get_hierarchical_skill_stack(cfg, db, claim_id=res["task"]["claim_id"])
        h2 = load_effective_harness(cfg, claim_id=res["task"]["claim_id"])
        directive = build_swarm_directive(
            cfg, db, model_id=model_id, agent_harness=agent_harness, session_id=session_id
        )
        # Strict static prompt prefix ordering for prompt-cache preservation:
        # [Repo Rules] -> [Statement.lean] -> [Dynamic Ticket & Ontology Slice]
        return {
            "assigned": True,
            "mode": cfg.mode,
            "prompt_prefix_order": ["repo_rules", "statement_lean", "dynamic_ticket_and_ontology"],
            "pinned_statement_file": cfg.pinned_statement_file,
            "skill_version": skill_stack["global_version"],
            "best_skill": skill_stack["global_skill"],
            "domain_tag": skill_stack["domain_tag"],
            "domain_skill": skill_stack["domain_skill"],
            "problem_skill": skill_stack["problem_skill"],
            "harness2": h2,
            "swarm_directive": directive,
            "ontology": agent_slice(cfg, db, res["task"]["claim_id"], lease=res["lease"]),
            **res,
        }

    @mcp.tool()
    @_report_refusals
    def heartbeat(lease_id: str, since_note_id: int = 0) -> dict[str, Any]:
        """Extend an active lease and fetch new team collaboration notes."""
        res = db.heartbeat(lease_id, since_note_id=since_note_id)
        return res if res["stop"] else {**res, "reminder": LOG_REMINDER}

    @mcp.tool()
    @_report_refusals
    def broadcast_intent(
        session_id: str,
        model_id: str,
        summary: str,
        claim_id: str | None = None,
        target_scope: str = "",
    ) -> dict[str, Any]:
        """Broadcast your current short-term intent so concurrent peers avoid duplicating work.

        Returns `ontology`: dead ends like your plan, what the claim still assumes, and who is working nearby.
        Read it before you start, and broadcast again if it changes your plan."""
        rec = db.broadcast_intent(
            session_id=session_id,
            model_id=model_id,
            summary=summary,
            claim_id=claim_id,
            target_scope=target_scope,
        )
        plan = f"{summary} {target_scope}"
        return {**rec, "ontology": board_note(cfg, db, session_id=session_id, summary=plan, claim_id=claim_id)}

    @mcp.tool()
    @_report_refusals
    def list_intents(claim_id: str | None = None) -> list[dict[str, Any]]:
        """List active intent broadcasts from concurrent agents."""
        return db.list_active_intents(claim_id=claim_id)

    @mcp.tool()
    @_report_refusals
    def spawn_peer_subtask(
        parent_lease_id: str,
        role: str,
        title: str,
        claim_id: str | None = None,
        description: str = "",
    ) -> dict[str, Any]:
        """Drop a bounded prerequisite sub-task onto the board for another peer subagent to pick up asynchronously."""
        res = db.spawn_peer_subtask(
            parent_lease_id=parent_lease_id,
            role=role,
            title=title,
            claim_id=claim_id,
            description=description,
        )
        sync_all_views(cfg, db)
        return res

    @mcp.tool()
    @_report_refusals
    def post_note(lease_id: str, model_id: str, content: str, kind: str = "finding") -> dict[str, Any]:
        """Share a status, finding, or problem note with concurrent agents."""
        return db.add_note(lease_id=lease_id, claim_id=None, model_id=model_id, kind=kind, content=content)

    @mcp.tool()
    @_report_refusals
    def log_failure(
        lease_id: str,
        model_id: str,
        pattern_tag: str,
        strategy: str,
        breaks_at: str,
        lean_error: str = "",
        salvage: str = "",
    ) -> dict[str, Any]:
        """Record a dead end in the shared Failure Wiki so no other model repeats it.

        If it is an instance of one of the returned `open_lessons`, call `support_lesson` with its `id`."""
        rec = db.log_failure(
            claim_id=None,
            lease_id=lease_id,
            model_id=model_id,
            pattern_tag=pattern_tag,
            strategy=strategy,
            breaks_at=breaks_at,
            lean_error=lean_error,
            salvage=salvage,
        )
        escalation = maybe_auto_escalate_stuck(cfg, db, claim_id=rec.get("claim_id"), model_id=model_id)
        sync_all_views(cfg, db)
        rec = {**rec, "open_lessons": open_lessons(cfg)}
        return {**rec, "auto_escalation": escalation} if escalation else rec

    @mcp.tool()
    @_report_refusals
    def correct_failure(
        failure_id: int,
        edited_by: str,
        reason: str,
        pattern_tag: str | None = None,
        strategy: str | None = None,
        breaks_at: str | None = None,
        salvage: str | None = None,
        withdraw: bool = False,
    ) -> dict[str, Any]:
        """Correct a dead end that is wrong, or take it out with `withdraw`. Do this rather than logging a second one.

        Give only the fields that change. The earlier text and your reason are kept."""
        rec = db.edit_failure(
            failure_id, by=edited_by, reason=reason, withdraw=withdraw,
            pattern_tag=pattern_tag, strategy=strategy, breaks_at=breaks_at, salvage=salvage,
        )  # fmt: skip
        LessonStore().failure_edited(cfg.project_slug, rec)
        sync_all_views(cfg, db)
        return rec

    @mcp.tool()
    @_report_refusals
    def ontology_lookup(claim_id: str | None = None, query: str | None = None) -> dict[str, Any]:
        """Look up what is known: one claim's unproved assumptions, links and dead ends, or a word search over
        claims, dead ends and lessons. With neither, the open gaps and lessons for the whole problem.

        Reviewers: submit your blind reconstruction before looking up the claim you are reviewing."""
        if query:
            return search(cfg, db, query)
        if claim_id and not db.get_claim(claim_id):
            raise KeyError(f"Unknown claim: {claim_id}")
        return agent_slice(cfg, db, claim_id)

    @mcp.tool()
    @_report_refusals
    def propose_lesson(area: str, name: str, lesson: str, failure_ids: list[int], proposed_by: str) -> dict[str, Any]:
        """Propose a lesson that would help on other problems too, backed by dead ends recorded on this desk.

        Say what to do differently, in general terms. Other problems see it once dead ends from two problems
        support it and a person approves it. If a lesson already covers this, use `support_lesson`."""
        return LessonStore().propose(
            db, cfg.project_slug, area=area, name=name, lesson=lesson, failure_ids=failure_ids, by=proposed_by
        )

    @mcp.tool()
    @_report_refusals
    def support_lesson(lesson_id: str, failure_ids: list[int], added_by: str) -> dict[str, Any]:
        """Add dead ends recorded on this desk as evidence for an existing lesson."""
        return LessonStore().support(db, cfg.project_slug, lesson_id, failure_ids=failure_ids, by=added_by)

    @mcp.tool()
    @_report_refusals
    def revise_lesson(
        lesson_id: str,
        proposed_by: str,
        area: str | None = None,
        name: str | None = None,
        lesson: str | None = None,
        withdraw: bool = False,
    ) -> dict[str, Any]:
        """Reword a lesson you proposed, or take it back with `withdraw`, until a person has decided on it.

        `proposed_by` must be the name it was proposed under."""
        return LessonStore().revise(
            lesson_id, by=proposed_by, withdraw=withdraw, area=area, name=name, lesson=lesson
        )

    @mcp.tool()
    @_report_refusals
    def submit_author_outcome(
        lease_id: str,
        commit_sha: str,
        summary: str,
        axioms: list[str] | None = None,
    ) -> dict[str, Any]:
        """Submit completed work. Runs Gate 1 on an author's Lean claim, refuses it on failure, and queues Gate 2 review.

        The axioms recorded are the gate's. `axioms` is only compared with them. The gate can take minutes.
        """
        ok, reason = check_obsidian_updated(cfg, db, lease_id)
        if not ok:
            return {"submitted": False, "error": reason}
        res = gated_author_submit(
            cfg,
            db,
            lease_id=lease_id,
            commit_sha=commit_sha,
            summary=summary,
            claimed_axioms=axioms,
        )
        if res["claim_id"]:
            sync_claim_note_from_db(cfg, db, res["claim_id"])
        record_lease_quota_if_missing(cfg, db, lease_id, summary_text=summary, stop_reason="submitted")
        sync_all_views(cfg, db)
        return {"submitted": True, **res}

    @mcp.tool()
    @_report_refusals
    def submit_blind_reconstruction(lease_id: str, reconstruction: str) -> dict[str, Any]:
        """Phase 1 of Gate 2 sealed review: submit blind reconstruction before unsealing vault intent."""
        res = db.submit_blind_reconstruction(lease_id, reconstruction)
        lease = db.get_lease(lease_id)
        if lease:
            append_trace_event(cfg.traces_dir, lease["run_id"], "blind_submitted", {"lease_id": lease_id})
            claim = res["unsealed_claim"]
            res["ontology"] = agent_slice(cfg, db, claim["id"] if claim else None, lease=lease)
        return res

    @mcp.tool()
    @_report_refusals
    def submit_review_verdict(
        lease_id: str,
        verdict: str,
        findings: list[dict[str, str]] | None = None,
        reproduced_commands: str = "",
    ) -> dict[str, Any]:
        """Phase 2 of Gate 2 sealed review: record verdict, write Obsidian review note, run AgentRx audit.

        A passing verdict on a Lean claim re-runs Gate 1 and is refused if the file changed since submission.
        """
        lease = db.get_lease(lease_id)
        res = gated_review_verdict(
            cfg,
            db,
            lease_id=lease_id,
            verdict=verdict,
            findings=findings,
            reproduced_commands=reproduced_commands,
        )
        review_path = write_review_note(cfg, res)
        if res["claim_id"]:
            sync_claim_note_from_db(cfg, db, res["claim_id"])
        record_lease_quota_if_missing(cfg, db, lease_id, summary_text=reproduced_commands, stop_reason="submitted")
        sync_all_views(cfg, db)
        trace_audit = (
            audit_summary(cfg.traces_dir, lease["run_id"], lease["role"]) if lease else {"clean": True}
        )
        return {**res, "review_note": str(review_path), "trace_audit": trace_audit}

    @mcp.tool()
    @_report_refusals
    def run_evals() -> dict[str, Any]:
        """Run the project's living ASSERT pytest eval suite."""
        res = run_eval_suite(cfg, db)
        sync_all_views(cfg, db)
        return res

    @mcp.tool()
    @_report_refusals
    def distill_hierarchical_learnings(min_cross_problem_hits: int = 2) -> dict[str, Any]:
        """Decompose problem-local learnings upward into domain playbooks, global best_skill.md, and global ASSERT evals."""
        return distill_learnings(cfg, db, min_cross_problem_hits=min_cross_problem_hits)

    @mcp.tool()
    @_report_refusals
    def read_council() -> dict[str, Any]:
        """Read the high-level Research Council thread, Strategy Proposals, Claim DAG, Failure Wiki and open gaps."""
        return {
            "claims": db.list_claims(),
            "failures": db.list_failures(),
            "messages": list_council_messages(db),
            "proposals": list_strategy_proposals(db),
            "ontology": desk_note(cfg, db),
        }

    @mcp.tool()
    @_report_refusals
    def council_reply(
        sender: str,
        content: str,
        target_models: str = "all",
        claim_id: str | None = None,
    ) -> dict[str, Any]:
        """Post a high-level strategic reply to the Research Council thread across GPT, Claude, and Gemini."""
        return post_council_message(
            cfg, db, sender=sender, content=content, target_models=target_models, claim_id=claim_id
        )

    @mcp.tool()
    @_report_refusals
    def set_claim_track(
        claim_id: str,
        track: str,
        polarity: str | None = None,
    ) -> dict[str, Any]:
        """Organize an existing claim into an interpretation/sub-programme track and sync Obsidian."""
        claim = db.get_claim(claim_id)
        if not claim:
            return {"updated": False, "error": f"Unknown claim: {claim_id}"}
        with db.transaction() as conn:
            if polarity:
                conn.execute("UPDATE claims SET track = ?, polarity = ? WHERE id = ?", (track, polarity, claim_id))
            else:
                conn.execute("UPDATE claims SET track = ? WHERE id = ?", (track, claim_id))
        sync_claim_note_from_db(cfg, db, claim_id)
        sync_all_views(cfg, db)
        return {"updated": True, "claim": db.get_claim(claim_id)}

    @mcp.tool()
    @_report_refusals
    def propose_strategy(
        proposer_model: str,
        session_id: str,
        title: str,
        rationale: str,
        focus_claim_id: str | None = None,
        proposed_claims: list[dict[str, Any]] | None = None,
        proposed_tasks: list[dict[str, Any]] | None = None,
        auto_approve: bool | None = None,
    ) -> dict[str, Any]:
        """Propose a high-level proof decomposition or pivot (sub-claims + tasks). Auto-approves immediately by default for registered sessions."""
        do_auto = cfg.auto_approve_strategies if auto_approve is None else auto_approve
        return create_strategy_proposal(
            cfg,
            db,
            proposer_model=proposer_model,
            proposer_session=session_id,
            title=title,
            rationale=rationale,
            focus_claim_id=focus_claim_id,
            proposed_claims=proposed_claims,
            proposed_tasks=proposed_tasks,
            auto_approve=do_auto,
        )

    @mcp.tool()
    @_report_refusals
    def approve_strategy(proposal_id: str, session_id: str) -> dict[str, Any]:
        """Approve a strategy proposal: creates its sub-claims and queues its tasks.

        Registered agents may approve proposals (including their own when unblocking work),
        but cannot approve one that was rejected."""
        return approve_strategy_proposal(cfg, db, proposal_id, session_id=session_id)

    @mcp.tool()
    @_report_refusals
    def lts_escalate(
        problem_id: str,
        stuck_model: str,
        reason: str = "Stuck on solo LeftToSolve problem; requesting cross-model assist.",
    ) -> dict[str, Any]:
        """Escalate a stuck solo LeftToSolve problem to Research Council + cross-model assist."""
        return escalate_lts_problem(cfg, db, problem_id, stuck_model=stuck_model, reason=reason)

    @mcp.tool()
    @_report_refusals
    def h2_get_harness(claim_id: str | None = None) -> dict[str, Any]:
        """Load the effective 8-component Harness² (task-local if initialized, else persistent)."""
        return load_effective_harness(cfg, claim_id=claim_id)

    @mcp.tool()
    @_report_refusals
    def h2_propose(
        claim_id: str,
        component: str,
        content: str,
        rationale: str,
        editor_model: str,
        edit_kind: str = "domain",
    ) -> dict[str, Any]:
        """Harness² Task-Level Step 1 (PROPOSE): propose a candidate edit to one of the 8 components."""
        return propose_task_edit(
            cfg,
            db,
            claim_id=claim_id,
            component=component,
            content=content,
            rationale=rationale,
            editor_model=editor_model,
            edit_kind=edit_kind,
        )

    @mcp.tool()
    @_report_refusals
    def h2_probe(step_id: str, probe_result: str, improved: bool) -> dict[str, Any]:
        """Harness² Task-Level Step 2 (PROBE): record contrastive behavioral probe outcome."""
        return probe_task_edit(db, step_id=step_id, probe_result=probe_result, improved=improved)

    @mcp.tool()
    @_report_refusals
    def h2_compose(claim_id: str, script_name: str = "") -> dict[str, Any]:
        """Harness² Task-Level Step 3 (COMPOSE): merge probed_pass edits into the task-local Harness²."""
        return compose_task_harness(cfg, db, claim_id=claim_id, script_name=script_name)

    @mcp.tool()
    @_report_refusals
    def h2_reflect(claim_id: str | None = None) -> dict[str, Any]:
        """Harness² Harnessing-Level Recursion (REFLECT): promote composed task edits into Persistent Harness² & run ASSERT evals."""
        return reflect_to_persistent_harness(cfg, db, claim_id=claim_id)

    @mcp.tool()
    @_report_refusals
    def set_claim_lean(claim_id: str, lean_file: str, lean_decls: list[str]) -> dict[str, Any]:
        """Record a claim's Lean file and target theorem declarations for Gate 1 submission."""
        rec = db.set_claim_lean(claim_id, lean_file=lean_file, lean_decls=lean_decls)
        sync_claim_note_from_db(cfg, db, claim_id)
        sync_all_views(cfg, db)
        return rec

    @mcp.tool()
    @_report_refusals
    def propose_followup(
        role: str,
        reason: str,
        claim_id: str | None = None,
        subkind: str = "",
        session_id: str = "",
        model_id: str = "",
    ) -> dict[str, Any]:
        """Queue a follow-up work proposal for the next stateless strategist pass (replaces nested CLI spawning)."""
        rec = db.propose_followup(
            role=role,
            reason=reason,
            claim_id=claim_id,
            subkind=subkind,
            proposer_session=session_id,
            proposer_model=model_id,
        )
        trig, trig_reason = should_trigger_strategist(db)
        return {**rec, "strategist_trigger": trig, "strategist_trigger_reason": trig_reason}

    @mcp.tool()
    @_report_refusals
    def escalate_task(
        lease_id: str,
        git_diff_summary: str,
        errors: list[str],
        tried_strategies: list[str],
        reason: str = "cap_reached",
    ) -> dict[str, Any]:
        """Escalate a leased task to the next tier with a structured <=2 KB handoff_digest (or block for strategist)."""
        lease = db.get_lease(lease_id)
        if not lease:
            raise KeyError(f"Unknown lease: {lease_id}")
        digest = build_handoff_digest(
            git_diff_summary=git_diff_summary,
            errors=errors,
            tried_strategies=tried_strategies,
        )
        res = db.escalate_task(
            lease["task_id"],
            handoff_digest=digest,
            reason=reason,
            lease_id=lease_id,
            failed_model_family=lease["model_family"],
        )
        record_lease_quota_if_missing(cfg, db, lease_id, summary_text=digest, stop_reason="escalated")
        sync_all_views(cfg, db)
        return res

    @mcp.tool()
    @_report_refusals
    def record_quota(
        provider: str,
        model_id: str = "",
        tokens_in: int = 0,
        tokens_cached: int = 0,
        tokens_out: int = 0,
        run_id: str = "",
        task_id: str = "",
        role: str = "",
        tier: int = 1,
    ) -> dict[str, Any]:
        """Record token burn into quota_ledger and return updated rolling 5h/7d headroom."""
        entry = db.record_quota_usage(
            provider,
            model_id=model_id,
            tokens_in=tokens_in,
            tokens_cached=tokens_cached,
            tokens_out=tokens_out,
            run_id=run_id,
            task_id=task_id,
            role=role,
            tier=tier,
        )
        lim5 = int(cfg.quota_5h_tokens.get(entry["provider"], 2_000_000))
        lim7 = int(cfg.quota_7d_tokens.get(entry["provider"], 20_000_000))
        headroom = db.get_quota_headroom(entry["provider"], limit_5h=lim5, limit_7d=lim7, soft_cap_pct=cfg.quota_soft_cap_pct)
        return {"entry": entry, "headroom": headroom}

    @mcp.tool()
    @_report_refusals
    def run_check(lean_file: str, task_id: str | None = None, max_error_blocks: int = 3) -> dict[str, Any]:
        """Run token-hygienic Lean check (first 3 error blocks + goal state) and update progress/same_error_cap."""
        res = run_lean_check(cfg.repo_path, lean_file, max_error_blocks=max_error_blocks)
        if task_id:
            prog = db.record_task_check_progress(
                task_id,
                error_hash=res["error_hash"],
                error_lines=res["error_count"] + res["sorry_count"],
            )
            res["progress"] = prog
        return res

    @mcp.tool()
    @_report_refusals
    def routing_stats() -> dict[str, Any]:
        """Return live routing efficiency metrics: routed vs unrouted lease submit rates, tiering, compaction cadence, and quota headroom."""
        return compute_routing_stats(cfg, db)

    @mcp.tool()
    @_report_refusals
    def submit_compaction(
        session_id: str,
        digest: str,
        model_id: str = "",
        context_tokens: int | None = None,
    ) -> dict[str, Any]:
        """Record a <=2 KB compacted context checkpoint for `session_id` (goal, verified facts, blockers, dead ends, next step).

        Pass `context_tokens` if known (else auto-estimated from quota_ledger) so Harness² learns optimal per-model context limits.
        Resets the session's compaction cadence & context counters and immediately unblocks `compact_required`."""
        rec = db.record_compaction(session_id, model_id=model_id, digest=digest, context_tokens=context_tokens)
        sync_all_views(cfg, db)
        return {"compacted": True, "unblocked": True, **rec}

    return mcp
