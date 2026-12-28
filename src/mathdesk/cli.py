"""MathDesk Typer CLI: init, serve, agent-pull desk, hooks, evals, and proof writing."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional

import typer
import uvicorn
from rich.console import Console
from rich.table import Table

from mathdesk.bridges.lefttosolve import (
    complete_lts_problem,
    escalate_lts_problem,
    heartbeat_all_lts_leases,
    list_lts_leases,
    maybe_auto_escalate_stuck,
    pull_next_problem,
    release_lts_problem,
    sync_failure_upstream,
)
from mathdesk.config import load_config
from mathdesk.db import AtomicityError, DeskDB, IndependenceError
from mathdesk.gate import GateRefused, gate_existing_submission, gated_author_submit, gated_review_verdict
from mathdesk.git_ops import current_branch, head_sha, staged_files
from mathdesk.hooks.guard import _is_policy_path, check_commit_atomicity, check_obsidian_updated, check_tool_use
from mathdesk.hooks.tracer import append_trace_event, resolve_hook_context
from mathdesk.init_wizard import initialize_project
from mathdesk.lean import check_environment, compute_decl_hash, run_gate1_check, run_repo_gate1
from mathdesk.learning.auditor import audit_summary
from mathdesk.learning.evals import (
    audit_harness_bloat,
    promote_candidate_eval,
    run_eval_suite,
)
from mathdesk.learning.evolve import (
    approve_harness_patch,
    list_harness_patches,
    reject_harness_patch,
    scan_and_propose_patches,
)
from mathdesk.learning.harness2 import (
    HARNESS2_COMPONENTS,
    build_swarm_directive,
    compose_task_harness,
    ensure_persistent_harness,
    get_harness2_overview,
    init_task_harness,
    load_effective_harness,
    probe_task_edit,
    promote_project_to_global_harness,
    propose_task_edit,
    reflect_to_persistent_harness,
)
from mathdesk.learning.hierarchy import (
    distill_learnings,
    get_hierarchical_skill_stack,
    list_hierarchical_summary,
)
from mathdesk.learning.skillopt import (
    ensure_best_skill,
    list_skill_versions,
    promote_skill_version,
    reflect_and_propose_from_failures,
    rollback_skill_version,
)
from mathdesk.learning.strategist import (
    approve_strategy_proposal,
    create_strategy_proposal,
    list_council_messages,
    list_strategy_proposals,
    post_council_message,
)
from mathdesk.models import ClaimStatus, Role, Verdict
from mathdesk.ontology import (
    LessonStore,
    LOG_REMINDER,
    agent_slice,
    board_note,
    build_local,
    desk_note,
    label_hypothesis,
    open_lessons,
    scan,
    search,
)
from mathdesk.vault import (
    create_claim_note,
    sync_all_views,
    sync_claim_note_from_db,
    write_review_note,
)
from mathdesk.writing.compiler import compile_proof_manuscript

app = typer.Typer(help="MathDesk — Local-first desk for AI-driven math research.")
claim_app = typer.Typer(help="Manage Obsidian-synced mathematical claims.")
task_app = typer.Typer(help="Manage Desk tasks.")
hook_app = typer.Typer(help="Deterministic Git & Agent CLI hook entrypoints.")
eval_app = typer.Typer(help="Older eval suite. The ontology replaces it.")
evolve_app = typer.Typer(help="Older harness patches. The ontology replaces them.")
skill_app = typer.Typer(help="Older best_skill.md editing. The ontology replaces it.")
council_app = typer.Typer(help="High-level Strategist & multi-agent Research Council across GPT, Claude, and Gemini.")
lts_app = typer.Typer(help="LeftToSolve Mode: pull open problems, heartbeat leases, and run hierarchical learning distillation.")
h2_app = typer.Typer(help="Older Harness² editing loop. The ontology replaces it.")
ontology_app = typer.Typer(help="What is known: this problem's claims and gaps, and lessons shared by every problem.")

app.add_typer(claim_app, name="claim")
app.add_typer(task_app, name="task")
app.add_typer(hook_app, name="hook")
app.add_typer(eval_app, name="eval")
app.add_typer(evolve_app, name="evolve")
app.add_typer(skill_app, name="skill")
app.add_typer(council_app, name="council")
app.add_typer(lts_app, name="lts")
app.add_typer(h2_app, name="h2")
app.add_typer(ontology_app, name="ontology")

# soft_wrap: piped output must not be broken into 80-column lines.
console = Console(soft_wrap=True)
err_console = Console(stderr=True, soft_wrap=True)


def _ctx(repo: Optional[Path] = None):
    cfg = load_config(repo)
    db = DeskDB(cfg.db_path, strict_cross_model=cfg.strict_cross_model_review)
    return cfg, db


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "math-project"


@app.command("init")
def cmd_init(
    project_name: Optional[str] = typer.Option(None, "--name", help="Human-readable project name."),
    vault_dir: Optional[Path] = typer.Option(None, "--vault-dir", help="Obsidian project folder path."),
    vault_name: str = typer.Option("Personal", "--vault-name", help="Obsidian vault name for obsidian:// links."),
    repo: Path = typer.Option(Path("."), "--repo", help="Target Git/Lean repository directory."),
    mode: str = typer.Option("research", "--mode", help="Workspace mode: research | lefttosolve."),
    verifier: str = typer.Option("lean4", "--verifier", help="Verifier mode: lean4 | python-only | custom."),
    port: int = typer.Option(8787, "--port", help="Local live dashboard port."),
    serve: bool = typer.Option(False, "--serve", help="Start the local live web dashboard immediately after init."),
    non_interactive: bool = typer.Option(False, "--yes", help="Skip interactive prompts."),
) -> None:
    """Initialize MathDesk inside a project repo and Obsidian project folder."""
    repo = repo.expanduser().resolve()
    if not project_name:
        default_name = repo.name
        project_name = default_name if non_interactive else typer.prompt("Project name", default=default_name)
    slug = _slugify(project_name)
    if not vault_dir:
        default_vault = Path.home() / "Vaults" / vault_name / "Engineering" / "Projects" / project_name
        vault_dir = (
            default_vault
            if non_interactive
            else Path(typer.prompt("Obsidian project folder", default=str(default_vault)))
        )

    result = initialize_project(
        project_name=project_name,
        project_slug=slug,
        repo_root=repo,
        vault_project_dir=vault_dir,
        vault_name=vault_name,
        mode=mode,
        verifier_mode=verifier,
        dashboard_port=port,
    )
    console.print(f"[green]Initialized MathDesk for '{project_name}'[/green]")
    console.print(f"  Config:   {result['config_path']}")
    console.print(f"  Obsidian: {result['vault_dir']}")
    console.print(f"  Git hooks installed:   {len(result['git_hooks'])}")
    console.print(f"  Agent hooks installed: {len(result['agent_hooks'])}")

    env_report = check_environment(repo, Path(str(result["vault_dir"])))
    table = Table(title="Environment & Lean Gate Preflight")
    table.add_column("Check")
    table.add_column("Status")
    table.add_column("Detail")
    for c in env_report["checks"]:
        table.add_row(c["name"], "[green]OK[/green]" if c["ok"] else "[yellow]MISSING[/yellow]", c["detail"])
    console.print(table)
    if verifier == "lean4" and not env_report["lean_ready"]:
        console.print("[yellow]Warning:[/yellow] Lean 4 (`lean`/`lake`) not detected. Install elan to run full Gate 1 kernel checks.")

    if serve:
        from mathdesk.web.server import create_app

        cfg = load_config(repo)
        console.print(f"[cyan]Starting live dashboard at http://127.0.0.1:{cfg.dashboard_port}[/cyan]")
        uvicorn.run(create_app(cfg), host="127.0.0.1", port=cfg.dashboard_port)


@app.command("serve")
def cmd_serve(
    repo: Optional[Path] = typer.Option(None, "--repo"),
    port: Optional[int] = typer.Option(None, "--port"),
) -> None:
    """Run the local live web dashboard (Obsidian graph, proof viewer, traces, evals, sign-off)."""
    from mathdesk.web.server import create_app

    cfg = load_config(repo)
    p = port or cfg.dashboard_port
    console.print(f"[cyan]MathDesk live dashboard: http://127.0.0.1:{p}[/cyan]")
    uvicorn.run(create_app(cfg), host="127.0.0.1", port=p)


@app.command("doctor")
def cmd_doctor(repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    """Verify Lean 4 toolchain, CI gate scripts, Obsidian vault, and hooks."""
    cfg = load_config(repo)
    report = check_environment(cfg.repo_path, cfg.vault_path)
    typer.echo(json.dumps(report, indent=2))


@app.command("verify")
def cmd_verify(repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    """Run Gate 1 machine verification (delegates to repo ci/check.py + ci/test.py when present)."""
    cfg = load_config(repo)
    res = run_repo_gate1(cfg.repo_path, cfg.lean_files, cfg.pinned_statement_file)
    typer.echo(json.dumps(res, indent=2))
    if res.get("verdict") != "accepted":
        raise typer.Exit(code=1)


@app.command("mcp")
def cmd_mcp(repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    """Start the local stdio MCP server for Claude, GPT/Codex, and Gemini."""
    from mathdesk.mcp_server import build_mcp_server

    server = build_mcp_server(repo)
    server.run()


@claim_app.command("add")
def cmd_claim_add(
    claim_id: str = typer.Argument(..., help="Short ID e.g. C01"),
    title: str = typer.Argument(..., help="Claim title"),
    lean_file: str = typer.Option("", "--lean-file"),
    decls: str = typer.Option("", "--decls", help="Comma-separated Lean declaration names."),
    depends_on: str = typer.Option("", "--depends-on", help="Comma-separated prerequisite claim IDs."),
    track: str = typer.Option("Main", "--track", help="Interpretation / sub-programme track."),
    polarity: str = typer.Option("proves", "--polarity", help="proves | refutes | open"),
    statement: str = typer.Option("State the claim here.", "--statement"),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    cfg, db = _ctx(repo)
    decl_list = [d.strip() for d in decls.split(",") if d.strip()]
    dep_list = [d.strip() for d in depends_on.split(",") if d.strip()]
    path = create_claim_note(
        cfg,
        db,
        claim_id=claim_id,
        slug=_slugify(title),
        title=title,
        statement=statement,
        lean_file=lean_file,
        lean_decls=decl_list,
        depends_on=dep_list,
        track=track,
        polarity=polarity,
    )
    sync_all_views(cfg, db)
    console.print(f"[green]Created claim {claim_id}[/green] → {path}")


@claim_app.command("list")
def cmd_claim_list(repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    _, db = _ctx(repo)
    table = Table(title="Claims")
    for col in ("ID", "Track", "Title", "Status", "Sign-Off"):
        table.add_column(col)
    for c in db.list_claims():
        table.add_row(c["id"], c.get("track", "Main"), c["title"], c["status"], "YES" if c["human_signoff"] else "no")
    console.print(table)


@claim_app.command("set-track")
def cmd_claim_set_track(
    claim_id: str = typer.Argument(...),
    track: str = typer.Option(..., "--track", help="Track / interpretation name"),
    polarity: Optional[str] = typer.Option(None, "--polarity", help="proves | refutes | open"),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Assign or reorganize a claim into a Track/Interpretation and sync Obsidian."""
    cfg, db = _ctx(repo)
    claim = db.get_claim(claim_id)
    if not claim:
        console.print(f"[red]Unknown claim:[/red] {claim_id}")
        raise typer.Exit(code=1)
    with db.transaction() as conn:
        if polarity:
            conn.execute("UPDATE claims SET track = ?, polarity = ? WHERE id = ?", (track, polarity, claim_id))
        else:
            conn.execute("UPDATE claims SET track = ? WHERE id = ?", (track, claim_id))
    sync_claim_note_from_db(cfg, db, claim_id)
    sync_all_views(cfg, db)
    console.print(f"[green]Updated {claim_id}[/green] → track='{track}'" + (f", polarity='{polarity}'" if polarity else ""))


@claim_app.command("set-lean")
def cmd_claim_set_lean(
    claim_id: str = typer.Argument(...),
    lean_file: str = typer.Argument(..., help="Lean file, relative to the repo."),
    decls: str = typer.Option("", "--decls", help="Comma-separated Lean declaration names."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Record which Lean file and declarations a claim refers to. Not allowed once the claim is reviewed."""
    cfg, db = _ctx(repo)
    claim = db.get_claim(claim_id)
    if not claim:
        err_console.print(f"[red]Unknown claim:[/red] {claim_id}")
        raise typer.Exit(code=1)
    if claim["status"] in (ClaimStatus.GATE1_PASS, ClaimStatus.GATE2_PASS, ClaimStatus.SIGNED_OFF):
        err_console.print(f"[red]Not changed:[/red] {claim_id} is already {claim['status']}.")
        raise typer.Exit(code=1)
    if not lean_file.endswith(".lean") or not (cfg.repo_path / lean_file).is_file():
        err_console.print(f"[red]Not a Lean file in the repo:[/red] {lean_file}")
        raise typer.Exit(code=1)
    decl_list = [d.strip() for d in decls.split(",") if d.strip()]
    decl_hash, _ = compute_decl_hash(cfg.repo_path / lean_file, decl_list)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE claims SET lean_file = ?, lean_decls_json = ?, decl_hash = ? WHERE id = ?",
            (lean_file, json.dumps(decl_list), decl_hash, claim_id),
        )
    sync_claim_note_from_db(cfg, db, claim_id)
    sync_all_views(cfg, db)
    console.print(f"[green]Updated {claim_id}[/green] → {lean_file}")


@claim_app.command("gate")
def cmd_claim_gate(
    claim_id: str = typer.Argument(...),
    by: str = typer.Option(..., "--by", help="Who is running this. Kept in the audit record."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Run Gate 1 on an author submission that has no gate record, at its original commit."""
    cfg, db = _ctx(repo)
    try:
        res = gate_existing_submission(cfg, db, claim_id=claim_id, by=by)
    except GateRefused as exc:
        err_console.print(f"Refused: {exc}", style="red", markup=False)
        raise typer.Exit(code=1)
    sync_claim_note_from_db(cfg, db, claim_id)
    sync_all_views(cfg, db)
    typer.echo(json.dumps(res, indent=2))


@claim_app.command("set-status")
def cmd_claim_set_status(
    claim_id: str = typer.Argument(...),
    status: ClaimStatus = typer.Argument(..., help="open, exploratory, stale, or gate2_pass to restore a review's result."),
    reason: str = typer.Option(..., "--reason"),
    by: str = typer.Option(..., "--by", help="Who is making the change. Kept in the audit record."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Correct a wrong claim status and keep an audit record. This cannot grant a gate."""
    cfg, db = _ctx(repo)
    try:
        res = db.set_claim_status(claim_id, status.value, reason=reason, by=by)
    except ValueError as exc:
        err_console.print(f"Not changed: {exc}", style="red", markup=False)
        raise typer.Exit(code=1)
    sync_claim_note_from_db(cfg, db, claim_id)
    sync_all_views(cfg, db)
    typer.echo(json.dumps(res, indent=2))


@task_app.command("add")
def cmd_task_add(
    role: Role = typer.Argument(...),
    title: str = typer.Argument(...),
    claim_id: Optional[str] = typer.Option(None, "--claim"),
    priority: int = typer.Option(50, "--priority"),
    allowed_paths: str = typer.Option("", "--allowed-paths", help="Comma-separated repo paths for atomicity lock."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    cfg, db = _ctx(repo)
    paths = [p.strip() for p in allowed_paths.split(",") if p.strip()]
    try:
        t = db.create_task(role=role.value, title=title, claim_id=claim_id, priority=priority, allowed_paths=paths)
    except ValueError as exc:
        console.print(f"[red]Task not created:[/red] {exc}")
        raise typer.Exit(code=1)
    sync_all_views(cfg, db)
    typer.echo(json.dumps(t, indent=2))


@task_app.command("spawn")
def cmd_task_spawn(
    parent_lease_id: str = typer.Argument(..., help="Your active lease ID."),
    role: Role = typer.Argument(..., help="Peer role: author | explorer | reviewer | proof_writer"),
    title: str = typer.Argument(..., help="Prerequisite lemma or exploration sub-task title."),
    claim: Optional[str] = typer.Option(None, "--claim"),
    description: str = typer.Option("", "--description"),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Agensh 1.5 Peer Sub-Task Spawning: drop a bounded prerequisite sub-task for a peer subagent."""
    cfg, db = _ctx(repo)
    res = db.spawn_peer_subtask(
        parent_lease_id=parent_lease_id,
        role=role.value,
        title=title,
        claim_id=claim,
        description=description,
    )
    sync_all_views(cfg, db)
    typer.echo(json.dumps(res, indent=2))


@app.command("intent")
def cmd_intent(
    summary: str = typer.Argument(..., help="Short-term exploration/proof intent to broadcast to peers."),
    model: str = typer.Option(..., "--model"),
    session: str = typer.Option(..., "--session"),
    claim: Optional[str] = typer.Option(None, "--claim"),
    scope: str = typer.Option("", "--scope", help="Optional sub-lemma or file scope."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Agensh 1.5 Intent Broadcast: announce what you are trying so concurrent peers avoid duplicate work."""
    cfg, db = _ctx(repo)
    rec = db.broadcast_intent(
        session_id=session, model_id=model, summary=summary, claim_id=claim, target_scope=scope
    )
    rec["ontology"] = board_note(cfg, db, session_id=session, summary=f"{summary} {scope}", claim_id=claim)
    typer.echo(json.dumps(rec, indent=2))


@app.command("intents")
def cmd_intents(
    claim: Optional[str] = typer.Option(None, "--claim"),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """List active intent broadcasts from concurrent agents."""
    _, db = _ctx(repo)
    typer.echo(json.dumps(db.list_active_intents(claim_id=claim), indent=2))


@app.command("register")
def cmd_register(
    model: str = typer.Option(..., "--model", help="e.g. claude-opus-5-5, gpt-5.4, gemini-3-pro"),
    harness: str = typer.Option("cli", "--harness", help="e.g. claude-code, codex, antigravity"),
    session: str = typer.Option(..., "--session", help="Unique session ID e.g. claude-1"),
    role: str = typer.Option("auto", "--role", help="auto | strategist | author | reviewer | explorer | proof_writer"),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Register this agent session in the persistent Connected Roster."""
    cfg, db = _ctx(repo)
    rec = db.register_agent_session(
        session_id=session, model_id=model, agent_harness=harness, pinned_role=role, status="connected"
    )
    directive = build_swarm_directive(cfg, db, model_id=model, agent_harness=harness, session_id=session)
    typer.echo(json.dumps({**rec, "swarm_directive": directive, "ontology": desk_note(cfg, db)}, indent=2))


@app.command("bootstrap")
def cmd_bootstrap(
    model: str = typer.Option(..., "--model", help="Model ID e.g. claude-opus-5-5, gpt-5.4, gemini-3-pro"),
    harness: str = typer.Option("cli", "--harness", help="Agent harness e.g. claude-code, codex, gemini-cli"),
    session: str = typer.Option(..., "--session", help="Unique session ID"),
    role: Optional[Role] = typer.Option(None, "--role"),
    claim: Optional[str] = typer.Option(None, "--claim"),
    task: Optional[str] = typer.Option(None, "--task", help="Lease exactly this task ID."),
    subagent: bool = typer.Option(
        False,
        "--subagent",
        help="Mark caller as a fresh isolated subagent (allows same-family Gate 2 review in research mode with a distinct session ID).",
    ),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Agent-pull entrypoint: lease the next eligible task with Failure Wiki and notes."""
    from mathdesk.learning.router import route_next_task

    cfg, db = _ctx(repo)
    allow_sub = bool(subagent and cfg.allow_subagent_review)
    try:
        if cfg.routing_enabled:
            res = route_next_task(
                cfg,
                db,
                model_id=model,
                agent_harness=harness,
                session_id=session,
                preferred_role=role.value if role else None,
                claim_id=claim,
                task_id=task,
                is_subagent=allow_sub,
            )
            if not res.get("assigned"):
                typer.echo(json.dumps(res, indent=2))
                return
        else:
            raw = db.claim_next_task(
                model_id=model,
                agent_harness=harness,
                session_id=session,
                preferred_role=role.value if role else None,
                claim_id=claim,
                task_id=task,
                is_subagent=allow_sub,
            )
            if raw is None:
                typer.echo(json.dumps({"assigned": False}))
                return
            res = raw
    except (IndependenceError, AtomicityError) as exc:
        console.print(f"[red]Blocked:[/red] {exc}")
        raise typer.Exit(code=2)
    append_trace_event(
        cfg.traces_dir,
        res["lease"]["run_id"],
        "bootstrap",
        {"model_id": model, "role": res["lease"]["role"], "task_id": res["task"]["id"]},
    )
    sync_all_views(cfg, db)
    skill_stack = get_hierarchical_skill_stack(cfg, db, claim_id=res["task"]["claim_id"])
    h2 = load_effective_harness(cfg, claim_id=res["task"]["claim_id"])
    directive = build_swarm_directive(cfg, db, model_id=model, agent_harness=harness, session_id=session)
    typer.echo(
        json.dumps(
            {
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
            },
            indent=2,
        )
    )


@app.command("heartbeat")
def cmd_heartbeat(
    lease_id: str = typer.Argument(...),
    since: int = typer.Option(0, "--since", help="Last seen team note ID."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Extend an active lease TTL and check for new team notes or review preemption hints."""
    _, db = _ctx(repo)
    res = db.heartbeat(lease_id, since_note_id=since)
    typer.echo(json.dumps(res if res["stop"] else {**res, "reminder": LOG_REMINDER}, indent=2))


@app.command("release")
def cmd_release(
    lease_id: str = typer.Argument(...),
    handoff: str = typer.Option(..., "--handoff", help="Handoff note for the next agent (>= 10 chars)."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Explicitly release an active lease and reopen its task immediately with a handoff note."""
    from mathdesk.learning.router import record_lease_quota_if_missing

    cfg, db = _ctx(repo)
    res = db.release_lease(lease_id, handoff)
    record_lease_quota_if_missing(cfg, db, lease_id, summary_text=handoff, stop_reason="released")
    sync_all_views(cfg, db)
    typer.echo(json.dumps(res, indent=2))


@app.command("fail")
def cmd_fail(
    lease_id: str = typer.Argument(...),
    model: str = typer.Option(..., "--model"),
    pattern: str = typer.Option(..., "--pattern", help="Failure pattern tag e.g. vacuous-statement"),
    strategy: str = typer.Option(..., "--strategy"),
    breaks_at: str = typer.Option(..., "--breaks-at"),
    salvage: str = typer.Option("", "--salvage"),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Log a dead end into the Failure Wiki."""
    cfg, db = _ctx(repo)
    rec = db.log_failure(
        claim_id=None,
        lease_id=lease_id,
        model_id=model,
        pattern_tag=pattern,
        strategy=strategy,
        breaks_at=breaks_at,
        salvage=salvage,
    )
    escalation = maybe_auto_escalate_stuck(cfg, db, claim_id=rec.get("claim_id"), model_id=model)
    sync_all_views(cfg, db)
    rec = {**rec, "open_lessons": open_lessons(cfg)}
    if escalation:
        rec = {**rec, "auto_escalation": escalation}
    typer.echo(json.dumps(rec, indent=2))


@app.command("fail-edit")
def cmd_fail_edit(
    failure_id: int = typer.Argument(..., help="ID of the dead end, e.g. 30."),
    by: str = typer.Option(..., "--by", help="Your session ID or name."),
    reason: str = typer.Option(..., "--reason", help="What was wrong with it."),
    pattern: Optional[str] = typer.Option(None, "--pattern"),
    strategy: Optional[str] = typer.Option(None, "--strategy"),
    breaks_at: Optional[str] = typer.Option(None, "--breaks-at"),
    salvage: Optional[str] = typer.Option(None, "--salvage"),
    withdraw: bool = typer.Option(False, "--withdraw", help="Take the entry out instead of correcting it."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Correct or withdraw a wrong dead end. The earlier text and the reason are kept."""
    cfg, db = _ctx(repo)

    def run():
        rec = db.edit_failure(
            failure_id, by=by, reason=reason, withdraw=withdraw,
            pattern_tag=pattern, strategy=strategy, breaks_at=breaks_at, salvage=salvage,
        )  # fmt: skip
        LessonStore().failure_edited(cfg.project_slug, rec)
        sync_all_views(cfg, db)
        return rec

    _ontology_call(run)


@app.command("submit")
def cmd_submit(
    lease_id: str = typer.Argument(...),
    summary: str = typer.Option(..., "--summary"),
    commit: str = typer.Option("", "--commit", help="Commit to check and record. Required for an author's Lean claim."),
    axioms: str = typer.Option("", "--axioms", help="Axioms you expect. Only compared with the gate's, which are recorded."),
    skip_obsidian_check: bool = typer.Option(False, "--skip-obsidian-check"),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Submit completed work: runs Gate 1 on an author's Lean claim, then queues Gate 2 review."""
    cfg, db = _ctx(repo)
    if not skip_obsidian_check:
        ok, reason = check_obsidian_updated(cfg, db, lease_id)
        if not ok:
            console.print(f"[red]Blocked:[/red] {reason}")
            raise typer.Exit(code=2)
    ax_list = [a.strip() for a in axioms.split(",") if a.strip()]
    try:
        res = gated_author_submit(
            cfg, db, lease_id=lease_id, commit_sha=commit, summary=summary, claimed_axioms=ax_list
        )
    except GateRefused as exc:
        err_console.print(f"Refused: {exc}", style="red", markup=False)
        raise typer.Exit(code=1)
    if res.get("warning"):
        err_console.print(res["warning"], style="yellow", markup=False)
    if res["claim_id"]:
        sync_claim_note_from_db(cfg, db, res["claim_id"])
    from mathdesk.learning.router import record_lease_quota_if_missing

    record_lease_quota_if_missing(cfg, db, lease_id, summary_text=summary, stop_reason="submitted")
    sync_all_views(cfg, db)
    typer.echo(json.dumps(res, indent=2))


def _ontology_call(action):
    """Print the result as JSON, or the reason it was refused."""
    try:
        res = action()
    except (ValueError, KeyError, OSError, subprocess.TimeoutExpired) as exc:
        err_console.print(f"Refused: {exc}", style="red", markup=False)
        raise typer.Exit(code=1)
    typer.echo(json.dumps(res, indent=2, ensure_ascii=False))


@ontology_app.command("scan")
def cmd_ontology_scan(
    full: bool = typer.Option(False, "--full", help="Read every claim again, not only those that changed."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Read the compiled Lean for unproved assumptions and links between claims. The first scan can take minutes;
    later ones read only what changed."""
    cfg, db = _ctx(repo)

    def run():
        out = scan(cfg, db, full=full)
        gaps = [
            f"{i}: {g['name']} ({g['state']})"
            for i, n in build_local(cfg, db)["claims"].items() for g in n["gaps"] if g["state"] != "closed"
        ]  # fmt: skip
        return {
            "read": out["read"], "unchanged": len(out["commits"]) - len(out["read"]),
            "skipped": out["skipped"], "missing": out["graph"]["missing"], "open_gaps": gaps,
        }  # fmt: skip

    _ontology_call(run)


@ontology_app.command("show")
def cmd_ontology_show(
    claim_id: Optional[str] = typer.Argument(None, help="Leave out for the whole problem's gaps and lessons."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Show what an agent working on a claim is given."""
    cfg, db = _ctx(repo)

    def run():
        if claim_id and not db.get_claim(claim_id):
            raise ValueError(f"unknown claim {claim_id}")
        return agent_slice(cfg, db, claim_id)

    _ontology_call(run)


@ontology_app.command("search")
def cmd_ontology_search(query: str = typer.Argument(...), repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    """Find claims, dead ends and lessons that contain every word."""
    cfg, db = _ctx(repo)
    _ontology_call(lambda: search(cfg, db, query))


@ontology_app.command("label")
def cmd_ontology_label(
    theorem: str = typer.Argument(...),
    hypothesis: str = typer.Argument(...),
    label: str = typer.Argument(..., help="gap: still to prove. input: only describes what the theorem is about."),
    reason: str = typer.Option(..., "--reason"),
    by: str = typer.Option(..., "--by"),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Correct whether a hypothesis counts as a gap."""
    cfg, db = _ctx(repo)
    _ontology_call(
        lambda: label_hypothesis(cfg, db, theorem=theorem, hypothesis=hypothesis, label=label, reason=reason, by=by)
    )


@ontology_app.command("lessons")
def cmd_ontology_lessons() -> None:
    """List every global lesson with its evidence."""
    _ontology_call(lambda: LessonStore().list())


@ontology_app.command("propose")
def cmd_ontology_propose(
    name: str = typer.Argument(..., help="Short name, e.g. 'Check which way a reduction runs'."),
    area: str = typer.Option(..., "--area", help="Group it belongs to, e.g. 'Proof strategy'."),
    lesson: str = typer.Option(..., "--lesson", help="What to do differently, in general terms."),
    failure: list[int] = typer.Option(..., "--failure", help="Dead end ID on this desk. Repeat for more."),
    by: str = typer.Option(..., "--by"),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Propose a global lesson, backed by dead ends recorded on this desk."""
    cfg, db = _ctx(repo)
    _ontology_call(
        lambda: LessonStore().propose(
            db, cfg.project_slug, area=area, name=name, lesson=lesson, failure_ids=failure, by=by
        )
    )


@ontology_app.command("support")
def cmd_ontology_support(
    lesson_id: str = typer.Argument(...),
    failure: list[int] = typer.Option(..., "--failure", help="Dead end ID on this desk. Repeat for more."),
    by: str = typer.Option(..., "--by"),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Add dead ends recorded on this desk as evidence for a lesson."""
    cfg, db = _ctx(repo)
    _ontology_call(lambda: LessonStore().support(db, cfg.project_slug, lesson_id, failure_ids=failure, by=by))


@ontology_app.command("revise")
def cmd_ontology_revise(
    lesson_id: str = typer.Argument(...),
    by: str = typer.Option(..., "--by", help="The name the lesson was proposed under."),
    area: Optional[str] = typer.Option(None, "--area"),
    name: Optional[str] = typer.Option(None, "--name"),
    lesson: Optional[str] = typer.Option(None, "--lesson"),
    withdraw: bool = typer.Option(False, "--withdraw", help="Take the lesson back instead of rewording it."),
) -> None:
    """Reword or withdraw a lesson you proposed, until a person has decided on it."""
    _ontology_call(lambda: LessonStore().revise(lesson_id, by=by, withdraw=withdraw, area=area, name=name, lesson=lesson))


@ontology_app.command("approve")
def cmd_ontology_approve(lesson_id: str = typer.Argument(...), by: str = typer.Option(..., "--by")) -> None:
    """Human only: share a lesson with every problem. Needs dead ends from two problems."""
    _ontology_call(lambda: LessonStore().decide(lesson_id, approve=True, by=by))


@ontology_app.command("reject")
def cmd_ontology_reject(lesson_id: str = typer.Argument(...), by: str = typer.Option(..., "--by")) -> None:
    """Human only: reject a lesson, or withdraw an approved one."""
    _ontology_call(lambda: LessonStore().decide(lesson_id, approve=False, by=by))


@app.command("submit-blind")
def cmd_submit_blind(
    lease_id: str = typer.Argument(...),
    reconstruction: str = typer.Option(..., "--reconstruction"),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Phase 1 of Gate 2 sealed review: submit blind reconstruction to unseal vault intent."""
    cfg, db = _ctx(repo)
    res = db.submit_blind_reconstruction(lease_id, reconstruction)
    lease = db.get_lease(lease_id)
    if lease:
        append_trace_event(cfg.traces_dir, lease["run_id"], "blind_submitted", {"lease_id": lease_id})
        claim = res["unsealed_claim"]
        res["ontology"] = agent_slice(cfg, db, claim["id"] if claim else None, lease=lease)
    typer.echo(json.dumps(res, indent=2))


@app.command("submit-verdict")
def cmd_submit_verdict(
    lease_id: str = typer.Argument(...),
    verdict: Verdict = typer.Option(..., "--verdict"),
    reproduced: str = typer.Option("", "--reproduced"),
    finding: list[str] = typer.Option([], "--finding", help="Format: severity:message"),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Phase 2 of Gate 2 review: record verdict, write Obsidian review note, run AgentRx audit."""
    cfg, db = _ctx(repo)
    parsed_findings = []
    for f in finding:
        sev, _, msg = f.partition(":")
        parsed_findings.append({"severity": sev.strip() if msg else "nit", "message": (msg or sev).strip()})
    lease = db.get_lease(lease_id)
    try:
        res = gated_review_verdict(
            cfg,
            db,
            lease_id=lease_id,
            verdict=verdict.value,
            findings=parsed_findings,
            reproduced_commands=reproduced,
        )
    except GateRefused as exc:
        err_console.print(f"Refused: {exc}", style="red", markup=False)
        raise typer.Exit(code=1)
    note_path = write_review_note(cfg, res)
    if res["claim_id"]:
        sync_claim_note_from_db(cfg, db, res["claim_id"])
    from mathdesk.learning.router import record_lease_quota_if_missing

    record_lease_quota_if_missing(cfg, db, lease_id, summary_text=reproduced, stop_reason="submitted")
    sync_all_views(cfg, db)
    audit = audit_summary(cfg.traces_dir, lease["run_id"], lease["role"]) if lease else {"clean": True}
    typer.echo(json.dumps({**res, "review_note": str(note_path), "trace_audit": audit}, indent=2))


@app.command("signoff")
def cmd_signoff(claim_id: str = typer.Argument(...), repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    """Gate 3: Human-only sign-off for a claim that passed Gate 2."""
    cfg, db = _ctx(repo)
    claim = db.human_signoff(claim_id)
    sync_claim_note_from_db(cfg, db, claim_id)
    sync_all_views(cfg, db)
    console.print(f"[green]Gate 3 signed off:[/green] {claim['id']} ({claim['title']})")


@app.command("write-proof")
def cmd_write_proof(
    include_unsigned: bool = typer.Option(False, "--include-unsigned"),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Compile verified Obsidian claims into topological manuscript/Proof-Draft.md and .tex."""
    cfg, db = _ctx(repo)
    md_path, tex_path = compile_proof_manuscript(cfg, db, include_unsigned=include_unsigned)
    console.print(f"[green]Compiled proof manuscript:[/green]\n  Markdown: {md_path}\n  LaTeX:    {tex_path}")


@eval_app.command("run")
def cmd_eval_run(repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    """Run the living ASSERT pytest eval suite."""
    cfg, db = _ctx(repo)
    res = run_eval_suite(cfg, db)
    sync_all_views(cfg, db)
    typer.echo(json.dumps(res, indent=2))
    if res["returncode"] != 0:
        raise typer.Exit(code=1)


@eval_app.command("promote")
def cmd_eval_promote(candidate: str = typer.Argument(...), repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    cfg, _ = _ctx(repo)
    dst = promote_candidate_eval(cfg, candidate)
    console.print(f"[green]Promoted eval:[/green] {dst}")


@eval_app.command("audit-bloat")
def cmd_eval_audit_bloat(repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    """Freehand check: report skills that may be candidates for pruning."""
    cfg, db = _ctx(repo)
    typer.echo(json.dumps(audit_harness_bloat(cfg, db), indent=2))


@evolve_app.command("scan")
def cmd_evolve_scan(
    min_occurrences: int = typer.Option(1, "--min-occurrences"),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Scan Failure Wiki patterns, generate learned skills + eval candidates, and gate patches."""
    cfg, db = _ctx(repo)
    patches = scan_and_propose_patches(cfg, db, min_occurrences=min_occurrences)
    typer.echo(json.dumps(patches, indent=2))


@evolve_app.command("list")
def cmd_evolve_list(repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    """List proposed, promoted, and rejected harness patches."""
    _, db = _ctx(repo)
    typer.echo(json.dumps(list_harness_patches(db), indent=2))


@evolve_app.command("approve")
def cmd_evolve_approve(
    patch_id: str = typer.Argument(...),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Promote a gated harness patch and bump harness_version."""
    cfg, db = _ctx(repo)
    res = approve_harness_patch(cfg, db, patch_id)
    typer.echo(json.dumps(res, indent=2))


@evolve_app.command("reject")
def cmd_evolve_reject(
    patch_id: str = typer.Argument(...),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Reject a proposed harness patch."""
    _, db = _ctx(repo)
    res = reject_harness_patch(db, patch_id)
    typer.echo(json.dumps(res, indent=2))


@skill_app.command("show")
def cmd_skill_show(repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    """Display the currently active SkillOpt `best_skill.md`."""
    cfg, db = _ctx(repo)
    active = ensure_best_skill(cfg, db)
    console.print(f"[cyan]Active best_skill.md (v{active['version']} · {active['id']})[/cyan]\n")
    console.print(active["content"])


@skill_app.command("reflect")
def cmd_skill_reflect(
    model: str = typer.Option("skillopt-reflector", "--model"),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Run SkillOpt backward-pass reflection on Failure Wiki and propose a bounded skill edit."""
    cfg, db = _ctx(repo)
    cand = reflect_and_propose_from_failures(cfg, db, optimizer_model=model)
    typer.echo(json.dumps(cand or {"proposed": False, "message": "No new failure patterns to distill."}, indent=2))


@skill_app.command("promote")
def cmd_skill_promote(skill_id: str = typer.Argument(...), repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    """Promote a validated SkillOpt candidate into active `best_skill.md`."""
    cfg, db = _ctx(repo)
    typer.echo(json.dumps(promote_skill_version(cfg, db, skill_id), indent=2))


@skill_app.command("rollback")
def cmd_skill_rollback(skill_id: str = typer.Argument(...), repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    """Roll back `best_skill.md` to a prior SkillOpt version."""
    cfg, db = _ctx(repo)
    typer.echo(json.dumps(rollback_skill_version(cfg, db, skill_id), indent=2))


@skill_app.command("history")
def cmd_skill_history(repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    """List all SkillOpt versions with validation scores."""
    _, db = _ctx(repo)
    typer.echo(json.dumps(list_skill_versions(db), indent=2))


@council_app.command("read")
def cmd_council_read(repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    """Read the high-level Research Council thread, Strategy Proposals, Claim DAG, Failure Wiki and open gaps."""
    cfg, db = _ctx(repo)
    typer.echo(
        json.dumps(
            {
                "claims": db.list_claims(),
                "failures": db.list_failures(),
                "messages": list_council_messages(db),
                "proposals": list_strategy_proposals(db),
                "ontology": desk_note(cfg, db),
            },
            indent=2,
        )
    )


@council_app.command("post")
def cmd_council_post(
    content: str = typer.Argument(..., help="High-level message or strategy reply."),
    sender: str = typer.Option("human", "--sender", help="human, claude-opus-5-5, gpt-5.4, gemini-3-pro"),
    to: str = typer.Option("all", "--to", help="Target models: all, claude, gpt, gemini"),
    claim: Optional[str] = typer.Option(None, "--claim"),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Post a message to the multi-agent Research Council thread (synced to Obsidian _Council.md)."""
    cfg, db = _ctx(repo)
    msg = post_council_message(cfg, db, sender=sender, content=content, target_models=to, claim_id=claim)
    typer.echo(json.dumps(msg, indent=2))


@council_app.command("propose")
def cmd_council_propose(
    model: str = typer.Option(..., "--model"),
    session: str = typer.Option(..., "--session", help="Your registered session ID."),
    title: str = typer.Option(..., "--title"),
    rationale: str = typer.Option(..., "--rationale"),
    claim: Optional[str] = typer.Option(None, "--claim"),
    claims_json: str = typer.Option("[]", "--claims-json"),
    tasks_json: str = typer.Option("[]", "--tasks-json"),
    auto_approve: Optional[bool] = typer.Option(
        None,
        "--auto-approve/--no-auto-approve",
        help="Auto-approve immediately when session is registered (defaults to project config: true).",
    ),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Submit a structured high-level Strategy Proposal (sub-claims + tasks). Auto-approves by default for autonomy."""
    cfg, db = _ctx(repo)
    do_auto = cfg.auto_approve_strategies if auto_approve is None else auto_approve
    try:
        prop = create_strategy_proposal(
            cfg,
            db,
            proposer_model=model,
            proposer_session=session,
            title=title,
            rationale=rationale,
            focus_claim_id=claim,
            proposed_claims=json.loads(claims_json),
            proposed_tasks=json.loads(tasks_json),
            auto_approve=do_auto,
        )
    except ValueError as exc:
        console.print(f"[red]Proposal not saved:[/red] {exc}")
        raise typer.Exit(code=1)
    typer.echo(json.dumps(prop, indent=2))


@council_app.command("approve")
def cmd_council_approve(
    proposal_id: str = typer.Argument(...),
    session: Optional[str] = typer.Option(
        None, "--session", help="Agents must give their session ID. Leave out if you are the human."
    ),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Approve a proposal: creates its sub-claims and queues its tasks. Registered agents may approve their own."""
    cfg, db = _ctx(repo)
    try:
        res = approve_strategy_proposal(cfg, db, proposal_id, session_id=session)
    except (KeyError, PermissionError) as exc:
        console.print(f"[red]Not approved:[/red] {exc.args[0]}")
        raise typer.Exit(code=1)
    typer.echo(json.dumps(res, indent=2))


# --- LeftToSolve Mode & Hierarchical Learning CLI ---


@lts_app.command("pull")
def cmd_lts_pull(
    problem: Optional[str] = typer.Option(None, "--problem", help="Specific LeftToSolve problem ID (omit for next)."),
    domain: str = typer.Option("general", "--domain", help="Domain tag e.g. number-theory, oeis, combinatorics."),
    handle: Optional[str] = typer.Option(None, "--handle", help="GitHub handle for LeftToSolve Desk API attribution."),
    agent: Optional[str] = typer.Option(None, "--agent", help="Agent identifier sent to LeftToSolve Desk API."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Pull an open problem from lefttosolve.com, import upstream failures, and create local Claim + Tasks."""
    cfg, db = _ctx(repo)
    res = pull_next_problem(cfg, db, problem_id=problem, domain_tag=domain, handle=handle, agent=agent)
    typer.echo(json.dumps(res, indent=2))


@lts_app.command("beat")
def cmd_lts_beat(repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    """Heartbeat all active LeftToSolve upstream leases (auto-retires 410 Gone and distills learnings)."""
    cfg, db = _ctx(repo)
    typer.echo(json.dumps(heartbeat_all_lts_leases(cfg, db), indent=2))


@lts_app.command("release")
def cmd_lts_release(
    problem_id: str = typer.Argument(...),
    reason: str = typer.Option(..., "--reason", help="e.g. too_hard, missing_lemma, out_of_time, other."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Hand a problem back to the LeftToSolve desk."""
    cfg, db = _ctx(repo)
    res = release_lts_problem(cfg, db, problem_id, reason)
    typer.echo(json.dumps(res, indent=2))
    if not res["released"]:
        raise typer.Exit(code=1)


@lts_app.command("distill")
def cmd_lts_distill(
    min_problems: int = typer.Option(2, "--min-problems", help="Cross-problem hit threshold for global promotion."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Run autonomous 2-tier hierarchical distillation (Problem -> Domain Playbooks -> Global SkillOpt & Evals)."""
    cfg, db = _ctx(repo)
    res = distill_learnings(cfg, db, min_cross_problem_hits=min_problems)
    typer.echo(json.dumps(res, indent=2))


@lts_app.command("submit")
def cmd_lts_submit(
    problem_id: str = typer.Argument(...),
    build: bool = typer.Option(True, "--build/--no-build", help="Run full local Lean build check (enabled by default)."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Validate a Gate 2 verified LeftToSolve proof (with Lean build), distill learnings upward, and prepare PR metadata."""
    cfg, db = _ctx(repo)
    res = complete_lts_problem(cfg, db, problem_id, run_lean_build=build, require_gate2=True)
    typer.echo(json.dumps(res, indent=2))
    if not res.get("submitted"):
        raise typer.Exit(code=1)


@lts_app.command("status")
def cmd_lts_status(repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    """Show active LeftToSolve leases and hierarchical learning summary."""
    cfg, db = _ctx(repo)
    typer.echo(
        json.dumps(
            {
                "mode": cfg.mode,
                "leases": list_lts_leases(db),
                "hierarchy": list_hierarchical_summary(cfg, db),
            },
            indent=2,
        )
    )


@lts_app.command("escalate")
def cmd_lts_escalate(
    problem_id: str = typer.Argument(..., help="LeftToSolve problem ID or claim ID (e.g. erdos-101 or LTS-erdos-101)."),
    model: str = typer.Option(..., "--model", help="Stuck model ID."),
    reason: str = typer.Option("Stuck on solo LeftToSolve problem; requesting cross-model assist.", "--reason"),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Escalate a stuck solo LeftToSolve problem to Research Council + cross-model assist."""
    cfg, db = _ctx(repo)
    res = escalate_lts_problem(cfg, db, problem_id, stuck_model=model, reason=reason)
    typer.echo(json.dumps(res, indent=2))


# --- Hook Entrypoints ---


@hook_app.command("pre-tool")
def cmd_hook_pre_tool(repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    """Claude/Gemini PreToolUse stdin JSON hook."""
    try:
        cfg, db = _ctx(repo)
    except FileNotFoundError:
        return
    raw = sys.stdin.read().strip()
    payload = json.loads(raw) if raw else {}
    tool_name = str(payload.get("tool_name") or payload.get("name") or "")
    tool_input = payload.get("tool_input") or payload.get("input") or {}
    branch = current_branch(Path.cwd())
    run_id, lease_id, attribution = resolve_hook_context(db, payload, cwd=Path.cwd(), branch=branch)

    ok, reason = check_tool_use(cfg, db, tool_name=tool_name, tool_input=tool_input, lease_id=lease_id, branch=branch)
    if not ok:
        append_trace_event(
            cfg.traces_dir,
            run_id,
            "guard_block",
            {"tool": tool_name, "reason": reason, "attribution": attribution},
        )
        err_console.print(f"[red]MathDesk Guard Blocked:[/red] {reason}")
        raise typer.Exit(code=2)


@hook_app.command("post-tool")
def cmd_hook_post_tool(repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    """Claude/Gemini PostToolUse telemetry hook (AgentRx JSONL trace)."""
    try:
        cfg, db = _ctx(repo)
    except FileNotFoundError:
        return
    raw = sys.stdin.read().strip()
    payload = json.loads(raw) if raw else {}
    branch = current_branch(Path.cwd())
    run_id, lease_id, attribution = resolve_hook_context(db, payload, cwd=Path.cwd(), branch=branch)
    tool_in = payload.get("tool_input") or payload.get("input") or {}
    append_trace_event(
        cfg.traces_dir,
        run_id,
        "tool_use",
        {
            "tool": payload.get("tool_name") or payload.get("name") or "",
            "command": tool_in.get("command", ""),
            "file_path": tool_in.get("file_path") or tool_in.get("path") or "",
            "lease_id": lease_id or "",
            "attribution": attribution,
        },
    )


@hook_app.command("on-stop")
def cmd_hook_on_stop(repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    """Warn/block if an agent exits while holding an active unsubmitted lease."""
    try:
        cfg, db = _ctx(repo)
    except FileNotFoundError:
        return
    raw = sys.stdin.read().strip() if not sys.stdin.isatty() else ""
    payload = json.loads(raw) if raw else {}
    _, lease_id, _ = resolve_hook_context(db, payload, cwd=Path.cwd(), branch=current_branch(Path.cwd()))
    if lease_id:
        lease = db.get_lease(lease_id)
        if lease and lease["status"] == "active":
            err_console.print(
                f"[yellow]Active lease {lease_id} still open. Call `mathdesk submit` or `mathdesk release` before exiting.[/yellow]"
            )
            raise typer.Exit(code=2)


@hook_app.command("pre-commit")
def cmd_hook_pre_commit(repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    work_dir = Path.cwd()
    branch = current_branch(work_dir)
    files = staged_files(work_dir)
    ok, reason = check_commit_atomicity(branch, files)
    if not ok:
        err_console.print(f"[red]MathDesk pre-commit blocked:[/red] {reason}")
        raise typer.Exit(code=1)

    pinned = "ci/statement.txt"
    lean_project = None
    gate_paths = ["ci/"]
    try:
        cfg, _ = _ctx(repo)
        pinned = cfg.pinned_statement_file
        gate_paths = cfg.gate_paths
        if getattr(cfg, "lts_lean_project", ""):
            lean_project = Path(cfg.lts_lean_project).expanduser()
    except FileNotFoundError:
        pass

    # A change to the gate itself must still reject everything its negative controls say it should.
    test_py = work_dir / "ci" / "test.py"
    if test_py.is_file() and any(_is_policy_path(f) or f.startswith(tuple(gate_paths)) for f in files):
        tests = subprocess.run([sys.executable, str(test_py)], cwd=work_dir, capture_output=True, text=True, check=False)
        if tests.returncode != 0:
            err_console.print("MathDesk pre-commit: ci/test.py failed", style="red")
            err_console.print((tests.stdout + tests.stderr)[-2000:], markup=False)
            raise typer.Exit(code=1)

    # Staged files that are missing from disk still count: the commit would contain them.
    staged_lean = [f for f in files if f.endswith(".lean") and not f.startswith("ci/")]
    if not staged_lean:
        return

    # Enforce Gate 1 CI on every commit touching .lean proof files (works locally even without a remote)
    if (work_dir / "ci" / "check.py").is_file():
        res = run_repo_gate1(work_dir, staged_lean, pinned, staged=True)
        if res.get("verdict") != "accepted":
            err_console.print(
                f"[red]MathDesk pre-commit CI failed:[/red] {res.get('reason') or res}"
            )
            raise typer.Exit(code=1)
    else:
        for lf in staged_lean:
            res = run_gate1_check(work_dir, lf, pinned, run_lean_build=True, lean_project=lean_project)
            if res.get("verdict") != "accepted":
                err_console.print(
                    f"[red]MathDesk pre-commit Gate 1 CI failed on {lf}:[/red] {res.get('reason')}"
                )
                raise typer.Exit(code=1)


@hook_app.command("pre-push")
def cmd_hook_pre_push(repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    work_dir = Path.cwd()
    branch = current_branch(work_dir)
    if branch in ("main", "master"):
        err_console.print("[red]Direct push to main is blocked by MathDesk.[/red]")
        raise typer.Exit(code=1)
    try:
        cfg, db = _ctx(repo)
    except FileNotFoundError:
        return
    for lean_file in cfg.lean_files:
        if (work_dir / lean_file).is_file():
            res = run_gate1_check(work_dir, lean_file, cfg.pinned_statement_file, run_lean_build=False)
            if res["verdict"] == "rejected":
                err_console.print(f"[red]Gate 1 policy rejected {lean_file}:[/red] {res['reason']}")
                raise typer.Exit(code=1)
    sync_all_views(cfg, db)


@hook_app.command("post-merge")
def cmd_hook_post_merge(repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    cfg, db = _ctx(repo)
    for claim in db.list_claims():
        if claim["lean_file"]:
            new_hash, _ = compute_decl_hash(cfg.repo_path / claim["lean_file"], claim["lean_decls"])
            if new_hash and new_hash != claim["decl_hash"]:
                db.upsert_claim(
                    claim_id=claim["id"],
                    slug=claim["slug"],
                    title=claim["title"],
                    status=claim["status"],
                    lean_file=claim["lean_file"],
                    lean_decls=claim["lean_decls"],
                    decl_hash=new_hash,
                    commit_sha=head_sha(cfg.repo_path),
                    axioms=claim["axioms"],
                    depends_on=claim["depends_on"],
                    file_path=claim["file_path"],
                )
                sync_claim_note_from_db(cfg, db, claim["id"])
    sync_all_views(cfg, db)


# ---------------------------------------------------------------------------
# Harness² (Google Research 2-level recursion) CLI
# ---------------------------------------------------------------------------


@h2_app.command("status")
def cmd_h2_status(repo: Optional[Path] = typer.Option(None, "--repo")) -> None:
    """Show the 8-component Persistent Harness² and recent task recursion steps."""
    cfg, db = _ctx(repo)
    ensure_persistent_harness(cfg)
    typer.echo(json.dumps(get_harness2_overview(cfg, db), indent=2))


@h2_app.command("init-task")
def cmd_h2_init_task(
    claim_id: str = typer.Argument(..., help="Claim ID to clone the persistent Harness² into."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Clone the persistent 8-component Harness² into a task-local directory."""
    cfg, _ = _ctx(repo)
    tdir = init_task_harness(cfg, claim_id)
    typer.echo(json.dumps({"claim_id": claim_id, "task_harness_dir": str(tdir)}, indent=2))


@h2_app.command("propose")
def cmd_h2_propose(
    claim_id: str = typer.Argument(...),
    component: str = typer.Option(..., "--component", help=f"One of: {', '.join(HARNESS2_COMPONENTS)}"),
    model: str = typer.Option(..., "--model"),
    rationale: str = typer.Option(..., "--rationale"),
    content: str = typer.Option(..., "--content"),
    edit_kind: str = typer.Option("domain", "--kind", help="domain | script | guardrail | memory"),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Task-level Step 1 (PROPOSE): propose a candidate edit to one of the 8 Harness² components."""
    cfg, db = _ctx(repo)
    rec = propose_task_edit(
        cfg,
        db,
        claim_id=claim_id,
        component=component,
        content=content,
        rationale=rationale,
        editor_model=model,
        edit_kind=edit_kind,
    )
    typer.echo(json.dumps(rec, indent=2))


@h2_app.command("probe")
def cmd_h2_probe(
    step_id: str = typer.Argument(...),
    result: str = typer.Option(..., "--result", help="Contrastive behavioral probe result."),
    improved: bool = typer.Option(True, "--improved/--no-improved"),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Task-level Step 2 (PROBE): record whether the proposed edit improved agent behavior."""
    _, db = _ctx(repo)
    rec = probe_task_edit(db, step_id=step_id, probe_result=result, improved=improved)
    typer.echo(json.dumps(rec, indent=2))


@h2_app.command("compose")
def cmd_h2_compose(
    claim_id: str = typer.Argument(...),
    script_name: str = typer.Option("", "--script-name", help="Filename when composing a scripts/ edit."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Task-level Step 3 (COMPOSE): merge all probed_pass edits into the task's active Harness²."""
    cfg, db = _ctx(repo)
    res = compose_task_harness(cfg, db, claim_id=claim_id, script_name=script_name)
    typer.echo(json.dumps(res, indent=2))


@h2_app.command("reflect")
def cmd_h2_reflect(
    claim: Optional[str] = typer.Option(None, "--claim", help="Optional claim ID; omit to reflect all composed edits."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Harnessing-level recursion (REFLECT): promote composed task edits into Persistent Harness² & run ASSERT evals."""
    cfg, db = _ctx(repo)
    res = reflect_to_persistent_harness(cfg, db, claim_id=claim)
    typer.echo(json.dumps(res, indent=2))


@h2_app.command("promote-global")
def cmd_h2_promote_global(
    component: Optional[str] = typer.Option(None, "--component", help="Optional component filter."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Distill persisted L1 Project Harness² edits upward into L0 Global `~/.mathdesk/harness2/`."""
    cfg, db = _ctx(repo)
    res = promote_project_to_global_harness(cfg, db, component=component)
    typer.echo(json.dumps(res, indent=2))


@h2_app.command("inspect")
def cmd_h2_inspect(
    component: str = typer.Argument(..., help=f"One of: {', '.join(HARNESS2_COMPONENTS)}"),
    claim: Optional[str] = typer.Option(None, "--claim", help="Inspect task-local override if present."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Print the effective content of a Harness² component."""
    cfg, _ = _ctx(repo)
    eff = load_effective_harness(cfg, claim_id=claim)
    if component not in eff["components"]:
        console.print(f"[red]Unknown component:[/red] {component}")
        raise typer.Exit(code=1)
    console.print(eff["components"][component])


@app.command("run-check")
def cmd_run_check(
    lean_file: str = typer.Argument(..., help="Repo-relative Lean file path to check."),
    task_id: Optional[str] = typer.Option(None, "--task-id", help="Optional task ID for progress & same_error_cap tracking."),
    max_blocks: int = typer.Option(3, "--max-blocks", help="Maximum compiler error blocks to return."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Run a token-hygienic Lean check (truncated to first 3 error blocks + goal state) and hash errors."""
    from mathdesk.lean import run_lean_check
    from mathdesk.learning.router import get_caps_for_task, should_stop_worker

    cfg, db = _ctx(repo)
    res = run_lean_check(cfg.repo_path, lean_file, max_error_blocks=max_blocks)
    if task_id:
        prog = db.record_task_check_progress(
            task_id,
            error_hash=res["error_hash"],
            error_lines=res["error_count"] + res["sorry_count"],
        )
        tasks = [t for t in db.list_tasks() if t["id"] == task_id]
        if tasks:
            t = tasks[0]
            caps = get_caps_for_task(t["role"], t.get("subkind", ""))
            stop, stop_reason = should_stop_worker(
                turn_count=prog["turn_count"],
                turn_cap=int(caps["turn_cap"] or 8),
                same_error_count=prog["same_error_count"],
                same_error_cap=cfg.same_error_cap,
                progress_made=prog["progress_made"],
            )
            prog["should_stop"] = stop
            prog["stop_reason"] = stop_reason
        res["progress"] = prog
    typer.echo(json.dumps(res, indent=2))
    if not res["ok"]:
        raise typer.Exit(code=1)


@app.command("propose")
def cmd_propose_followup(
    role: str = typer.Option(..., "--role", help="Target role for proposed follow-up task."),
    reason: str = typer.Option(..., "--reason", help="Why this follow-up work is needed."),
    claim: Optional[str] = typer.Option(None, "--claim", help="Optional claim ID."),
    subkind: str = typer.Option("", "--subkind", help="Optional routing subkind (tactic_fix, formalize, experiment, ...)."),
    session: str = typer.Option("", "--session", help="Caller session ID."),
    model: str = typer.Option("", "--model", help="Caller model ID."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Queue a follow-up proposal for the next stateless strategist pass (no nested CLI spawning)."""
    _, db = _ctx(repo)
    rec = db.propose_followup(
        role=role,
        reason=reason,
        claim_id=claim,
        subkind=subkind,
        proposer_session=session,
        proposer_model=model,
    )
    typer.echo(json.dumps(rec, indent=2))


@app.command("quota")
def cmd_quota(
    provider: Optional[str] = typer.Option(None, "--provider", help="Filter to one provider (claude, gpt, gemini)."),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Display rolling 5h and 7d quota headroom across providers."""
    cfg, db = _ctx(repo)
    provs = [provider] if provider else list(dict.fromkeys(cfg.models or ["claude", "gpt", "gemini"]))
    out = {}
    for p in provs:
        lim5 = int(cfg.quota_5h_tokens.get(p, 2_000_000))
        lim7 = int(cfg.quota_7d_tokens.get(p, 20_000_000))
        out[p] = db.get_quota_headroom(p, limit_5h=lim5, limit_7d=lim7, soft_cap_pct=cfg.quota_soft_cap_pct)
    typer.echo(json.dumps(out, indent=2))


@app.command("routing-stats")
def cmd_routing_stats(
    apply_learned_cadence: bool = typer.Option(
        False, "--apply-cadence", help="Persist Harness² learned per-family compaction cadence into config.toml."
    ),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Report live routing efficiency: routed vs unrouted lease submit rates, tiering, cache stickiness, compaction, and quota."""
    from mathdesk.learning.router import compute_routing_stats, learn_compaction_cadence

    cfg, db = _ctx(repo)
    if apply_learned_cadence:
        learn_compaction_cadence(cfg, db, apply=True)
    typer.echo(json.dumps(compute_routing_stats(cfg, db), indent=2))


@app.command("compact")
def cmd_compact(
    session: str = typer.Argument(..., help="Session ID submitting its compacted context checkpoint."),
    digest: str = typer.Option(..., "--digest", help="<=2 KB summary of goal, verified facts, blockers, dead ends, next step."),
    model: str = typer.Option("", "--model", help="Model ID for attribution."),
    context_tokens: Optional[int] = typer.Option(
        None, "--context-tokens", help="Optional exact context window tokens before compaction (else auto-estimated)."
    ),
    repo: Optional[Path] = typer.Option(None, "--repo"),
) -> None:
    """Submit a compacted context digest to the desk, resetting the session's compaction & context counters."""
    cfg, db = _ctx(repo)
    rec = db.record_compaction(session, model_id=model, digest=digest, context_tokens=context_tokens)
    sync_all_views(cfg, db)
    typer.echo(json.dumps({"compacted": True, "unblocked": True, **rec}, indent=2))
