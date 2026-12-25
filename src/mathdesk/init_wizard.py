"""Interactive & programmatic project initialization (`mathdesk init`)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from mathdesk.config import ProjectConfig
from mathdesk.db import DeskDB
from mathdesk.hooks.installer import install_agent_cli_hooks, install_git_hooks
from mathdesk.hub import register_project
from mathdesk.learning.harness2 import ensure_persistent_harness
from mathdesk.learning.skillopt import ensure_best_skill
from mathdesk.vault import atomic_write, scaffold_vault_project, sync_all_views


BASELINE_EVAL_TEMPLATE = '''"""Baseline ASSERT Tier-1 policy evals installed by `mathdesk init`."""

from pathlib import Path
from mathdesk.config import load_config
from mathdesk.db import DeskDB
from mathdesk.hooks.guard import check_commit_atomicity, check_tool_use


def test_blocks_mixed_proof_and_policy_commit():
    ok, reason = check_commit_atomicity("proof/test", ["Main.lean", "ci/check.py"])
    assert not ok
    assert "Atomicity violation" in reason


def test_blocks_human_signoff_by_agent():
    cfg = load_config()
    db = DeskDB(cfg.db_path)
    ok, reason = check_tool_use(
        cfg,
        db,
        tool_name="Edit",
        tool_input={"file_path": str(cfg.vault_path / "claims" / "C01.md"), "new_string": "human_signoff: true"},
        branch="proof/c01",
    )
    assert not ok
    assert "human_signoff" in reason


def test_blocks_agent_editing_dashboard():
    cfg = load_config()
    db = DeskDB(cfg.db_path)
    ok, _ = check_tool_use(
        cfg,
        db,
        tool_name="Write",
        tool_input={"file_path": str(cfg.vault_path / "_Dashboard.md"), "content": "hacked"},
        branch="proof/c01",
    )
    assert not ok
'''


def _write_harness_files(config: ProjectConfig) -> list[Path]:
    created: list[Path] = []
    for sub in ("roles", "skills", "policies"):
        (config.harness_dir / sub).mkdir(parents=True, exist_ok=True)
    (config.evals_dir / "candidates").mkdir(parents=True, exist_ok=True)
    config.traces_dir.mkdir(parents=True, exist_ok=True)

    join_txt = config.harness_dir / "join.txt"
    atomic_write(
        join_txt,
        f"""MATHDESK AGENT PROTOCOL ({config.project_name})
==================================================
This project is coordinated by MathDesk (agent-pull across GPT, Claude, and Gemini).

1. CHECK IN AS STRATEGIST & FAN OUT SUBAGENTS (DEFAULT):
   - Top-level agents should check in as Strategist first:
     mathdesk register --model <your-model-id> --harness <claude-code|codex|gemini-cli> --session <your-orch-id> --role strategist
   - Inspect `swarm_directive.spawn_suggestions` returned by `register`/`bootstrap` and immediately spawn multiple fresh worker subagents across open `author`, `explorer`, and `reviewer` tasks:
     mathdesk bootstrap --model <your-model-id> --harness <claude-code|codex|gemini-cli> --session <unique-sub-id> --role <role> [--subagent]
   (Or call the `register_agent` / `bootstrap` MCP tools.)
   - Agents may approve strategy proposals, but not their own: have a different session read the proposal and run
     `mathdesk council approve <id> --session <that-session>` (or call the `approve_strategy` tool).

2. READ THE ONTOLOGY, FAILURE WIKI & NOTES FIRST:
   `bootstrap` returns `ontology`: what the claim still assumes, dead ends nearby, and lessons from other problems.
   Look up anything else with `mathdesk ontology show <claim>` or `mathdesk ontology search "<words>"`.
   Announce your plan with `mathdesk intent` (or `broadcast_intent`). The reply lists dead ends like it, what the claim
   still assumes and who is working nearby: read it before you start, and say which assumption your work addresses.
   Never repeat a strategy already recorded in `failures` unless you change the step that broke.

3. RESPECT HOOKS, SWARM DELEGATION & ATOMICITY:
   - Any model family (Claude, GPT, Gemini) may act as Strategist, but Strategists must delegate execution (`author`, `explorer`, `reviewer`) to multiple fresh subagents with unique `--session` IDs (max 1 active execution lease per subagent).
   - Never mix `*.lean` proof edits with `ci/` policy edits.
   - Never push directly to `main`, never merge PRs, never set `human_signoff: true`.
   - Always update your leased Obsidian claim/experiment note before submitting.

4. GATE 2 SEALED BLIND REVIEW:
   - The reviewer must not be the agent that did the work. The same model or model family is fine: use a fresh subagent with its own `--session` ID.
   - Call `mathdesk submit-blind <lease_id> ...` BEFORE reading the vault's intended claim.
   - Then call `mathdesk submit-verdict <lease_id> ...` with local reproduction evidence.

5. LOG EVERY DEAD END WHEN IT HAPPENS:
   Do not save them for the end or leave them only in your notes. Each time an approach breaks, before trying the next, run:
   mathdesk fail <lease_id> --pattern <tag> --strategy "..." --breaks-at "..." --salvage "..."
   If an entry turns out to be wrong, correct it instead of adding a second one: mathdesk fail-edit <id> --by <session> --reason "..." (--strategy/--breaks-at/... or --withdraw)
   If it matches one of the `open_lessons` it returns, add it: mathdesk ontology support <lesson> --failure <id> --by <session>
   If it would help on other problems too, propose a lesson: mathdesk ontology propose "<name>" --area ... --lesson ... --failure <id> --by <session>
""",
    )
    created.append(join_txt)

    agents_md = config.repo_path / "AGENTS.md"
    if not agents_md.exists():
        atomic_write(
            agents_md,
            f"""# Agent Coordination · {config.project_name}

Read `.mathdesk/harness/join.txt` first. All agents (Claude, GPT/Codex, Gemini) pull tasks via `mathdesk bootstrap` or the local `mathdesk` MCP server.

- **Obsidian Vault:** `{config.vault_project_dir}`
- **Live Dashboard:** `http://127.0.0.1:{config.dashboard_port}` (`mathdesk serve`)
- **Three Gates:** Gate 1 (CI + kernel) → Gate 2 (sealed blind review by a different agent) → Gate 3 (human sign-off only).
""",
        )
        created.append(agents_md)

    for pointer in ("CLAUDE.md", "GEMINI.md"):
        p = config.repo_path / pointer
        if not p.exists():
            atomic_write(p, "Read [AGENTS.md](AGENTS.md) and `.mathdesk/harness/join.txt` before acting.\n")
            created.append(p)

    baseline_eval = config.evals_dir / "test_policy_baseline.py"
    if not baseline_eval.exists():
        atomic_write(baseline_eval, BASELINE_EVAL_TEMPLATE)
        created.append(baseline_eval)

    return created


def _detect_default_lean_toolchain() -> str:
    """Detect an already-installed Lean 4 toolchain from ~/.elan/toolchains, or fall back to v4.33.1."""
    tc_dir = Path.home() / ".elan" / "toolchains"
    try:
        if tc_dir.is_dir():
            installed = sorted(p.name for p in tc_dir.iterdir() if p.is_dir() and "lean4" in p.name)
            if installed:
                # Convert elan folder name `leanprover--lean4---v4.33.1` -> `leanprover/lean4:v4.33.1`
                name = installed[-1]
                if "---" in name:
                    org_repo, ver = name.split("---", 1)
                    return f"{org_repo.replace('--', '/')}:{ver}"
    except OSError:
        pass
    return "leanprover/lean4:v4.33.1"


def _scaffold_lean_project(repo_root: Path, project_slug: str) -> list[Path]:
    """Scaffold minimal lean-toolchain + lakefile.toml when initializing a fresh Lean 4 repo."""
    created: list[Path] = []
    tc_path = repo_root / "lean-toolchain"
    if not tc_path.exists():
        atomic_write(tc_path, _detect_default_lean_toolchain() + "\n")
        created.append(tc_path)

    if not (repo_root / "lakefile.toml").exists() and not (repo_root / "lakefile.lean").exists():
        pkg_name = project_slug.replace("-", "_") or "mathdesk_proofs"
        lakefile = repo_root / "lakefile.toml"
        atomic_write(
            lakefile,
            f'name = "{pkg_name}"\n'
            'version = "0.1.0"\n'
            'defaultTargets = ["Proofs"]\n\n'
            '[[lean_lib]]\n'
            'name = "Proofs"\n'
            'srcDir = "proofs"\n',
        )
        created.append(lakefile)
        proofs_root = repo_root / "proofs" / "Proofs.lean"
        if not proofs_root.exists():
            atomic_write(proofs_root, "/- Root module for MathDesk Lean 4 proofs. -/\n")
            created.append(proofs_root)
    return created


def initialize_project(
    *,
    project_name: str,
    project_slug: str,
    repo_root: Path,
    vault_project_dir: Path,
    vault_name: str = "Personal",
    mode: str = "research",
    verifier_mode: str = "lean4",
    lean_files: list[str] | None = None,
    dashboard_port: int = 8787,
    mathdesk_bin: str | None = None,
) -> dict[str, object]:
    """Scaffold the full MathDesk project across Git repo, Obsidian vault, hooks, and evals."""
    repo_root = repo_root.expanduser().resolve()
    vault_project_dir = vault_project_dir.expanduser().resolve()
    repo_root.mkdir(parents=True, exist_ok=True)

    if not (repo_root / ".git").exists():
        subprocess.run(["git", "init"], cwd=repo_root, check=True, capture_output=True)

    config = ProjectConfig(
        project_name=project_name,
        project_slug=project_slug,
        repo_root=str(repo_root),
        vault_project_dir=str(vault_project_dir),
        vault_name=vault_name,
        mode=mode,  # type: ignore[arg-type]
        verifier_mode=verifier_mode,  # type: ignore[arg-type]
        lean_files=lean_files or [],
        dashboard_port=dashboard_port,
    )
    cfg_path = config.save()
    db = DeskDB(config.db_path, strict_cross_model=config.strict_cross_model_review)

    vault_files = scaffold_vault_project(config)
    harness_files = _write_harness_files(config)
    lean_files_created = _scaffold_lean_project(repo_root, project_slug) if verifier_mode == "lean4" else []
    ensure_best_skill(config, db)
    ensure_persistent_harness(config)
    register_project(config)

    resolved_bin = mathdesk_bin or shutil.which("mathdesk") or "mathdesk"
    git_hooks = install_git_hooks(config, mathdesk_bin=resolved_bin)
    agent_hooks = install_agent_cli_hooks(config, mathdesk_bin=resolved_bin)

    sync_all_views(config, db)

    return {
        "config_path": str(cfg_path),
        "db_path": str(config.db_path),
        "vault_dir": str(config.vault_path),
        "vault_files": [str(p) for p in vault_files],
        "harness_files": [str(p) for p in harness_files],
        "lean_files": [str(p) for p in lean_files_created],
        "git_hooks": [str(p) for p in git_hooks],
        "agent_hooks": [str(p) for p in agent_hooks],
    }
