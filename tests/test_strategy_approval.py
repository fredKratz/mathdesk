"""Agents may approve each other's strategy proposals, and the desk records who did."""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient
from test_ontology import ME, _cli, desk  # noqa: F401
from typer.testing import CliRunner

from mathdesk.cli import app
from mathdesk.db import DeskDB
from mathdesk.hooks.guard import check_tool_use
from mathdesk.learning.strategist import approve_strategy_proposal, list_strategy_proposals, reject_strategy_proposal
from mathdesk.web.server import create_app


@pytest.fixture
def proposed(desk):  # noqa: F811
    cfg, db = desk
    for s in ("planner", "critic"):
        db.register_agent_session(**ME, session_id=s)
    prop = _cli(
        cfg, "council", "propose", "--model", ME["model_id"], "--session", "planner", "--title", "Split C1",
        "--rationale", "smaller", "--claim", "C1", "--claims-json", '[{"id": "C1a", "title": "Edge case"}]',
        "--tasks-json", '[{"role": "author", "title": "Prove C1a", "claim_id": "C1a"}]', "--no-auto-approve",
    )  # fmt: skip
    return cfg, db, prop["id"]


def test_another_agent_can_approve_and_is_recorded(proposed):
    cfg, db, pid = proposed
    out = _cli(cfg, "council", "approve", pid, "--session", "critic")
    assert out["spawned_claims"] == ["C1a"] and len(out["spawned_tasks"]) == 1
    assert list_strategy_proposals(db)[0]["approved_by"] == "claude-opus-5-6 (critic)"
    assert "claude-opus-5-6 (critic)" in (cfg.vault_path / "_Council.md").read_text()


def test_the_proposer_can_approve_its_own_proposal(proposed):
    cfg, db, pid = proposed
    out = _cli(cfg, "council", "approve", pid, "--session", "planner")
    assert out["spawned_claims"] == ["C1a"] and len(out["spawned_tasks"]) == 1
    assert list_strategy_proposals(db)[0]["approved_by"] == "claude-opus-5-6 (planner)"
    assert "claude-opus-5-6 (planner)" in (cfg.vault_path / "_Council.md").read_text()


def test_unregistered_agents_cannot_approve(proposed):
    cfg, db, pid = proposed
    res = CliRunner().invoke(app, ["council", "approve", pid, "--session", "nobody", "--repo", str(cfg.repo_path)])
    assert res.exit_code == 1 and "Unknown agent session" in " ".join(res.output.split())
    assert db.get_claim("C1a") is None and list_strategy_proposals(db)[0]["status"] == "proposed"


def test_only_the_human_can_revive_a_rejected_proposal(proposed):
    cfg, db, pid = proposed
    reject_strategy_proposal(cfg, db, pid)
    with pytest.raises(PermissionError, match="was rejected"):
        approve_strategy_proposal(cfg, db, pid, session_id="critic")
    assert TestClient(create_app(cfg)).post(f"/api/council/proposals/{pid}/approve").json()["approved_by"] == "human"


@pytest.mark.parametrize(
    "command, allowed",
    [
        ("mathdesk council approve SP-1 --session critic", True),
        ("mathdesk council approve SP-1", False),
        ("mathdesk council approve SP-1; mathdesk bootstrap --session critic", False),
        ("mathdesk signoff C1 --session critic", False),
        ("mathdesk ontology approve G1 --session critic", False),
    ],
)
def test_the_hook_lets_agents_approve_strategy_only_under_their_own_session(desk, command, allowed):  # noqa: F811
    cfg, db = desk
    assert check_tool_use(cfg, db, tool_name="Bash", tool_input={"command": command})[0] is allowed


def test_older_desks_gain_the_new_columns(proposed):
    cfg, _, pid = proposed
    with sqlite3.connect(cfg.db_path) as conn:
        for col in ("proposer_session", "approved_by", "approved_at"):
            conn.execute(f"ALTER TABLE strategy_proposals DROP COLUMN {col}")
    db = DeskDB(cfg.db_path)
    assert approve_strategy_proposal(cfg, db, pid, session_id="critic")["approved_by"] == "claude-opus-5-6 (critic)"


def test_propose_strategy_auto_approves_autonomously_by_default(desk):  # noqa: F811
    cfg, db = desk
    db.register_agent_session(**ME, session_id="auto-planner")
    prop = _cli(
        cfg, "council", "propose", "--model", ME["model_id"], "--session", "auto-planner", "--title", "Autonomous C2",
        "--rationale", "unblock", "--claim", "C1", "--claims-json", '[{"id": "C2a", "title": "Auto lemma"}]',
        "--tasks-json", '[{"role": "author", "title": "Prove C2a", "claim_id": "C2a"}]',
    )  # fmt: skip
    assert prop["status"] == "approved"
    assert prop["auto_approved"] is True
    assert prop["approved_by"] == "claude-opus-5-6 (auto-planner)"
    assert prop["spawned_claims"] == ["C2a"]
    assert db.get_claim("C2a") is not None
