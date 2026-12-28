"""Layer 1 CI Invariant Tests for Deterministic Routing, Quota Pacing, Guardrails & Token Hygiene."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from mathdesk.config import ProjectConfig
from mathdesk.db import DeskDB, IndependenceError
from mathdesk.hooks.guard import check_tool_use
from mathdesk.hooks.tracer import load_trace
from mathdesk.lean import parse_lean_errors
from mathdesk.learning.router import (
    build_handoff_digest,
    compute_task_score,
    route_next_task,
    should_stop_worker,
    should_trigger_strategist,
)
from mathdesk.models import Role, TaskStatus


def _make_desk(tmp_path: Path, **cfg_overrides) -> tuple[ProjectConfig, DeskDB]:
    repo = tmp_path / "repo"
    vault = tmp_path / "vault"
    repo.mkdir(parents=True, exist_ok=True)
    vault.mkdir(parents=True, exist_ok=True)
    cfg = ProjectConfig(
        project_name="Router Test",
        project_slug="router-test",
        repo_root=str(repo),
        vault_project_dir=str(vault),
        strict_cross_model_review=True,
        stateless_strategist=True,
        **cfg_overrides,
    )
    cfg.save()
    db = DeskDB(cfg.db_path, strict_cross_model=cfg.strict_cross_model_review)
    return cfg, db


def test_role_isolation_and_nested_cli_blocking(tmp_path: Path) -> None:
    cfg, db = _make_desk(tmp_path)
    db.register_agent_session(
        session_id="strat-1", model_id="claude-opus-4", agent_harness="claude-code", pinned_role="strategist"
    )
    t_auth = db.create_task("author", "Prove L36 lemma", subkind="formalize")

    # Strategist cannot lease author/explorer/reviewer work
    with pytest.raises(IndependenceError):
        route_next_task(
            cfg,
            db,
            model_id="claude-opus-4",
            agent_harness="claude-code",
            session_id="strat-1",
            preferred_role="author",
        )

    # Strategist lease cannot edit repository files when stateless_strategist=True
    t_strat = db.create_task("strategist", "Plan next sprint", subkind="plan")
    leased = route_next_task(
        cfg,
        db,
        model_id="claude-opus-4",
        agent_harness="claude-code",
        session_id="strat-1",
        task_id=t_strat["id"],
    )
    assert leased["assigned"] is True
    ok, reason = check_tool_use(
        cfg,
        db,
        tool_name="write_file",
        tool_input={"path": str(cfg.repo_path / "worklog" / "notes.md"), "content": "hi"},
        lease_id=leased["lease"]["id"],
    )
    assert not ok and "read/ticket-only" in reason

    # Guard blocks nested agent CLI spawning (`claude`, `gemini`, `codex`)
    for nested_cmd in (
        "claude --print 'solve this'",
        "echo ok && gemini -p 'explore'",
        "codex exec 'fix lean'",
    ):
        ok_cmd, msg_cmd = check_tool_use(
            cfg, db, tool_name="bash", tool_input={"command": nested_cmd}, lease_id=leased["lease"]["id"]
        )
        assert not ok_cmd and "Nested agent CLI spawning" in msg_cmd
    assert t_auth["status"] == TaskStatus.OPEN


def test_reviewer_independence_enforced(tmp_path: Path) -> None:
    cfg, db = _make_desk(tmp_path)
    db.upsert_claim("L36", "l36", "Simple 3-vc 4/3", lean_file="work/L36/Lemma.lean")
    # Record claude as author in provenance
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO provenance (claim_id, action, role, model_id, model_family, agent_harness, session_id, commit_sha, created_at)
            VALUES ('L36', 'author_submit', 'author', 'claude-sonnet-4', 'claude', 'claude-code', 'auth-s1', '', '2026-12-26T00:00:00+00:00')
            """
        )
    db.create_task("reviewer", "Gate 2 review L36", claim_id="L36", subkind="gate2", exclude_models=["claude"])

    # Claude cannot lease its own review
    res_claude = route_next_task(
        cfg,
        db,
        model_id="claude-sonnet-4",
        agent_harness="claude-code",
        session_id="rev-claude-1",
        preferred_role="reviewer",
    )
    assert res_claude["assigned"] is False

    # Gemini (different model family) succeeds
    res_gemini = route_next_task(
        cfg,
        db,
        model_id="gemini-neon-medium",
        agent_harness="gemini-cli",
        session_id="rev-gemini-1",
        preferred_role="reviewer",
    )
    assert res_gemini["assigned"] is True
    assert res_gemini["lease"]["role"] == Role.REVIEWER


def test_quota_backoff_spillover_and_reserve_band(tmp_path: Path) -> None:
    cfg, db = _make_desk(
        tmp_path,
        quota_enforcement_enabled=True,
        quota_5h_tokens={"gemini": 100_000, "claude": 100_000, "gpt": 100_000},
        quota_soft_cap_pct=0.80,
    )
    # Burn 85% of Gemini's 5h quota -> above 80% soft cap
    db.record_quota_usage("gemini", model_id="gemini-neon", tokens_in=85_000, tokens_out=0)

    t_exp = db.create_task("explorer", "Run E41 experiment", subkind="experiment")

    # Tier 1 explorer on Gemini gets status: backoff + spillover suggestion (claude:sonnet)
    res_back = route_next_task(
        cfg, db, model_id="gemini-neon", agent_harness="gemini-cli", session_id="exp-g1"
    )
    assert res_back["assigned"] is False
    assert res_back["status"] == "backoff"
    assert res_back["fallback_provider"] == "claude:sonnet"

    # Codex/GPT is excluded from Tier 1 explorer under cascade_v1
    res_codex = route_next_task(
        cfg, db, model_id="gpt-5-codex", agent_harness="codex", session_id="exp-c1"
    )
    assert res_codex["assigned"] is False
    assert res_codex["status"] == "backoff"

    # Claude (under soft cap) picks up the spillover task cleanly
    res_claude = route_next_task(
        cfg, db, model_id="claude-sonnet-4", agent_harness="claude-code", session_id="exp-cl1"
    )
    assert res_claude["assigned"] is True
    assert res_claude["task"]["id"] == t_exp["id"]

    # Reserve band: Gemini at 85% (above soft cap, below 100%) IS still permitted for Gate 2 review & Tier 3 escalation
    t_rev = db.create_task("reviewer", "Gate 2 review", subkind="gate2")
    res_rev = route_next_task(
        cfg, db, model_id="gemini-neon", agent_harness="gemini-cli", session_id="rev-g2"
    )
    assert res_rev["assigned"] is True
    assert res_rev["task"]["id"] == t_rev["id"]


def test_priority_ordering_and_sticky_cache_affinity(tmp_path: Path) -> None:
    cfg, db = _make_desk(tmp_path)
    t_exp = db.create_task("explorer", "Low priority explore", subkind="experiment", priority=80)
    t_auth1 = db.create_task("author", "Tier 1 formalize", subkind="formalize", priority=50)
    t_auth2 = db.create_task("author", "Tier 2 escalated", subkind="formalize", priority=50, current_tier=2)
    t_pol = db.create_task("policy_author", "Fix CI", subkind="ci", priority=50)
    t_rev = db.create_task("reviewer", "Gate 2 review", subkind="gate2", priority=50)

    # Strict role priority: reviewer > policy_author > author(escalated) > author(tier1) > explorer
    scores = [
        compute_task_score(t, "claude")
        for t in (t_rev, t_pol, t_auth2, t_auth1, t_exp)
    ]
    assert scores == sorted(scores, reverse=True)

    # Sticky cache affinity breaks ties in favor of warm prefix provider
    t_warm = db.create_task("author", "Warm file", subkind="formalize", priority=50, last_model_family="claude")
    t_cold = db.create_task("author", "Cold file", subkind="formalize", priority=50, last_model_family="gemini")
    assert compute_task_score(t_warm, "claude") > compute_task_score(t_cold, "claude")


def test_finite_termination_and_handoff_digest_cap(tmp_path: Path) -> None:
    cfg, db = _make_desk(tmp_path)
    task = db.create_task("author", "Hard lemma", subkind="formalize", current_tier=1, max_tier=3)

    # Handoff digest is strictly capped at <= 2048 bytes
    huge_digest = build_handoff_digest(
        git_diff_summary="x" * 3000,
        errors=["error " + "y" * 2000] * 5,
        tried_strategies=["simp " + "z" * 1000] * 10,
    )
    assert len(huge_digest.encode("utf-8")) <= 2048

    # Tier 1 -> Tier 2 -> Tier 3 -> blocked_needs_strategy (finite termination)
    r1 = db.escalate_task(task["id"], handoff_digest=huge_digest, reason="same_error_cap", failed_model_family="claude")
    assert r1["escalated"] is True and r1["task"]["current_tier"] == 2
    r2 = db.escalate_task(task["id"], handoff_digest=huge_digest, reason="turn_cap", failed_model_family="claude")
    assert r2["escalated"] is True and r2["task"]["current_tier"] == 3
    r3 = db.escalate_task(task["id"], handoff_digest=huge_digest, reason="tier3_failed", failed_model_family="gpt")
    assert r3["escalated"] is False
    assert r3["blocked"] is True
    assert r3["task"]["status"] == TaskStatus.BLOCKED_NEEDS_STRATEGY
    assert r3["strategist_task"] is not None
    assert r3["strategist_task"]["role"] == Role.STRATEGIST

    trig, trig_reason = should_trigger_strategist(db)
    assert trig is True and "blocked_needs_strategy" in trig_reason


def test_concurrency_safety_single_lease(tmp_path: Path) -> None:
    cfg, db = _make_desk(tmp_path)
    task = db.create_task("explorer", "Single contested task", subkind="experiment")

    def _try_lease(idx: int) -> bool:
        try:
            res = route_next_task(
                cfg,
                db,
                model_id="gemini-neon",
                agent_harness="gemini-cli",
                session_id=f"worker-{idx}",
                task_id=task["id"],
            )
            return bool(res.get("assigned"))
        except Exception:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(_try_lease, range(8)))

    assert sum(outcomes) == 1


def test_progress_stopping_lean_error_hash_and_telemetry(tmp_path: Path) -> None:
    cfg, db = _make_desk(tmp_path)
    sample_err = "\n".join(
        [
            "work/L36/Lemma.lean:100:4: error: unsolved goals\n⊢ 3 * tourCost c p ≤ 4 * fractionalCost c x",
            "work/L36/Lemma.lean:140:2: error: type mismatch\n  h",
            "work/L36/Lemma.lean:190:2: error: unknown identifier 'foo'",
            "work/L36/Lemma.lean:220:2: error: fourth error should be truncated",
        ]
    )
    parsed = parse_lean_errors(sample_err, max_blocks=3)
    assert parsed["error_count"] == 4
    assert len(parsed["error_blocks"]) == 3
    assert "fourth error" not in parsed["truncated_output"]

    # Same semantic error at shifted line numbers produces identical hash
    shifted = sample_err.replace(":100:4:", ":105:4:").replace(":140:2:", ":145:2:").replace(":190:2:", ":195:2:")
    assert parse_lean_errors(shifted, max_blocks=3)["error_hash"] == parsed["error_hash"]

    # Progress-based stopping: decreasing error lines grants grace; identical error hash twice aborts
    stop1, reason1 = should_stop_worker(turn_count=6, turn_cap=6, same_error_count=1, same_error_cap=2, progress_made=True)
    assert not stop1 and reason1 == "continue"
    stop2, reason2 = should_stop_worker(turn_count=3, turn_cap=6, same_error_count=2, same_error_cap=2, progress_made=False)
    assert stop2 and reason2 == "same_error_cap"

    # Shadow telemetry written on route_next_task
    task = db.create_task("author", "Telemetry test", subkind="tactic_fix")
    leased = route_next_task(cfg, db, model_id="gemini-neon", agent_harness="gemini-cli", session_id="tel-1")
    assert leased["assigned"] is True
    events = load_trace(cfg.traces_dir, leased["lease"]["run_id"])
    router_events = [e for e in events if e["event"] == "router_decision"]
    assert len(router_events) == 1
    assert router_events[0]["task_id"] == task["id"]
    assert router_events[0]["tier"] == 1


def test_cli_bootstrap_routing_auto_quota_and_routing_stats(tmp_path: Path) -> None:
    import json
    from typer.testing import CliRunner
    from mathdesk.cli import app
    from mathdesk.learning.router import compute_routing_stats, record_lease_quota_if_missing

    cfg, db = _make_desk(tmp_path)
    task = db.create_task("author", "CLI routed task", subkind="tactic_fix")
    runner = CliRunner()

    # 1. CLI bootstrap enforces Tier 1 Codex exclusion via route_next_task
    res_codex = runner.invoke(
        app,
        ["bootstrap", "--model", "gpt-5.4", "--harness", "codex", "--session", "cli-gpt", "--repo", str(cfg.repo_path)],
    )
    assert res_codex.exit_code == 0
    payload_codex = json.loads(res_codex.output)
    assert payload_codex["assigned"] is False
    assert payload_codex["status"] == "backoff"

    # 2. Gemini CLI bootstrap leases Tier 1 task, returns routing_decision + emits router_decision trace
    res_gem = runner.invoke(
        app,
        ["bootstrap", "--model", "gemini-neon", "--harness", "gemini-cli", "--session", "cli-gem", "--repo", str(cfg.repo_path)],
    )
    assert res_gem.exit_code == 0
    payload_gem = json.loads(res_gem.output)
    assert payload_gem["assigned"] is True
    assert payload_gem["routing_decision"]["tier"] == 1
    assert payload_gem["task"]["id"] == task["id"]
    lease_id = payload_gem["lease"]["id"]

    # 3. Releasing lease auto-records estimated quota once (no double counting)
    res_rel = runner.invoke(
        app,
        ["release", lease_id, "--handoff", "Handing off after partial progress on Lemma", "--repo", str(cfg.repo_path)],
    )
    assert res_rel.exit_code == 0
    assert record_lease_quota_if_missing(cfg, db, lease_id, summary_text="dup") is None

    # 4. routing-stats reports routed lease, router_decision event, and populated quota_ledger
    res_stats = runner.invoke(app, ["routing-stats", "--repo", str(cfg.repo_path)])
    assert res_stats.exit_code == 0
    stats = json.loads(res_stats.output)
    assert stats["leases"]["routed"]["total"] == 1
    assert stats["leases"]["routed"]["released"] == 1
    assert stats["router_telemetry"]["router_decision_events"] == 1
    assert stats["quota"]["ledger_rows"] == 1
    assert stats["quota"]["providers"]["gemini"]["used_5h"] > 0
    assert compute_routing_stats(cfg, db)["quota"]["ledger_rows"] == 1


def test_tier1_failover_when_preferred_providers_capped_or_starved(tmp_path: Path) -> None:
    cfg, db = _make_desk(
        tmp_path,
        quota_enforcement_enabled=True,
        quota_5h_tokens={"gemini": 100_000, "claude": 100_000, "gpt": 100_000},
        quota_soft_cap_pct=0.80,
        tier1_failover_grace_minutes=5,
    )
    # 1. Both Claude and Gemini exceed soft cap -> Codex (gpt) immediately takes over Tier 1 (no stall)
    db.record_quota_usage("claude", model_id="claude-sonnet-4", tokens_in=85_000, tokens_out=0)
    db.record_quota_usage("gemini", model_id="gemini-neon", tokens_in=85_000, tokens_out=0)
    t1 = db.create_task("author", "Formalize L40", subkind="formalize")
    res_cap = route_next_task(cfg, db, model_id="gpt-5.4", agent_harness="codex", session_id="gpt-failover-1")
    assert res_cap["assigned"] is True
    assert res_cap["task"]["id"] == t1["id"]
    assert res_cap["routing_decision"]["failover_reason"] == "preferred_providers_capped"

    # 2. Fresh desk where preferred providers have headroom on paper, but task has waited >= 5 min -> Codex takes over
    cfg2, db2 = _make_desk(tmp_path / "starved", tier1_failover_grace_minutes=5)
    t2 = db2.create_task("author", "Starved Tier 1 task", subkind="formalize")
    with db2.transaction() as conn:
        conn.execute(
            "UPDATE tasks SET created_at = '2026-01-01T00:00:00+00:00' WHERE id = ?",
            (t2["id"],),
        )
    res_starve = route_next_task(cfg2, db2, model_id="gpt-5.4", agent_harness="codex", session_id="gpt-failover-2")
    assert res_starve["assigned"] is True
    assert res_starve["task"]["id"] == t2["id"]
    assert res_starve["routing_decision"]["failover_reason"] == "starvation_grace_elapsed"


def test_session_lease_cap_and_calibrated_gemini_quota_pacing(tmp_path: Path) -> None:
    from mathdesk.learning.router import learn_compaction_cadence, pick_fallback_provider

    cfg, db = _make_desk(tmp_path, max_leases_per_session=2)
    # By default quota_enforcement_enabled is False (agents are never halted by synthetic 5h/7d caps)
    assert cfg.quota_enforcement_enabled is False
    assert cfg.compact_cadence_by_family == {"claude": 5, "gemini": 4, "gpt": 3}
    assert cfg.max_context_tokens_by_family == {"claude": 120_000, "gemini": 90_000, "gpt": 80_000}

    # 1. Single session hits compact_required after cadence=2, then submit_compaction unblocks immediately
    for i in range(5):
        db.create_task("explorer", f"Explore item {i}", subkind="experiment")

    r1 = route_next_task(cfg, db, model_id="gemini-neon", agent_harness="gemini-cli", session_id="marathon-1")
    assert r1["assigned"] is True
    assert r1["routing_decision"]["leases_until_compaction"] == 1
    db.release_lease(r1["lease"]["id"], "Finished first exploration step cleanly")

    r2 = route_next_task(cfg, db, model_id="gemini-neon", agent_harness="gemini-cli", session_id="marathon-1")
    assert r2["assigned"] is True
    assert r2["routing_decision"]["leases_until_compaction"] == 0
    db.release_lease(r2["lease"]["id"], "Finished second exploration step cleanly")

    r3 = route_next_task(cfg, db, model_id="gemini-neon", agent_harness="gemini-cli", session_id="marathon-1")
    assert r3["assigned"] is False
    assert r3["status"] == "compact_required"
    assert r3["compact_cadence"] == 2

    # Submitting a compacted digest resets the counter and immediately unblocks the SAME session
    cmp = db.record_compaction(
        "marathon-1",
        model_id="gemini-neon",
        digest="Goal: close E41. Verified: base case. Next: test pocket3.",
    )
    assert cmp["leases_before"] == 2
    r3_unblocked = route_next_task(cfg, db, model_id="gemini-neon", agent_harness="gemini-cli", session_id="marathon-1")
    assert r3_unblocked["assigned"] is True

    # 1b. Context-token budget also triggers compact_required even after just 1 heavy lease!
    db.record_quota_usage(
        "gemini",
        model_id="gemini-neon",
        tokens_in=95_000,
        tokens_out=5_000,
        run_id=r3_unblocked["lease"]["run_id"],
    )
    db.release_lease(r3_unblocked["lease"]["id"], "Heavy context lease done cleanly")
    r4_ctx = route_next_task(cfg, db, model_id="gemini-neon", agent_harness="gemini-cli", session_id="marathon-1")
    assert r4_ctx["assigned"] is False
    assert r4_ctx["status"] == "compact_required"
    assert r4_ctx["context_tokens_since_compaction"] >= 90_000

    # 2. Even with high 5h ledger totals, default quota_enforcement_enabled=False does NOT halt fresh sessions
    db.record_quota_usage("gemini", model_id="gemini-neon", tokens_in=500_000, tokens_out=0)
    r_still_runs = route_next_task(cfg, db, model_id="gemini-neon", agent_harness="gemini-cli", session_id="fresh-3")
    assert r_still_runs["assigned"] is True

    # 3. Headroom-aware balancing prefers provider with higher remaining headroom
    cfg_bal, db_bal = _make_desk(tmp_path / "bal", quota_5h_tokens={"gemini": 150_000, "claude": 300_000, "gpt": 150_000})
    db_bal.record_quota_usage("gemini", model_id="gemini-neon", tokens_in=80_000, tokens_out=0)  # ~47% left
    spec, _ = pick_fallback_provider(cfg_bal, db_bal, role="explorer", subkind="experiment", tier=1)
    assert spec == "claude:sonnet"

    # 4. Harness2 learn_compaction_cadence tightens family when expiry spikes at depth 3 AND learns context-token cliff
    cfg_l, db_l = _make_desk(tmp_path / "learn")
    tl = db_l.create_task("author", "Synthetic depth test")
    with db_l.transaction() as conn:
        for s_idx in range(4):
            sid = f"gpt-s{s_idx}"
            for d in range(1, 4):
                st = "submitted" if d < 3 else "expired"
                rid = f"R-{s_idx}-{d}"
                conn.execute(
                    """
                    INSERT INTO leases (id, task_id, run_id, model_id, model_family, agent_harness, session_id,
                                        role, status, created_at, expires_at)
                    VALUES (?, ?, ?, 'gpt-5.4', 'gpt', 'codex', ?, 'author', ?, ?, '2026-12-28T23:00:00+00:00')
                    """,
                    (f"L-{s_idx}-{d}", tl["id"], rid, sid, st, f"2026-12-28T10:0{s_idx}:0{d}+00:00"),
                )
                # 30k per lease -> depth 3 hits 90k (80k-120k bucket) where expiry spikes
                conn.execute(
                    """
                    INSERT INTO quota_ledger (provider, model_id, tokens_in, tokens_cached, tokens_out, run_id, task_id, role, tier, created_at)
                    VALUES ('gpt', 'gpt-5.4', 28000, 14000, 2000, ?, ?, 'author', 1, ?)
                    """,
                    (rid, tl["id"], f"2026-12-28T10:0{s_idx}:0{d}+00:00"),
                )
    learned = learn_compaction_cadence(cfg_l, db_l, apply=False, min_samples=4)
    assert learned["recommended_cadence"]["gpt"] == 2
    assert learned["reasons"]["gpt"] == "degradation_at_depth_3"
    assert learned["recommended_max_context_tokens"]["gpt"] == 80_000
    assert learned["context_reasons"]["gpt"] == "context_degradation_at_80000"

    # 5. Automatic checkpoint boundary trigger persists learned cadence & context budget into config.toml
    from mathdesk.config import load_config

    db_l.update_controls(checkpoint_every_n_leases=1)
    t_trig = db_l.create_task("explorer", "Trigger checkpoint cadence tuning", subkind="experiment")
    res_trig = route_next_task(
        cfg_l, db_l, model_id="claude-sonnet-4", agent_harness="claude-code", session_id="cl-trig", preferred_role="explorer"
    )
    assert res_trig["assigned"] is True and res_trig["task"]["id"] == t_trig["id"]
    assert res_trig["routing_decision"]["cadence_tuned"]["gpt"] == 2
    reloaded = load_config(cfg_l.repo_path)
    assert reloaded.compact_cadence_by_family["gpt"] == 2
    assert reloaded.max_context_tokens_by_family["gpt"] == 80_000


def test_hook_context_resolves_run_id_without_env_vars(tmp_path: Path, monkeypatch) -> None:
    from typer.testing import CliRunner
    from mathdesk.cli import app
    from mathdesk.hooks.tracer import resolve_hook_context

    monkeypatch.delenv("MATHDESK_RUN_ID", raising=False)
    monkeypatch.delenv("MATHDESK_LEASE_ID", raising=False)
    cfg, db = _make_desk(tmp_path)
    db.upsert_claim("L47", "l47", "Chain merge lemma", lean_file="work/L47/Lemma.lean")
    db.upsert_claim("L48", "l48", "Matching decomp", lean_file="work/L48/Lemma.lean")
    t1 = db.create_task("author", "Prove L47", claim_id="L47", allowed_paths=["work/L47/"])
    t2 = db.create_task("author", "Prove L48", claim_id="L48", allowed_paths=["work/L48/"])

    r1 = route_next_task(cfg, db, model_id="gemini-neon", agent_harness="gemini-cli", session_id="sess-l47", task_id=t1["id"])
    r2 = route_next_task(cfg, db, model_id="claude-sonnet-4", agent_harness="claude-code", session_id="sess-l48", task_id=t2["id"])

    # 1. Matches by hook payload session_id
    run_id, lease_id, attr = resolve_hook_context(db, {"session_id": "sess-l48"})
    assert run_id == r2["lease"]["run_id"] and lease_id == r2["lease"]["id"] and attr == "session"

    # 2. Matches by file_path / command when session_id is absent (even with multiple concurrent leases!)
    run_id2, lease_id2, attr2 = resolve_hook_context(
        db, {"tool_name": "Bash", "tool_input": {"command": "lake env lean work/L47/Lemma.lean"}}
    )
    assert run_id2 == r1["lease"]["run_id"] and lease_id2 == r1["lease"]["id"] and attr2 == "path"

    # 3. CLI `hook post-tool` writes into the resolved `<run_id>.jsonl`, NOT `unassigned.jsonl`
    runner = CliRunner()
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "lake env lean work/L47/Lemma.lean"}})
    res = runner.invoke(app, ["hook", "post-tool", "--repo", str(cfg.repo_path)], input=payload)
    assert res.exit_code == 0
    events = load_trace(cfg.traces_dir, r1["lease"]["run_id"])
    tool_events = [e for e in events if e["event"] == "tool_use"]
    assert len(tool_events) == 1
    assert tool_events[0]["attribution"] == "path"
    assert not (cfg.traces_dir / "unassigned.jsonl").exists()


def test_incremental_ontology_refresh_coalescing_and_gate_wiring(tmp_path: Path, monkeypatch) -> None:
    import fcntl
    from mathdesk.ontology.local import _lock_file, refresh_incremental_async

    cfg, db = _make_desk(tmp_path, ontology_lean_path=[".mathdesk/ontology/lib"])

    # 1. When scan.lock is already held, refresh coalesces cleanly without spawning a duplicate process
    lf = _lock_file(cfg)
    lf.parent.mkdir(parents=True, exist_ok=True)
    with lf.open("a+") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        skipped = refresh_incremental_async(cfg, db)
        assert skipped["triggered"] is False
        assert skipped["reason"] == "scan_already_in_progress"
        fcntl.flock(held.fileno(), fcntl.LOCK_UN)

    # 2. When lock is free, refresh launches incremental `ontology scan` (no `--full`) in background
    spawned: list[list[str]] = []

    def _fake_popen(cmd, **kwargs):
        spawned.append(list(cmd))
        return object()

    monkeypatch.setattr("mathdesk.ontology.local.subprocess.Popen", _fake_popen)
    started = refresh_incremental_async(cfg, db)
    assert started == {"triggered": True, "mode": "background_incremental"}
    assert len(spawned) == 1
    assert "ontology" in spawned[0] and "scan" in spawned[0] and "--full" not in spawned[0]


def test_ontology_scan_skips_colliding_module_instead_of_failing(tmp_path: Path, monkeypatch) -> None:
    from mathdesk.graph import ModuleCollisionError
    from mathdesk.ontology.local import scan

    lib_dir = tmp_path / "repo" / ".mathdesk" / "ontology" / "lib" / "Demo"
    lib_dir.mkdir(parents=True, exist_ok=True)
    (lib_dir / "L1.olean").write_bytes(b"fake1")
    (lib_dir / "L2.olean").write_bytes(b"fake2")

    cfg, db = _make_desk(
        tmp_path,
        ontology_lean_path=[".mathdesk/ontology/lib"],
        ontology_module="Demo.{claim}",
    )
    db.upsert_claim("L1", "l1", "Base lemma", lean_file="L1.lean", lean_decls=["Demo.L1.ok"])
    db.upsert_claim("L2", "l2", "Colliding lemma", lean_file="L2.lean", lean_decls=["Demo.L2.ok"])

    calls: list[list[str]] = []

    def _fake_read_changes(sources, before, **kwargs):
        mods = [s.module for s in sources]
        calls.append(mods)
        if "Demo.L2" in mods:
            raise ModuleCollisionError("Demo.L2", "Demo.L1.dup", "Demo.L1", "import Demo.L2 failed, environment already contains 'Demo.L1.dup' from Demo.L1")
        data = {
            "imports": {"Demo.L1": []},
            "others": [],
            "decls": [],
            "conditional_theorems": [],
            "headlines": [],
            "hypotheses": [],
        }
        return {"key": "k", "modules": {"Demo.L1": {"sha256": "a", "asked": ["Demo.L1.ok"], "imports": []}}, "others": {}, "data": data}, ["Demo.L1"]

    monkeypatch.setattr("mathdesk.ontology.local.read_changes", _fake_read_changes)
    out = scan(cfg, db, full=True)
    assert len(calls) == 2
    assert out["read"] == ["L1"]
    assert any(s["claim"] == "L2" and "collides with Demo.L1" in s["reason"] for s in out["skipped"])
