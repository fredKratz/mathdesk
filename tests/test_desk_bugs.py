"""Regression tests for bugs found while running a live desk."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from mathdesk.cli import app
from mathdesk.config import ProjectConfig, load_config
from mathdesk.db import DeskDB, IndependenceError
from mathdesk.hooks.tracer import append_trace_event
from mathdesk.init_wizard import initialize_project
from mathdesk.learning.auditor import audit_summary
from mathdesk.learning.strategist import (
    approve_strategy_proposal,
    create_strategy_proposal,
    list_strategy_proposals,
)
from mathdesk.vault import create_claim_note, sync_claim_note_from_db


@pytest.fixture
def desk(tmp_path: Path) -> tuple[ProjectConfig, DeskDB]:
    repo = tmp_path / "repo"
    repo.mkdir()
    initialize_project(
        project_name="Bugs", project_slug="bugs", repo_root=repo, vault_project_dir=tmp_path / "vault" / "Bugs"
    )
    cfg = load_config(repo)
    return cfg, DeskDB(cfg.db_path)


def test_claim_note_sync_keeps_backslashes_in_lean_source(desk):
    cfg, db = desk
    source = "theorem diff (A B : Set Nat) : A \\ B = A \\ B := by\n  rfl -- \\sum \\1\n"
    (cfg.repo_path / "Diff.lean").write_text(source, encoding="utf-8")
    note = create_claim_note(cfg, db, claim_id="C1", slug="diff", title="Diff", lean_file="Diff.lean")

    sync_claim_note_from_db(cfg, db, "C1")

    text = note.read_text(encoding="utf-8")
    assert "A \\ B = A \\ B" in text
    assert "-- \\sum \\1" in text


def test_proposal_with_unknown_focus_claim_is_refused_before_saving(desk):
    cfg, db = desk
    with pytest.raises(ValueError, match="Unknown focus claim: NOPE"):
        create_strategy_proposal(
            cfg, db, proposer_model="claude-opus-5-5", title="t", rationale="r", focus_claim_id="NOPE"
        )
    assert list_strategy_proposals(db) == []


def test_proposal_may_focus_on_a_claim_it_proposes(desk):
    cfg, db = desk
    prop = create_strategy_proposal(
        cfg,
        db,
        proposer_model="claude-opus-5-5",
        title="New lane",
        rationale="r",
        focus_claim_id="NEW",
        proposed_claims=[{"id": "NEW", "title": "New claim"}],
        proposed_tasks=[{"role": "author", "title": "Prove NEW"}],
    )
    critique = [t for t in db.list_tasks() if prop["id"] in t["title"]]
    assert [t["claim_id"] for t in critique] == [None]

    approve_strategy_proposal(cfg, db, prop["id"])
    assert [t["claim_id"] for t in db.list_tasks() if t["title"] == "Prove NEW"] == ["NEW"]


def test_task_add_for_unknown_claim_says_to_add_the_claim_first(desk):
    cfg, db = desk
    res = CliRunner().invoke(
        app, ["task", "add", "author", "Prove it", "--claim", "NOPE", "--repo", str(cfg.repo_path)]
    )
    assert res.exit_code == 1
    assert "Unknown claim: NOPE" in res.output and "claim add" in res.output
    assert db.list_tasks() == []


def test_bootstrap_claim_filter_skips_older_tasks_on_other_claims(desk):
    cfg, db = desk
    for cid in ("C1", "C2"):
        create_claim_note(cfg, db, claim_id=cid, slug=cid.lower(), title=cid)
        db.create_task(role="explorer", title=f"Explore {cid}", claim_id=cid)
    res = db.claim_next_task(model_id="claude-opus-5-5", agent_harness="cli", session_id="s1", claim_id="C2")
    assert res["task"]["title"] == "Explore C2"


def test_bootstrap_task_leases_exactly_that_task(desk):
    cfg, db = desk
    create_claim_note(cfg, db, claim_id="C1", slug="c1", title="C1")
    db.create_task(role="explorer", title="Older", claim_id="C1")
    wanted = db.create_task(role="explorer", title="Newer", claim_id="C1")
    res = CliRunner().invoke(
        app,
        ["bootstrap", "--model", "claude-opus-5-5", "--session", "s1", "--task", wanted["id"], "--repo", str(cfg.repo_path)],
    )
    assert res.exit_code == 0, res.output
    assert [lease["task_id"] for lease in db.get_active_leases()] == [wanted["id"]]


def _reviewer_codes(cfg: ProjectConfig, run_id: str, *commands: str) -> set[str]:
    append_trace_event(cfg.traces_dir, run_id, "blind_submitted", {})
    for command in commands:
        append_trace_event(cfg.traces_dir, run_id, "tool_use", {"command": command})
    return {v["code"] for v in audit_summary(cfg.traces_dir, run_id, "reviewer")["violations"]}


@pytest.mark.parametrize("command", ["./local-verify/local-verify.sh L1", "sh lemma-check.sh L1", "mathdesk verify"])
def test_auditor_accepts_local_gate_scripts_as_reproduction(desk, command):
    assert _reviewer_codes(desk[0], "R-1", command) == set()


def test_auditor_still_flags_a_reviewer_who_reproduced_nothing(desk):
    assert _reviewer_codes(desk[0], "R-1", "git log") == {"no_local_reproduction"}


def test_auditor_says_when_tool_use_was_never_recorded(desk):
    assert _reviewer_codes(desk[0], "R-1") == {"no_tool_telemetry"}


@pytest.mark.parametrize("command", ["gh pr merge 12", "git push --force origin x", "mathdesk signoff C1"])
def test_pre_tool_hook_blocks_with_exit_code_2_and_a_reason(desk, command):
    # Claude Code only treats exit code 2 as "blocked"; any other failure lets the tool run.
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    res = CliRunner().invoke(app, ["hook", "pre-tool", "--repo", str(desk[0].repo_path)], input=payload)
    assert res.exit_code == 2
    assert "MathDesk Guard Blocked" in res.stderr


def test_on_stop_hook_blocks_while_a_lease_is_open(desk, monkeypatch):
    cfg, db = desk
    db.create_task(role="explorer", title="Explore")
    lease = db.claim_next_task(model_id="claude-opus-5-5", agent_harness="cli", session_id="s1")["lease"]
    monkeypatch.setenv("MATHDESK_LEASE_ID", lease["id"])
    res = CliRunner().invoke(app, ["hook", "on-stop", "--repo", str(cfg.repo_path)])
    assert res.exit_code == 2
    assert lease["id"] in res.stderr


def test_cli_json_output_preserves_long_text_and_brackets(desk):
    summary = "Try the long route through the auxiliary lemma first, then close every remaining goal using [simp] and cases"
    args = ["intent", summary, "--model", "claude-opus-5-5", "--session", "s1", "--repo", str(desk[0].repo_path)]
    res = CliRunner().invoke(app, args)
    assert json.loads(res.stdout)["summary"] == summary


def test_council_shows_the_newest_messages_in_order(tmp_path):
    from mathdesk.learning.strategist import list_council_messages, post_council_message

    repo = tmp_path / "repo"
    repo.mkdir()
    initialize_project(project_name="C", project_slug="c", repo_root=repo, vault_project_dir=tmp_path / "v" / "C")
    cfg = load_config(repo)
    db = DeskDB(cfg.db_path)
    with db.transaction() as conn:
        conn.execute("DELETE FROM council_messages")
    for i in range(55):
        post_council_message(cfg, db, sender="human", content=f"message {i}")
    assert [m["content"] for m in list_council_messages(db)] == [f"message {i}" for i in range(5, 55)]


def test_the_same_model_may_review_from_another_session_but_not_its_own(desk):
    cfg, db = desk
    assert cfg.strict_cross_model_review is False
    db = DeskDB(cfg.db_path, strict_cross_model=cfg.strict_cross_model_review)
    create_claim_note(cfg, db, claim_id="S1", slug="s", title="S")
    db.create_task(role="author", title="Prove", claim_id="S1")
    who = {"model_id": "claude-opus-5-6", "agent_harness": "claude-code"}
    lease = db.claim_next_task(**who, session_id="author", claim_id="S1")["lease"]["id"]
    review = db.submit_author_outcome(lease_id=lease, commit_sha="abc", summary="s", gate1_passed=None)["review_task_id"]
    with pytest.raises(IndependenceError):
        db.claim_next_task(**who, session_id="author", task_id=review)
    assert db.claim_next_task(**who, session_id="fresh", task_id=review)["lease"]["role"] == "reviewer"
