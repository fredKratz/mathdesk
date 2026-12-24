"""Drive the real `mathdesk mcp` server over stdio, the way an agent client does."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from mathdesk.config import ProjectConfig, load_config
from mathdesk.db import DeskDB
from mathdesk.init_wizard import initialize_project
from mathdesk.vault import create_claim_note

SRC = Path(__file__).resolve().parents[1] / "src"


def _desk(tmp_path: Path) -> tuple[ProjectConfig, DeskDB]:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Demo.lean").write_text("theorem demo_sat : True := by\n  trivial\n", encoding="utf-8")
    initialize_project(
        project_name="Stdio Demo",
        project_slug="stdio-demo",
        repo_root=repo,
        vault_project_dir=tmp_path / "vault" / "Stdio Demo",
        lean_files=["Demo.lean"],
    )
    # Stand-in gate, so this test does not need Lean.
    (repo / "gate.py").write_text("import json; print(json.dumps({'verdict': 'accepted', 'axioms': []}))", encoding="utf-8")
    cfg = load_config(repo)
    cfg.gate_command = f'"{sys.executable}" gate.py'
    cfg.save()
    git = ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    for args in (["init", "-q"], ["add", "Demo.lean", "gate.py"], ["commit", "-q", "-m", "x"]):
        subprocess.run([*git, *args], cwd=repo, check=True)
    return cfg, DeskDB(cfg.db_path)


def _with_client(cfg: ProjectConfig, log: Path, scenario) -> None:
    """Start the server as a subprocess, run `scenario(session)`, and capture its stderr in `log`."""
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from mathdesk.cli import app; app()", "mcp", "--repo", str(cfg.repo_path)],
        env={**os.environ, "PYTHONPATH": str(SRC)},
    )

    async def main() -> None:
        with log.open("w", encoding="utf-8") as errlog, anyio.fail_after(60):
            async with stdio_client(params, errlog=errlog) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    await scenario(session)

    anyio.run(main)


async def _call(session: ClientSession, tool: str, **args: Any) -> dict[str, Any]:
    res = await session.call_tool(tool, args)
    assert not res.is_error, f"{tool}: {res.content[0].text}"
    return json.loads(res.content[0].text)


async def _call_error(session: ClientSession, tool: str, **args: Any) -> str:
    res = await session.call_tool(tool, args)
    assert res.is_error, f"{tool} unexpectedly succeeded"
    return res.content[0].text


def test_author_then_blind_review_over_stdio(tmp_path: Path):
    cfg, db = _desk(tmp_path)
    note = create_claim_note(
        cfg, db, claim_id="C01", slug="demo", title="Demo", lean_file="Demo.lean", lean_decls=["demo_sat"]
    )
    db.create_task(role="author", title="Prove C01", claim_id="C01")
    author = {"model_id": "claude-opus-5-5", "agent_harness": "claude-code", "session_id": "author-1"}
    reviewer = {"model_id": "gpt-5.4", "agent_harness": "codex", "session_id": "reviewer-1"}

    async def scenario(s: ClientSession) -> None:
        reg = await _call(s, "register_agent", **author, pinned_role="author")
        assert reg["model_family"] == "claude"

        boot = await _call(s, "bootstrap", **author, claim_id="C01")
        assert boot["assigned"] and boot["task"]["title"] == "Prove C01"
        lease = boot["lease"]["id"]
        assert (await _call(s, "heartbeat", lease_id=lease))["stop"] is False
        await _call(
            s, "broadcast_intent", session_id="author-1", model_id="claude-opus-5-5", summary="trivial", claim_id="C01"
        )

        submit = {"lease_id": lease, "commit_sha": "HEAD", "summary": "Proved demo_sat"}
        blocked = await _call(s, "submit_author_outcome", **submit)
        assert blocked["submitted"] is False and "Human-Readable Proof" in blocked["error"]
        note.write_text(note.read_text().replace("_Pending proof._", "By `demo_sat`."), encoding="utf-8")
        submitted = await _call(s, "submit_author_outcome", **submit)
        assert submitted["submitted"] is True

        await _call(s, "register_agent", **reviewer, pinned_role="reviewer")
        rboot = await _call(s, "bootstrap", **reviewer, task_id=submitted["review_task_id"])
        rlease = rboot["lease"]["id"]
        early = await _call_error(s, "submit_review_verdict", lease_id=rlease, verdict="pass")
        assert "submit blind reconstruction first" in early
        blind = await _call(
            s, "submit_blind_reconstruction", lease_id=rlease, reconstruction="demo_sat states True, closed by trivial."
        )
        assert blind["unsealed_claim"]["id"] == "C01"
        verdict = await _call(s, "submit_review_verdict", lease_id=rlease, verdict="pass")
        assert Path(verdict["review_note"]).is_file()

    _with_client(cfg, tmp_path / "server.log", scenario)
    assert db.get_claim("C01")["status"] == "gate2_pass"


def test_expected_failures_reach_the_agent_without_a_server_traceback(tmp_path: Path):
    cfg, _ = _desk(tmp_path)
    log = tmp_path / "server.log"

    async def scenario(s: ClientSession) -> None:
        assert "Unknown lease: L-nope" in await _call_error(s, "heartbeat", lease_id="L-nope")
        inactive = await _call_error(s, "submit_blind_reconstruction", lease_id="L-nope", reconstruction="x" * 30)
        assert "L-nope is not active" in inactive

    _with_client(cfg, log, scenario)
    assert "Traceback" not in log.read_text(encoding="utf-8")
