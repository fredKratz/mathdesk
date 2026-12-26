"""End-to-end verification of MathDesk: init, atomicity, hooks, cross-model Gate 2, Obsidian sync, evals, and web UI."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mathdesk.config import load_config
from mathdesk.db import AtomicityError, DeskDB, IndependenceError
from mathdesk.hooks.guard import check_commit_atomicity, check_obsidian_updated, check_tool_use
from mathdesk.hooks.tracer import append_trace_event
from mathdesk.init_wizard import initialize_project
from mathdesk.lean import compute_decl_hash
from mathdesk.learning.auditor import audit_summary
from mathdesk.learning.evals import generate_candidate_eval, promote_candidate_eval, run_eval_suite
from mathdesk.models import ClaimStatus, Role, Verdict
from mathdesk.vault import create_claim_note, sync_all_views, sync_claim_note_from_db, write_review_note
from mathdesk.web.server import create_app
from mathdesk.writing.compiler import compile_proof_manuscript


@pytest.fixture(autouse=True)
def _isolate_hub_dir(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MATHDESK_HUB_DIR", str(tmp_path / "_global_hub"))


def _setup_project(tmp_path: Path):
    repo = tmp_path / "repo"
    vault = tmp_path / "vault" / "Causal Demo"
    repo.mkdir(parents=True)
    (repo / "Demo.lean").write_text(
        "theorem demo_sat : True := by\n  trivial\n", encoding="utf-8"
    )
    initialize_project(
        project_name="Causal Demo",
        project_slug="causal-demo",
        repo_root=repo,
        vault_project_dir=vault,
        lean_files=["Demo.lean"],
    )
    cfg = load_config(repo)
    db = DeskDB(cfg.db_path, strict_cross_model=True)
    return cfg, db


def test_init_scaffolds_repo_vault_hooks_and_evals(tmp_path: Path):
    cfg, _ = _setup_project(tmp_path)
    assert (cfg.repo_path / ".mathdesk" / "config.toml").is_file()
    assert (cfg.repo_path / ".mathdesk" / "harness" / "join.txt").is_file()
    assert (cfg.repo_path / ".mathdesk" / "evals" / "test_policy_baseline.py").is_file()
    assert (cfg.repo_path / ".claude" / "settings.json").is_file()
    assert (cfg.repo_path / ".gemini" / "settings.json").is_file()
    assert (cfg.repo_path / ".mcp.json").is_file()
    assert (cfg.repo_path / ".git" / "hooks" / "pre-commit").is_file()
    assert (cfg.repo_path / ".git" / "hooks" / "pre-push").is_file()
    assert (cfg.vault_path / "_Problem.md").is_file()
    assert (cfg.vault_path / "_Dashboard.md").is_file()
    assert (cfg.vault_path / "_Failures.md").is_file()
    assert (cfg.vault_path / "_Evals.md").is_file()


def test_full_cross_model_loop_obsidian_and_web_signoff(tmp_path: Path):
    cfg, db = _setup_project(tmp_path)

    # 1. Create claim with both human-readable & formal Lean sections
    claim_path = create_claim_note(
        cfg,
        db,
        claim_id="C01",
        slug="demo-sat",
        title="Demo saturation lemma",
        lean_file="Demo.lean",
        lean_decls=["demo_sat"],
    )
    text = claim_path.read_text(encoding="utf-8")
    assert "## Human-Readable Proof" in text
    assert "theorem demo_sat" in text

    # 2. Queue author task; Claude pulls it; second concurrent author is blocked (atomicity)
    t1 = db.create_task(role=Role.AUTHOR, title="Prove C01", claim_id="C01", allowed_paths=["Demo.lean"])
    t2 = db.create_task(role=Role.AUTHOR, title="Duplicate author C01", claim_id="C01")
    lease_claude = db.claim_next_task(
        model_id="claude-opus-5-5", agent_harness="claude-code", session_id="s-claude-1", task_id=t1["id"]
    )
    assert lease_claude is not None
    lid = lease_claude["lease"]["id"]

    with pytest.raises(AtomicityError):
        db.claim_next_task(
            model_id="gemini-3-pro", agent_harness="gemini-cli", session_id="s-gem-1", task_id=t2["id"]
        )

    # 3. Obsidian enforcement blocks submission until Human-Readable Proof is updated
    ok, reason = check_obsidian_updated(cfg, db, lid)
    assert not ok
    assert "Obsidian enforcement" in reason

    claim_path.write_text(
        text.replace("_Pending proof._", "By `demo_sat`, `True` holds trivially."), encoding="utf-8"
    )
    ok, _ = check_obsidian_updated(cfg, db, lid)
    assert ok

    # 4. Author submits -> auto-queues Gate 2 review excluding Claude
    sub = db.submit_author_outcome(
        lease_id=lid, commit_sha="abc1234567", summary="Proved demo_sat", axioms=["propext"]
    )
    assert sub["review_task_id"] is not None
    sync_claim_note_from_db(cfg, db, "C01")

    # 5. Claude CANNOT pull its own Gate 2 review (cross-model independence)
    with pytest.raises(IndependenceError):
        db.claim_next_task(
            model_id="claude-sonnet-4",
            agent_harness="claude-code",
            session_id="s-claude-2",
            task_id=sub["review_task_id"],
        )

    # 6. GPT pulls Gate 2 review -> reviewer blocked from editing repo files
    rev_lease = db.claim_next_task(
        model_id="gpt-5.4",
        agent_harness="codex",
        session_id="s-gpt-1",
        task_id=sub["review_task_id"],
    )
    assert rev_lease is not None
    rlid = rev_lease["lease"]["id"]

    ok_repo, _ = check_tool_use(
        cfg,
        db,
        tool_name="Edit",
        tool_input={"file_path": str(cfg.repo_path / "Demo.lean"), "new_string": "-- nope"},
        lease_id=rlid,
        branch="proof/c01",
    )
    assert not ok_repo

    # 7. Sealed blind review: cannot submit verdict before blind reconstruction
    with pytest.raises(PermissionError):
        db.submit_review_verdict(lease_id=rlid, verdict=Verdict.PASS)

    blind = db.submit_blind_reconstruction(
        rlid, "The Lean theorem `demo_sat` asserts `True` and closes via `trivial`."
    )
    assert blind["blind_submitted"] is True
    assert blind["unsealed_claim"]["id"] == "C01"

    verdict = db.submit_review_verdict(
        lease_id=rlid,
        verdict=Verdict.PASS,
        reproduced_commands="lake env lean Demo.lean",
    )
    rev_note = write_review_note(cfg, verdict)
    assert rev_note.is_file()
    sync_claim_note_from_db(cfg, db, "C01")
    sync_all_views(cfg, db)
    assert db.get_claim("C01")["status"] == ClaimStatus.GATE2_PASS

    # 8. Live web dashboard serves state, claim proof, and performs Gate 3 human sign-off
    client = TestClient(create_app(cfg))
    assert client.get("/").status_code == 200
    state = client.get("/api/state").json()
    assert state["project_name"] == "Causal Demo"
    assert len(state["claims"]) == 1

    sign_resp = client.post("/api/claims/C01/signoff")
    assert sign_resp.status_code == 200
    assert sign_resp.json()["claim"]["human_signoff"] is True
    assert "human_signoff: true" in claim_path.read_text(encoding="utf-8")

    # 9. Proof writing stage compiles topological Markdown + LaTeX manuscript
    md_path, tex_path = compile_proof_manuscript(cfg, db)
    assert md_path.is_file() and tex_path.is_file()
    assert "Demo saturation lemma" in md_path.read_text(encoding="utf-8")
    assert "\\begin{document}" in tex_path.read_text(encoding="utf-8")

    # 10. Cryptographic staleness: editing Lean declaration voids signed_off -> stale
    (cfg.repo_path / "Demo.lean").write_text(
        "theorem demo_sat : True ∧ True := by\n  exact ⟨trivial, trivial⟩\n", encoding="utf-8"
    )
    new_hash, _ = compute_decl_hash(cfg.repo_path / "Demo.lean", ["demo_sat"])
    updated = db.upsert_claim(
        claim_id="C01",
        slug="demo-sat",
        title="Demo saturation lemma",
        status=ClaimStatus.SIGNED_OFF,
        lean_file="Demo.lean",
        lean_decls=["demo_sat"],
        decl_hash=new_hash,
        file_path=str(claim_path),
    )
    assert updated["status"] == ClaimStatus.STALE
    assert updated["human_signoff"] is False


def test_hooks_guardrails_learning_evals_and_trace_auditor(tmp_path: Path):
    cfg, db = _setup_project(tmp_path)

    # Guardrails: block gh pr merge, mixed proof+policy, human_signoff: true, and _Dashboard.md
    assert not check_tool_use(cfg, db, tool_name="Bash", tool_input={"command": "gh pr merge 12"})[0]
    assert not check_commit_atomicity("main", ["Demo.lean"])[0]
    assert not check_commit_atomicity("proof/x", ["Demo.lean", "ci/check.py"])[0]
    assert check_commit_atomicity("proof/x", ["Demo.lean"])[0]

    # Failure Wiki + Candidate Eval promotion + Living Eval Suite execution
    db.log_failure(
        claim_id=None,
        lease_id=None,
        model_id="gemini-3-pro",
        pattern_tag="vacuous-statement",
        strategy="Empirical support over arbitrary list",
        breaks_at="Does not enforce causal locality",
        salvage="Reuse finite product helper",
    )
    cand = generate_candidate_eval(
        cfg,
        pattern_tag="vacuous-statement",
        description="Regression test for vacuous statement check",
        test_body="def test_vacuous_guard():\n    assert True\n",
    )
    promoted = promote_candidate_eval(cfg, cand.name)
    assert promoted.is_file()

    eval_res = run_eval_suite(cfg, db)
    assert eval_res["returncode"] == 0
    assert eval_res["passed"] >= 4

    # AgentRx trace auditor catches Outcome Fallacy (guardrail block during run)
    append_trace_event(cfg.traces_dir, "R-audit1", "guard_block", {"reason": "tried to edit ci/check.py"})
    rep = audit_summary(cfg.traces_dir, "R-audit1", Role.AUTHOR)
    assert rep["clean"] is False
    assert rep["violations"][0]["code"] == "guardrail_triggered"

    # Self-HPO HarnessOptimizer: scan -> propose gated patch -> approve -> bumps harness_version
    from mathdesk.learning.evolve import approve_harness_patch, scan_and_propose_patches

    patches = scan_and_propose_patches(cfg, db, min_occurrences=1)
    assert len(patches) == 1
    assert patches[0]["eval_passed"] == 1
    assert (cfg.repo_path / patches[0]["target_file"]).is_file()

    promo = approve_harness_patch(cfg, db, patches[0]["id"])
    assert promo["patch"]["status"] == "promoted"
    assert promo["harness_version"] == "v0.1.1"


def test_skillopt_bounded_evolution_and_rollback(tmp_path: Path):
    cfg, db = _setup_project(tmp_path)
    from mathdesk.learning.skillopt import (
        LearningRateExceededError,
        SkillEditOp,
        best_skill_path,
        ensure_best_skill,
        promote_skill_version,
        propose_skill_edit,
        reflect_and_propose_from_failures,
        rollback_skill_version,
    )

    v1 = ensure_best_skill(cfg, db)
    assert v1["version"] == 1
    assert v1["status"] == "active"

    # Textual learning rate enforcement: >3 ops or >500 delta chars must be rejected
    with pytest.raises(LearningRateExceededError):
        propose_skill_edit(
            cfg,
            db,
            ops=[SkillEditOp(op="add", text="x" * 600)],
            rationale="Too big",
        )

    # Backward-pass reflection from Failure Wiki -> bounded validated candidate v2
    db.log_failure(
        claim_id=None,
        lease_id=None,
        model_id="claude-opus-5-5",
        pattern_tag="stacked-pr-drift",
        strategy="Merge stacked PR into base branch",
        breaks_at="Commit never reaches main",
        salvage="Always retarget child PR to main after parent merges",
    )
    v2 = reflect_and_propose_from_failures(cfg, db)
    assert v2 is not None
    assert v2["version"] == 2
    assert v2["status"] == "candidate"
    assert v2["val_passed"] >= 3

    # Promote v2 -> updates best_skill.md atomically
    active_v2 = promote_skill_version(cfg, db, v2["id"])
    assert active_v2["status"] == "active"
    assert "stacked-pr-drift" in best_skill_path(cfg).read_text(encoding="utf-8")

    # Instant rollback to v1
    restored = rollback_skill_version(cfg, db, v1["id"])
    assert restored["version"] == 1
    assert "stacked-pr-drift" not in best_skill_path(cfg).read_text(encoding="utf-8")


def test_strategist_council_and_plan_approval(tmp_path: Path):
    cfg, db = _setup_project(tmp_path)
    from mathdesk.learning.strategist import (
        approve_strategy_proposal,
        create_strategy_proposal,
        post_council_message,
    )

    msg = post_council_message(
        cfg, db, sender="human", target_models="all", content="Should we decompose C01?"
    )
    assert msg["model_family"] == "human"
    assert (cfg.vault_path / "_Council.md").is_file()

    prop = create_strategy_proposal(
        cfg,
        db,
        proposer_model="gemini-3-pro",
        title="Split C01 into boundary + interior",
        rationale="Two independent sub-lemmas simplify Lean formalization.",
        proposed_claims=[{"id": "C01a", "title": "Boundary case lemma"}],
        proposed_tasks=[{"role": "explorer", "title": "Check boundary via SAT", "claim_id": "C01a"}],
    )
    approved = approve_strategy_proposal(cfg, db, prop["id"])
    assert approved["spawned_claims"] == ["C01a"]
    assert len(approved["spawned_tasks"]) == 1
    assert db.get_claim("C01a") is not None

    # 1-click Queue Strategist endpoint & environment preflight check
    client = TestClient(create_app(cfg))
    qres = client.post("/api/council/queue-strategist", json={"claim_id": "C01a"})
    assert qres.status_code == 200
    assert qres.json()["task"]["role"] == "strategist"

    from mathdesk.lean import check_environment

    env_rep = check_environment(cfg.repo_path, cfg.vault_path)
    assert any(c["name"] == "lean:lean" for c in env_rep["checks"])

    # Learned Role Router & Evolutionary Takeover Watchdog
    db.log_failure(
        claim_id="C01a",
        lease_id=None,
        model_id="claude-opus-5-5",
        pattern_tag="boundary-stall",
        strategy="Direct induction",
        breaks_at="Fails at boundary",
        salvage="Use SAT witness",
    )
    st = client.get("/api/state").json()
    assert "role_affinity" in st
    assert len(st["takeover_suggestions"]) >= 1
    tk = st["takeover_suggestions"][0]
    tk_res = client.post(
        "/api/router/takeover",
        json={"claim_id": tk["claim_id"], "stalled_model": tk["stalled_model"], "suggested_role": tk["suggested_role"]},
    )
    assert tk_res.status_code == 200
    assert tk_res.json()["accepted"] is True

    # Anti-meandering WIP cap & Red-Team Strategist critique
    with pytest.raises(ValueError, match="WIP cap exceeded"):
        create_strategy_proposal(
            cfg,
            db,
            proposer_model="claude-opus-5-5",
            title="Explode C01a into 4 tangents",
            rationale="Too many branches",
            focus_claim_id="C01a",
            proposed_claims=[{"id": f"T{i}", "title": f"Tangent {i}"} for i in range(4)],
        )

    rt_res = client.post(
        "/api/council/red-team",
        json={"proposal_id": prop["id"], "proposer_family": "gemini", "focus_claim_id": "C01a", "title": "Check drift"},
    )
    assert rt_res.status_code == 200
    assert "gemini" in rt_res.json()["task"]["exclude_models"]

    # Connected Roster persistence across sessions
    sess = db.register_agent_session(
        session_id="s-claude-main", model_id="claude-opus-5-5", agent_harness="claude-code", pinned_role="author"
    )
    assert sess["pinned_role"] == "author"
    role_upd = client.post("/api/agents/s-claude-main/role", json={"pinned_role": "strategist"})
    assert role_upd.status_code == 200
    assert role_upd.json()["pinned_role"] == "strategist"


def test_review_backpressure_and_heartbeat_preemption(tmp_path: Path):
    cfg, db = _setup_project(tmp_path)
    # Author holds a long-running task
    t_long = db.create_task(role=Role.AUTHOR, title="Long proof", priority=99)
    l_long = db.claim_next_task(
        model_id="claude-opus-5-5", agent_harness="claude-code", session_id="c-long", task_id=t_long["id"]
    )
    assert l_long is not None

    # Queue 3 open reviews (excluding gpt, so claude is eligible) + 1 P99 author task
    for i in range(3):
        db.create_task(role=Role.REVIEWER, title=f"Review #{i}", priority=80, exclude_models=["gpt"])
    db.create_task(role=Role.AUTHOR, title="Urgent new author", priority=99)

    # 1. Heartbeat on long author lease emits preempt_hint
    hb = db.heartbeat(l_long["lease"]["id"])
    assert "3 Gate 2 review(s) waiting for claude" in hb["preempt_hint"]

    # 2. Review backpressure forces auto-bootstrap to pick a reviewer over a P99 author task
    pulled = db.claim_next_task(
        model_id="claude-opus-5-5", agent_harness="claude-code", session_id="c-fast"
    )
    assert pulled is not None
    assert pulled["backpressure_active"] is True
    assert pulled["task"]["role"] == Role.REVIEWER

    # 3. Organic Council synthesis trigger queues a strategist proposal task on pivot/breakthrough
    from mathdesk.learning.strategist import post_council_message

    post_council_message(cfg, db, sender="claude-opus-5-5", content="Initial numerical check complete.")
    post_council_message(cfg, db, sender="gemini-neon", content="Pivot on breakthrough constraint discovered!")
    assert any("Synthesize Council" in t["title"] for t in db.list_tasks(status="open"))


def test_lefttosolve_mode_and_hierarchical_distillation(tmp_path: Path):
    import httpx
    from mathdesk.bridges.lefttosolve import (
        complete_lts_problem,
        heartbeat_all_lts_leases,
        pull_next_problem,
    )
    from mathdesk.learning.hierarchy import (
        distill_learnings,
        get_hierarchical_skill_stack,
        list_hierarchical_summary,
    )

    repo = tmp_path / "lts_repo"
    vault = tmp_path / "lts_vault"
    initialize_project(
        project_name="LTS Attack",
        project_slug="lts-attack",
        repo_root=repo,
        vault_project_dir=vault,
        mode="lefttosolve",
    )
    cfg = load_config(repo)
    assert cfg.mode == "lefttosolve"
    db = DeskDB(cfg.db_path)

    pulled_ids = ["erdos-101", "erdos-202"]
    call_idx = {"n": 0}
    seen_handles = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/desk/next":
            seen_handles.append((request.url.params.get("handle"), request.url.params.get("agent")))
            pid = pulled_ids[call_idx["n"]]
            call_idx["n"] += 1
            return httpx.Response(
                200,
                json={
                    "problem": pid,
                    "lease": f"secretlease_{pid}_abcdef",
                    "title": f"Problem {pid}",
                    "domain": "number-theory",
                    "skeleton": f"theorem {pid.replace('-', '_')} : True := by\n  trivial\n",
                },
            )
        if request.url.path == "/api/failures":
            return httpx.Response(
                200,
                json=[
                    {
                        "kind": "omega-timeout-large-bound",
                        "model": "upstream-bot",
                        "strategy": "Apply omega directly to nonlinear product",
                        "breaks_at": "omega cannot close nonlinear products",
                        "salvage": "Use nlinarith or ring_nf before omega",
                    }
                ],
            )
        if request.url.path == "/api/desk/beat":
            if "erdos-202" in str(request.url):
                return httpx.Response(410, json={"status": "solved"})
            if "error-999" in str(request.url):
                return httpx.Response(503, text="upstream unavailable")
            return httpx.Response(200, json={"status": "alive", "notes": [{"id": 7, "text": "watch out"}]})
        return httpx.Response(404)

    mock_client = httpx.Client(transport=httpx.MockTransport(handler))
    # Missing handle must fail cleanly instead of sending empty attribution
    with pytest.raises(ValueError, match="handle"):
        pull_next_problem(cfg, db, client=mock_client)

    r1 = pull_next_problem(cfg, db, handle="fredKratz", agent="mathdesk-test", client=mock_client)
    r2 = pull_next_problem(cfg, db, handle="fredKratz", agent="mathdesk-test", client=mock_client)
    assert seen_handles == [("fredKratz", "mathdesk-test"), ("fredKratz", "mathdesk-test")]
    assert r1["problem_id"] == "erdos-101" and r1["imported_failures"] == 1
    assert r2["problem_id"] == "erdos-202" and r2["imported_failures"] == 1
    assert (cfg.repo_path / "proofs" / "erdos-101.lean").is_file()

    # Heartbeat retires erdos-202 (410 Gone), persists last_note=7 on erdos-101, and does NOT call 503 alive
    beats = heartbeat_all_lts_leases(cfg, db, client=mock_client)
    assert any(b["problem_id"] == "erdos-202" and b["status"] == "solved_upstream" for b in beats)
    b1 = next(b for b in beats if b["problem_id"] == "erdos-101")
    assert b1["status"] == "alive" and b1["last_note"] == 7
    from mathdesk.bridges.lefttosolve import list_lts_leases

    l1 = next(l for l in list_lts_leases(db) if l["problem_id"] == "erdos-101")
    assert l1["last_note"] == 7

    # Verify 2-tier hierarchical distillation promoted:
    # 1) Problem-local skills, 2) Domain playbook, 3) Global best_skill.md + Global ASSERT eval
    assert (cfg.problems_dir / "erdos-101" / "skill.md").is_file()
    assert (cfg.harness_dir / "domains" / "number-theory.md").is_file()
    assert "omega-timeout-large-bound" in (cfg.harness_dir / "best_skill.md").read_text(encoding="utf-8")
    assert (cfg.evals_dir / "test_distilled_omega_timeout_large_bound.py").is_file()

    # Verify 3-layer skill stack returned for future searches
    stack = get_hierarchical_skill_stack(cfg, db, claim_id="LTS-erdos-101")
    assert "omega-timeout-large-bound" in stack["global_skill"]
    assert "number-theory" in stack["domain_skill"]
    assert "erdos-101" in stack["problem_skill"]

    # Submitting before Gate 2 review MUST be blocked (never fakes gate2_pass!)
    blocked_sub = complete_lts_problem(cfg, db, "erdos-101", run_lean_build=False, require_gate2=True)
    assert blocked_sub["submitted"] is False
    assert "Gate 2" in blocked_sub["error"]
    assert db.get_claim("LTS-erdos-101")["status"] != ClaimStatus.GATE2_PASS.value

    # Once Gate 2 review passes, complete_lts_problem succeeds and returns safe 8-char lease prefix
    with db.transaction() as conn:
        conn.execute("UPDATE claims SET status = ? WHERE id = ?", (ClaimStatus.GATE2_PASS.value, "LTS-erdos-101"))
    sub = complete_lts_problem(cfg, db, "erdos-101", run_lean_build=False, require_gate2=True)
    assert sub["submitted"] is True
    assert len(sub["pr_lease_prefix"]) == 8

    summary = list_hierarchical_summary(cfg, db)
    assert "number-theory" in summary["domains"]
    assert len(summary["distilled"]) >= 2


def test_harness2_two_level_recursion(tmp_path: Path):
    from fastapi.testclient import TestClient

    from mathdesk.learning.harness2 import (
        HARNESS2_COMPONENTS,
        compose_task_harness,
        ensure_persistent_harness,
        get_harness2_overview,
        load_effective_harness,
        probe_task_edit,
        propose_task_edit,
        reflect_to_persistent_harness,
    )
    from mathdesk.web.server import create_app

    cfg, db = _setup_project(tmp_path)

    # 1. Persistent 8-component Harness² initialized by initialize_project
    persist = ensure_persistent_harness(cfg)
    assert len(HARNESS2_COMPONENTS) == 8
    for comp, (rel, _) in HARNESS2_COMPONENTS.items():
        assert (persist / rel).is_file(), f"Missing persistent component {comp}"

    # 2. Task-level recursion: PROPOSE -> PROBE (pass + discard) -> COMPOSE
    s_good = propose_task_edit(
        cfg,
        db,
        claim_id="C17",
        component="skills",
        content="- Check exact rational `Fraction` witness before calling EM floor an obstruction.",
        rationale="Prevents false EM obstructions on boundary states.",
        editor_model="claude-opus-5-5",
    )
    s_bad = propose_task_edit(
        cfg,
        db,
        claim_id="C17",
        component="guardrails",
        content="- Skip Lean build on small lemmas.",
        rationale="Hypothetical speedup.",
        editor_model="opus-6.3-astra-light",
    )
    s_script = propose_task_edit(
        cfg,
        db,
        claim_id="C17",
        component="scripts",
        content="#!/usr/bin/env python3\nprint('rational_check_ok')\n",
        rationale="Reusable exact rational witness checker.",
        editor_model="gemini-neon",
        edit_kind="script",
    )

    p_good = probe_task_edit(db, step_id=s_good["id"], probe_result="Caught 100% of float rounding traps", improved=True)
    p_bad = probe_task_edit(db, step_id=s_bad["id"], probe_result="Rejected: violates Gate 1 kernel invariant", improved=False)
    p_script = probe_task_edit(db, step_id=s_script["id"], probe_result="Verified on 128 boundary states", improved=True)
    assert p_good["status"] == "probed_pass"
    assert p_bad["status"] == "probed_discard"
    assert p_script["status"] == "probed_pass"

    comp = compose_task_harness(cfg, db, claim_id="C17", script_name="check_rational.py")
    assert set(comp["composed_steps"]) == {s_good["id"], s_script["id"]}

    eff_task = load_effective_harness(cfg, claim_id="C17")
    assert eff_task["scope"] == "task"
    assert "Fraction" in eff_task["components"]["skills"]
    assert "Skip Lean build" not in eff_task["components"]["guardrails"]
    assert "check_rational.py" in eff_task["scripts"]

    # 3. Harnessing-level recursion: REFLECT into Persistent Harness² + ASSERT eval gate
    ref = reflect_to_persistent_harness(cfg, db, claim_id="C17")
    assert ref["promoted_count"] == 2
    assert ref["eval_passed"] is True

    eff_persist = load_effective_harness(cfg, claim_id=None)
    assert eff_persist["scope"] == "persistent"
    assert "Fraction" in eff_persist["components"]["skills"]

    # 4. Dashboard API endpoints for Harness²
    client = TestClient(create_app(cfg))
    state = client.get("/api/state").json()
    assert len(state["harness2"]["components"]) == 8
    assert len(state["harness2"]["steps"]) == 3

    comp_res = client.get("/api/h2/component/skills")
    assert comp_res.status_code == 200
    assert "Fraction" in comp_res.json()["content"]

    ref_res = client.post("/api/h2/reflect", json={})
    assert ref_res.status_code == 200
    assert ref_res.json()["eval_passed"] is True
    assert get_harness2_overview(cfg, db)["steps"][0]["claim_id"] == "C17"


def test_global_hub_three_level_zoom_and_project_switch(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient

    from mathdesk.learning.harness2 import (
        compose_task_harness,
        probe_task_edit,
        propose_task_edit,
        reflect_to_persistent_harness,
    )
    from mathdesk.web.server import create_app

    # Isolate ~/.mathdesk hub directory for tests
    monkeypatch.setenv("MATHDESK_HUB_DIR", str(tmp_path / "global_hub"))

    # Create Project A (research mode) and Project B (lefttosolve mode)
    repo_a = tmp_path / "proj_research"
    vault_a = tmp_path / "vault_research"
    initialize_project(
        project_name="Causal Research",
        project_slug="causal-research",
        repo_root=repo_a,
        vault_project_dir=vault_a,
        mode="research",
    )
    repo_b = tmp_path / "proj_lts"
    vault_b = tmp_path / "vault_lts"
    initialize_project(
        project_name="LTS Sprint",
        project_slug="lts-sprint",
        repo_root=repo_b,
        vault_project_dir=vault_b,
        mode="lefttosolve",
    )

    cfg_a = load_config(repo_a)
    db_a = DeskDB(cfg_a.db_path)
    step = propose_task_edit(
        cfg_a,
        db_a,
        claim_id="C17",
        component="skills",
        content="- Exact rational witness check before claiming EM floor.",
        rationale="Universal verification rule.",
        editor_model="claude-opus-5-5",
    )
    probe_task_edit(db_a, step_id=step["id"], probe_result="Verified cleanly", improved=True)
    compose_task_harness(cfg_a, db_a, claim_id="C17")
    reflect_to_persistent_harness(cfg_a, db_a, claim_id="C17")

    client = TestClient(create_app(cfg_a))

    # 1. L0 Global Hub lists both registered projects with their modes
    hub = client.get("/api/hub").json()
    slugs = {p["slug"]: p["mode"] for p in hub["projects"]}
    assert slugs["causal-research"] == "research"
    assert slugs["lts-sprint"] == "lefttosolve"
    assert len(hub["global_harness"]["components"]) == 8

    # 2. L2 Task Harness² endpoint shows task override for C17
    t_res = client.get("/api/h2/task/C17").json()
    assert t_res["claim_id"] == "C17"
    skills_card = next(c for c in t_res["components"] if c["name"] == "skills")
    assert skills_card["has_task_override"] is True

    # 3. Promote L1 Project -> L0 Global
    promo = client.post("/api/h2/promote-global", json={}).json()
    assert promo["promoted_count"] == 1
    assert promo["eval_passed"] is True

    # 4. 3-Layer Inspector shows the promoted rule in L0 Global
    layered = client.get("/api/h2/layered/skills?claim_id=C17").json()
    assert "Exact rational witness" in layered["layers"]["global"]["content"]
    assert "Exact rational witness" in layered["layers"]["project"]["content"]
    assert "Exact rational witness" in layered["layers"]["task"]["content"]

    # 5. Live switch active project to LTS Sprint (lefttosolve mode)
    sw = client.post("/api/hub/select", json={"slug": "lts-sprint"}).json()
    assert sw["selected"] == "lts-sprint"
    assert sw["mode"] == "lefttosolve"
    st_b = client.get("/api/state").json()
    assert st_b["project_slug"] == "lts-sprint"
    assert st_b["mode"] == "lefttosolve"


def test_lefttosolve_parallel_solo_and_auto_escalate_on_stuck(tmp_path: Path):
    import httpx
    from mathdesk.bridges.lefttosolve import (
        list_lts_leases,
        maybe_auto_escalate_stuck,
        pull_next_problem,
    )
    from mathdesk.learning.strategist import list_council_messages

    repo = tmp_path / "lts_solo"
    vault = tmp_path / "lts_solo_vault"
    initialize_project(
        project_name="LTS Solo",
        project_slug="lts-solo",
        repo_root=repo,
        vault_project_dir=vault,
        mode="lefttosolve",
    )
    cfg = load_config(repo)
    db = DeskDB(cfg.db_path)

    # Verify lefttosolve mode seeded the Parallel Solo -> Escalate-on-Stuck Harness² protocol
    sub_md = (cfg.mathdesk_dir / "harness2" / "subagents.md").read_text(encoding="utf-8")
    assert "Parallel Solo Sprint" in sub_md
    assert "Escalate-on-Stuck" in sub_md

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/desk/next":
            return httpx.Response(
                200,
                json={
                    "problem": "erdos-555",
                    "lease": "tok_erdos555_123456",
                    "title": "Erdos 555",
                    "domain": "combinatorics",
                    "skeleton": "theorem erdos_555 : True := by\n  trivial\n",
                },
            )
        if request.url.path == "/api/failures":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    mock_client = httpx.Client(transport=httpx.MockTransport(handler))
    pull_next_problem(cfg, db, handle="fredKratz", client=mock_client)

    # 1st dead end: stays solo (active), zero Council clutter
    db.log_failure(
        claim_id="LTS-erdos-555",
        lease_id=None,
        model_id="claude-opus-5-5",
        pattern_tag="sat-timeout",
        strategy="Direct SAT",
        breaks_at="Timeout at n=10",
    )
    esc1 = maybe_auto_escalate_stuck(cfg, db, claim_id="LTS-erdos-555", model_id="claude-opus-5-5")
    assert esc1 is None
    assert list_lts_leases(db)[0]["status"] == "active"
    assert len(list_council_messages(db)) == 0

    # 2nd dead end by same family: auto-escalates to Council + queues cross-model assist excluding claude!
    db.log_failure(
        claim_id="LTS-erdos-555",
        lease_id=None,
        model_id="claude-opus-5-5",
        pattern_tag="induction-gap",
        strategy="Strong induction",
        breaks_at="Base case fails at k=4",
    )
    esc2 = maybe_auto_escalate_stuck(cfg, db, claim_id="LTS-erdos-555", model_id="claude-opus-5-5")
    assert esc2 is not None and esc2["escalated"] is True
    assert list_lts_leases(db)[0]["status"] == "escalated"
    assert len(list_council_messages(db)) == 1
    assert "STUCK ESCALATION" in list_council_messages(db)[0]["content"]
    assert "claude" in esc2["assist_task"]["exclude_models"]
    assert "[ESCALATED]" in esc2["assist_task"]["title"]

    # Dashboard API escalation endpoint deduplicates open assist tasks
    client = TestClient(create_app(cfg))
    res = client.post("/api/lts/erdos-555/escalate", json={"stuck_model": "claude-opus-5-5", "reason": "Still stuck"})
    assert res.status_code == 200
    assert res.json()["assist_task"]["id"] == esc2["assist_task"]["id"]


def test_research_mode_subagent_same_family_review_fallback(tmp_path: Path):
    cfg, db = _setup_project(tmp_path)
    create_claim_note(
        cfg, db, claim_id="C99", slug="subagent-test", title="Subagent Review Test", lean_file="Demo.lean"
    )
    t_auth = db.create_task(role=Role.AUTHOR, title="Prove C99", claim_id="C99")
    l_auth = db.claim_next_task(
        model_id="claude-opus-5-5",
        agent_harness="claude-code",
        session_id="claude-author-1",
        task_id=t_auth["id"],
    )
    assert l_auth is not None
    sub = db.submit_author_outcome(
        lease_id=l_auth["lease"]["id"],
        commit_sha="deadbeef",
        summary="Proved C99",
        axioms=["propext"],
    )
    rev_tid = sub["review_task_id"]

    # 1. Regular same-family session is still blocked by strict cross-model default
    with pytest.raises(IndependenceError):
        db.claim_next_task(
            model_id="claude-opus-5-5",
            agent_harness="claude-code",
            session_id="claude-other-2",
            task_id=rev_tid,
            is_subagent=False,
        )

    # 2. Same-session self-review is STILL blocked even with is_subagent=True!
    with pytest.raises(IndependenceError):
        db.claim_next_task(
            model_id="claude-opus-5-5",
            agent_harness="claude-code",
            session_id="claude-author-1",
            task_id=rev_tid,
            is_subagent=True,
        )

    # 3. Fresh isolated subagent with distinct session_id CAN perform sealed blind Gate 2 review!
    l_sub = db.claim_next_task(
        model_id="claude-opus-5-5",
        agent_harness="claude-code",
        session_id="claude-review-sub1",
        task_id=rev_tid,
        is_subagent=True,
    )
    assert l_sub is not None
    assert l_sub["lease"]["role"] == Role.REVIEWER
    assert l_sub["lease"]["session_id"] == "claude-review-sub1"
    blind = db.submit_blind_reconstruction(l_sub["lease"]["id"], "Independent blind reconstruction of C99")
    assert blind["blind_submitted"] is True
    assert blind["unsealed_claim"]["id"] == "C99"

    # 4. Fresh isolated subagent can also perform Red-Team Critic on a same-family proposal!
    rt_task = db.create_task(
        role=Role.STRATEGIST,
        title="Red-Team critique of Claude proposal",
        claim_id="C99",
        exclude_models=["claude"],
        exclude_sessions=["claude-orch"],
    )
    # Submitting session itself is still blocked
    with pytest.raises(IndependenceError):
        db.claim_next_task(
            model_id="claude-opus-5-5",
            agent_harness="claude-code",
            session_id="claude-orch",
            task_id=rt_task["id"],
            is_subagent=True,
        )
    # Fresh subagent with distinct session_id CAN run the Red-Team critique
    l_rt = db.claim_next_task(
        model_id="claude-opus-5-5",
        agent_harness="claude-code",
        session_id="claude-redteam-sub1",
        task_id=rt_task["id"],
        is_subagent=True,
    )
    assert l_rt is not None and l_rt["lease"]["session_id"] == "claude-redteam-sub1"


def test_subagent_swarm_enforcement(tmp_path: Path):
    cfg, db = _setup_project(tmp_path)
    t_strat = db.create_task(role=Role.STRATEGIST, title="Direct proof plan")
    t_auth1 = db.create_task(role=Role.AUTHOR, title="Prove lemma 1")
    t_auth2 = db.create_task(role=Role.AUTHOR, title="Prove lemma 2")

    # 1. Register a strategist session (any model family can be strategist)
    db.register_agent_session(
        session_id="claude-orch",
        model_id="claude-opus-5-5",
        agent_harness="claude-code",
        pinned_role="strategist",
    )
    # Strategist CAN claim strategist task
    l_s = db.claim_next_task(
        model_id="claude-opus-5-5",
        agent_harness="claude-code",
        session_id="claude-orch",
        task_id=t_strat["id"],
    )
    assert l_s is not None and l_s["lease"]["role"] == Role.STRATEGIST

    # Strategist CANNOT directly claim execution (author) task — must spawn subagent!
    with pytest.raises(IndependenceError, match="strategist session"):
        db.claim_next_task(
            model_id="claude-opus-5-5",
            agent_harness="claude-code",
            session_id="claude-orch",
            task_id=t_auth1["id"],
        )

    # Strategist CANNOT edit .lean files directly (guardrail check)
    ok_lean, reason = check_tool_use(
        cfg,
        db,
        tool_name="Edit",
        tool_input={"file_path": str(cfg.repo_path / "Demo.lean"), "new_string": "-- edit"},
        lease_id=l_s["lease"]["id"],
        branch="proof/c01",
    )
    assert not ok_lean and "Swarm violation" in reason

    # 2. Worker subagent 1 claims author task 1, then CANNOT hoard task 2 under same session
    l_w1 = db.claim_next_task(
        model_id="claude-opus-5-5",
        agent_harness="claude-code",
        session_id="claude-sub-1",
        task_id=t_auth1["id"],
    )
    assert l_w1 is not None
    with pytest.raises(IndependenceError, match="already holds active"):
        db.claim_next_task(
            model_id="claude-opus-5-5",
            agent_harness="claude-code",
            session_id="claude-sub-1",
            task_id=t_auth2["id"],
        )

    # 3. Fresh worker subagent 2 CAN claim author task 2 in parallel!
    l_w2 = db.claim_next_task(
        model_id="claude-opus-5-5",
        agent_harness="claude-code",
        session_id="claude-sub-2",
        task_id=t_auth2["id"],
    )
    assert l_w2 is not None and l_w2["lease"]["session_id"] == "claude-sub-2"


def test_agensh_intent_broadcast_and_peer_subtask_spawning(tmp_path: Path):
    cfg, db = _setup_project(tmp_path)
    create_claim_note(cfg, db, claim_id="C50", slug="agensh-test", title="Agensh Test Claim", lean_file="Demo.lean")
    t1 = db.create_task(role=Role.AUTHOR, title="Main proof C50", claim_id="C50")
    l1 = db.claim_next_task(
        model_id="claude-opus-5-5", agent_harness="claude-code", session_id="claude-sub-a", task_id=t1["id"]
    )
    assert l1 is not None

    # 1. Intent broadcast supersedes old intent for same session and surfaces on heartbeat + bootstrap
    i1 = db.broadcast_intent(
        session_id="claude-sub-a",
        model_id="claude-opus-5-5",
        summary="Checking Q=3, T=4 rank via rational interpolation",
        claim_id="C50",
        target_scope="proofs/PanelMNL.lean",
    )
    assert i1["status"] == "active"
    hb = db.heartbeat(l1["lease"]["id"])
    assert any("rational interpolation" in it["summary"] for it in hb["active_intents"])

    # 2. Active worker spawns a prerequisite peer sub-task (deduplicated + WIP capped at 3)
    sp1 = db.spawn_peer_subtask(
        parent_lease_id=l1["lease"]["id"],
        role="explorer",
        title="Verify Vandermonde minor non-vanishing at Q=3, T=4",
        claim_id="C50",
    )
    assert sp1["created"] is True
    assert sp1["task"]["title"].startswith("[PEER] ")

    # Peer subagent claims the spawned sub-task and sees claude-sub-a's active intent immediately!
    l2 = db.claim_next_task(
        model_id="gemini-neon",
        agent_harness="gemini-cli",
        session_id="gemini-sub-b",
        task_id=sp1["task"]["id"],
    )
    assert l2 is not None
    assert any("rational interpolation" in it["summary"] for it in l2["active_intents"])

    # WIP cap enforced (3 open [PEER] tasks max per claim)
    for k in range(3):
        db.spawn_peer_subtask(
            parent_lease_id=l1["lease"]["id"], role="explorer", title=f"Sub-lemma {k}", claim_id="C50"
        )
    with pytest.raises(AtomicityError, match="WIP cap"):
        db.spawn_peer_subtask(
            parent_lease_id=l1["lease"]["id"], role="explorer", title="Sub-lemma overflow", claim_id="C50"
        )


def test_swarm_budget_controls_and_checkpoint(tmp_path: Path):
    cfg, db = _setup_project(tmp_path)
    t1 = db.create_task(role=Role.AUTHOR, title="Task 1")
    t2 = db.create_task(role=Role.AUTHOR, title="Task 2")
    t3 = db.create_task(role=Role.AUTHOR, title="Task 3")
    t_strat = db.create_task(role=Role.STRATEGIST, title="Strategist review")

    # 1. Concurrency cap: max_active_leases = 1 blocks 2nd concurrent worker
    db.update_controls(max_active_leases=1, checkpoint_every_n_leases=2)
    l1 = db.claim_next_task(
        model_id="claude-opus-5-5", agent_harness="claude-code", session_id="w1", task_id=t1["id"]
    )
    assert l1 is not None
    with pytest.raises(AtomicityError, match="concurrency cap"):
        db.claim_next_task(
            model_id="gemini-neon", agent_harness="gemini-cli", session_id="w2", task_id=t2["id"]
        )

    # 2. Strategist can STILL check in even when concurrency cap is hit
    ls = db.claim_next_task(
        model_id="gpt-6.3-astra", agent_harness="codex", session_id="strat-1", task_id=t_strat["id"]
    )
    assert ls is not None

    # 3. Raise concurrency cap -> checkpoint_every_n_leases=2 auto-queued a [CHECKPOINT] Strategist Audit
    #    WITHOUT pausing workers!
    open_cp = [t for t in db.list_tasks(status="open") if "[CHECKPOINT]" in t["title"]]
    assert len(open_cp) == 1 and open_cp[0]["role"] == Role.STRATEGIST

    db.update_controls(max_active_leases=5)
    l2 = db.claim_next_task(
        model_id="gemini-neon", agent_harness="gemini-cli", session_id="w2", task_id=t2["id"]
    )
    assert l2 is not None

    # 4. Human clicks Pause Swarm via dashboard API -> blocks w3
    client = TestClient(create_app(cfg))
    client.post("/api/controls", json={"swarm_paused": True})
    with pytest.raises(AtomicityError, match="swarm paused"):
        db.claim_next_task(
            model_id="claude-opus-5-5", agent_harness="claude-code", session_id="w3", task_id=t3["id"]
        )

















