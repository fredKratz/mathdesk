"""Google Research Harness² (arXiv:2610.14224) integrated into MathDesk.

Two-level recursive agent harnessing for frozen models (Claude, GPT, Gemini):
  1. Task-level recursion: Propose -> Probe -> Compose over 8 modular components
     (system_prompt, guardrails, memory, skills, tool_guidance, scripts, subagents, plugins)
     inside `.mathdesk/problems/<claim_id>/harness/`.
  2. Harnessing-level recursion: Reflect adopted task edits + evidence-supported lessons
     into the Persistent Improvement Harness (`.mathdesk/harness2/`) for all future tasks.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from mathdesk.config import ProjectConfig
from mathdesk.db import DeskDB, iso
from mathdesk.hub import global_harness_dir
from mathdesk.learning.evals import run_eval_suite
from mathdesk.vault import atomic_write, sync_all_views

HARNESS2_COMPONENTS: dict[str, tuple[str, str]] = {
    "system_prompt": ("system_prompt.md", "Context · Base mathematical research identity & protocol"),
    "guardrails": ("guardrails.md", "Context · Non-negotiable verification & anti-meandering rules"),
    "memory": ("memory.md", "Context · Distilled cross-task memory & key mathematical facts"),
    "skills": ("skills.md", "Context · Reusable mathematical & Lean 4 proof workflows"),
    "tool_guidance": ("tool_guidance.md", "Tools · When and how to use Lean 4, verification, and MathDesk CLI"),
    "scripts": ("scripts/README.md", "Tools · Reusable executable helper scripts"),
    "subagents": ("subagents.md", "Delegation · Role handoffs, Red-Team critiques, & parallel scouts"),
    "plugins": ("plugins.toml", "Middleware · Hook policies & trace verification settings"),
}

DEFAULT_FILES: dict[str, str] = {
    "system_prompt.md": (
        "# System Prompt (Harness² Persistent)\n\n"
        "You are a mathematical researcher operating inside MathDesk with frozen model weights.\n"
        "**Default Swarm Workflow:** When connecting as a top-level agent in `research` mode, check into the `strategist` role first (`mathdesk register --role strategist`), read the Claim DAG and Council, and immediately **fan out multiple fresh, isolated worker subagents** across open `author`, `explorer`, and `reviewer` tasks (unique `--session` ID per subagent, 1 active execution lease each). Whenever an author subagent submits a proof, spawn a fresh reviewer subagent (`--role reviewer --subagent`) for Sealed Blind Reconstruction.\n"
        "Verify every formal claim with Lean 4 (no sorry, standard axioms only) and log every dead end.\n"
    ),
    "guardrails.md": (
        "# Guardrails (Harness² Persistent)\n\n"
        "- Never mix `*.lean` proof changes with `ci/` policy changes in one commit.\n"
        "- Never self-review your own PR or tick Gate 3 human sign-off.\n"
        "- Always submit a sealed blind reconstruction BEFORE reading vault intent.\n"
        "- **Swarm Delegation Rule:** Any model family (Claude, GPT, Gemini) may step into the `strategist` role, but strategist sessions are mechanically blocked from directly claiming execution roles or editing `.lean` files — spawn multiple fresh worker subagents (each with a unique `--session` ID, 1 active execution lease per subagent) across parallel `author`, `explorer`, and `reviewer` tasks.\n"
    ),
    "memory.md": (
        "# Persistent Research Memory (Harness²)\n\n"
        "_Adopted cross-task discoveries and verified mathematical landmarks appear here._\n"
    ),
    "skills.md": (
        "# Reusable Skills (Harness²)\n\n"
        "- Check the Failure Wiki before attacking any claim.\n"
        "- Separate exact algebraic/analytical proofs from numerical heuristics; verify edge cases before formalizing.\n"
    ),
    "tool_guidance.md": (
        "# Tool Guidance (Harness²)\n\n"
        "- Run `mathdesk verify` (delegates to `ci/check.py` + `ci/test.py` when present) before pushing.\n"
        "- Use `mathdesk council read` before proposing decompositions or pivots.\n"
        "- When Mathlib is configured in `lakefile.toml`, use `import Mathlib` freely whenever it simplifies proofs.\n"
    ),
    "scripts/README.md": (
        "# Reusable Helper Scripts (Harness²)\n\n"
        "Promote proven verification and exploration scripts here so future tasks can reuse them.\n"
    ),
    "subagents.md": (
        "# Subagent Swarm Protocol (Harness² + Agensh 1.5)\n\n"
        "- **Any Model Family Can Be Strategist:** Claude, GPT, or Gemini may step into the `strategist` role to direct the programme and coordinate the Council.\n"
        "- **Spawn Multiple Worker Subagents Across Tasks (Enforced):** Execution roles (`author`, `explorer`, `reviewer`, `policy_author`, `proof_writer`) must be delegated to fresh, isolated worker subagents with unique `--session` IDs (max 1 active execution lease per subagent). Fan out parallel subagents across independent claims and sub-cases.\n"
        "- **Intent Broadcasts (Anti-Duplication):** Before starting a sub-lemma or experiment, broadcast your intent via `mathdesk intent \"...\" --model <m> --session <s> --claim <id>` (or MCP `broadcast_intent`) and inspect `active_intents` returned on `bootstrap`/`heartbeat` so peers never duplicate work.\n"
        "- **Peer Sub-Task Spawning:** Any active worker who discovers a prerequisite lemma or helper task can drop a bounded sub-task onto the board via `mathdesk task spawn <lease_id> <role> \"...\"` (or MCP `spawn_peer_subtask`) for a peer subagent to claim asynchronously.\n"
        "- **Independent Reviewer & Red-Team Subagents:** Spawn a brand-new, isolated subagent with a **distinct `--session` ID**; it may be the same model or model family (exact same-session self-review is blocked and Sealed Blind Reconstruction `submit-blind` is still enforced).\n"
    ),
    "plugins.toml": (
        "# Middleware & Hook Policies (Harness²)\n"
        "enforce_proof_policy_split = true\n"
        "enforce_obsidian_update = true\n"
        "review_backpressure_limit = 3\n"
    ),
}


def persistent_harness_dir(config: ProjectConfig) -> Path:
    return config.mathdesk_dir / "harness2"


def task_harness_dir(config: ProjectConfig, claim_id: str) -> Path:
    safe = "".join(c if c.isalnum() or c in ("-", "_") else "-" for c in claim_id)
    return config.problems_dir / safe / "harness2"


def ensure_global_harness() -> Path:
    """Initialize the L0 Global Persistent Improvement Harness in `~/.mathdesk/harness2/`."""
    root = global_harness_dir()
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    for rel, content in DEFAULT_FILES.items():
        p = root / rel
        if not p.is_file():
            atomic_write(p, content)
    return root


LEFTTOSOLVE_SUBAGENTS_MD = (
    "# Subagent & Coordination Protocol (LeftToSolve Mode · Harness²)\n\n"
    "- **Parallel Solo Sprint (Default):** Grab your own independent `LTS-*` problem and work solo at full speed. Do not crowd another agent's active problem while it is making progress.\n"
    "- **2-Gate Autonomy (Gate 1 + Gate 2 Only — No Gate 3 Required):** Once a Lean 4 proof passes Gate 1 (full `lake build`, zero `sorry`, standard axioms) and Gate 2 (independent cross-model blind review), agents may immediately run `mathdesk lts submit <problem_id>` and open the upstream PR without waiting for Gate 3 human sign-off.\n"
    "- **Escalate-on-Stuck (When Blocked):** Log every dead end via `mathdesk fail`. After 2 dead ends on the same problem (or via `mathdesk lts escalate`), MathDesk automatically posts a Stuck Brief to the Research Council and queues a cross-model assist task for a different model family.\n"
)


def ensure_persistent_harness(config: ProjectConfig) -> Path:
    """Initialize the L1 Project Persistent Improvement Harness in `.mathdesk/harness2/`."""
    ensure_global_harness()
    root = persistent_harness_dir(config)
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    for rel, content in DEFAULT_FILES.items():
        p = root / rel
        if not p.is_file():
            if rel == "subagents.md" and config.mode == "lefttosolve":
                atomic_write(p, LEFTTOSOLVE_SUBAGENTS_MD)
            else:
                atomic_write(p, content)
    return root


def init_task_harness(config: ProjectConfig, claim_id: str) -> Path:
    """Clone the current Persistent Improvement Harness into a task-local directory for Task-Level Recursion."""
    persist = ensure_persistent_harness(config)
    tdir = task_harness_dir(config, claim_id)
    (tdir / "scripts").mkdir(parents=True, exist_ok=True)
    for rel in DEFAULT_FILES:
        src = persist / rel
        dst = tdir / rel
        if not dst.is_file() and src.is_file():
            atomic_write(dst, src.read_text(encoding="utf-8"))
    return tdir


def _component_rel_path(component: str, script_name: str = "") -> str:
    if component not in HARNESS2_COMPONENTS:
        raise ValueError(f"Unknown Harness² component '{component}'. Choose from: {list(HARNESS2_COMPONENTS)}")
    if component == "scripts" and script_name:
        safe = Path(script_name).name
        return f"scripts/{safe}"
    return HARNESS2_COMPONENTS[component][0]


def propose_task_edit(
    config: ProjectConfig,
    db: DeskDB,
    *,
    claim_id: str,
    component: str,
    content: str,
    rationale: str,
    editor_model: str,
    edit_kind: str = "domain",
) -> dict[str, Any]:
    """Task-level Step 1 (PROPOSE): propose a candidate edit to one of the 8 components for `claim_id`."""
    _component_rel_path(component)
    init_task_harness(config, claim_id)
    sid = f"H2-{uuid.uuid4().hex[:8]}"
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO harness2_steps (
                id, claim_id, phase, component, edit_kind, editor_model,
                rationale, content, status, created_at
            ) VALUES (?, ?, 'propose', ?, ?, ?, ?, ?, 'proposed', ?)
            """,
            (sid, claim_id, component, edit_kind, editor_model, rationale, content.strip(), iso()),
        )
        return dict(conn.execute("SELECT * FROM harness2_steps WHERE id = ?", (sid,)).fetchone())


def probe_task_edit(
    db: DeskDB,
    *,
    step_id: str,
    probe_result: str,
    improved: bool,
) -> dict[str, Any]:
    """Task-level Step 2 (PROBE): record contrastive behavioral probe outcome (no answer key required)."""
    with db.transaction() as conn:
        row = conn.execute("SELECT * FROM harness2_steps WHERE id = ?", (step_id,)).fetchone()
        if not row:
            raise KeyError(f"Unknown Harness² step: {step_id}")
        new_status = "probed_pass" if improved else "probed_discard"
        conn.execute(
            """
            UPDATE harness2_steps
            SET phase = 'probe', probe_result = ?, probe_improved = ?, status = ?
            WHERE id = ?
            """,
            (probe_result.strip(), 1 if improved else 0, new_status, step_id),
        )
        return dict(conn.execute("SELECT * FROM harness2_steps WHERE id = ?", (step_id,)).fetchone())


def compose_task_harness(
    config: ProjectConfig,
    db: DeskDB,
    *,
    claim_id: str,
    script_name: str = "",
) -> dict[str, Any]:
    """Task-level Step 3 (COMPOSE): merge all `probed_pass` edits into the task's active Harness² files."""
    tdir = init_task_harness(config, claim_id)
    with db.transaction() as conn:
        rows = conn.execute(
            """
            SELECT * FROM harness2_steps
            WHERE claim_id = ? AND status = 'probed_pass'
            ORDER BY created_at ASC
            """,
            (claim_id,),
        ).fetchall()
        composed_ids: list[str] = []
        for r in rows:
            rel = _component_rel_path(r["component"], script_name=script_name if r["component"] == "scripts" else "")
            target = tdir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            cur = target.read_text(encoding="utf-8") if target.is_file() else ""
            addition = r["content"].strip()
            if addition and addition not in cur:
                if r["component"] == "scripts" and script_name:
                    atomic_write(target, addition + "\n")
                else:
                    atomic_write(target, (cur.rstrip() + "\n\n" + addition + "\n").lstrip())
            conn.execute(
                "UPDATE harness2_steps SET phase = 'compose', status = 'composed' WHERE id = ?",
                (r["id"],),
            )
            composed_ids.append(r["id"])
    return {"claim_id": claim_id, "composed_steps": composed_ids, "task_harness_dir": str(tdir)}


def reflect_to_persistent_harness(
    config: ProjectConfig,
    db: DeskDB,
    *,
    claim_id: str | None = None,
) -> dict[str, Any]:
    """Harnessing-level recursion (REFLECT): promote composed task edits into Persistent `.mathdesk/harness2/`."""
    persist = ensure_persistent_harness(config)
    with db.transaction() as conn:
        if claim_id:
            rows = conn.execute(
                "SELECT * FROM harness2_steps WHERE claim_id = ? AND status = 'composed' ORDER BY created_at ASC",
                (claim_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM harness2_steps WHERE status = 'composed' ORDER BY created_at ASC"
            ).fetchall()

        promoted: list[dict[str, Any]] = []
        for r in rows:
            rel = _component_rel_path(r["component"])
            target = persist / rel
            cur = target.read_text(encoding="utf-8") if target.is_file() else ""
            entry = f"<!-- from {r['claim_id']} ({r['id']}) -->\n{r['content'].strip()}"
            if r["content"].strip() not in cur:
                atomic_write(target, cur.rstrip() + "\n\n" + entry + "\n")
            conn.execute("UPDATE harness2_steps SET status = 'persisted' WHERE id = ?", (r["id"],))
            promoted.append({"id": r["id"], "claim_id": r["claim_id"], "component": r["component"]})

    # Auto-tune per-family compaction cadence alongside Harness² Reflect
    from mathdesk.learning.router import learn_compaction_cadence

    compaction_tuned = learn_compaction_cadence(config, db, apply=True)

    # Gate with living ASSERT evals so persistent harness never weakens invariants
    eval_res = run_eval_suite(config, db, tier="harness2-reflect")
    sync_all_views(config, db)
    return {
        "promoted_count": len(promoted),
        "promoted": promoted,
        "compaction_cadence": compaction_tuned["recommended_cadence"],
        "eval_passed": eval_res["returncode"] == 0,
        "eval_summary": f"{eval_res['passed']}/{eval_res['total']}",
    }


def load_effective_harness(config: ProjectConfig, claim_id: str | None = None) -> dict[str, Any]:
    """Load the effective 8-component Harness² (task-local if initialized, else persistent)."""
    persist = ensure_persistent_harness(config)
    base_dir = task_harness_dir(config, claim_id) if (claim_id and task_harness_dir(config, claim_id).is_dir()) else persist
    components: dict[str, str] = {}
    for comp, (rel, _) in HARNESS2_COMPONENTS.items():
        p = base_dir / rel
        if not p.is_file():
            p = persist / rel
        components[comp] = p.read_text(encoding="utf-8") if p.is_file() else ""
    scripts_dir = base_dir / "scripts"
    scripts = sorted(f.name for f in scripts_dir.iterdir() if f.is_file() and f.name != "README.md") if scripts_dir.is_dir() else []
    return {
        "scope": "task" if base_dir != persist else "persistent",
        "claim_id": claim_id or "",
        "components": components,
        "scripts": scripts,
    }


def build_swarm_directive(
    config: ProjectConfig,
    db: DeskDB,
    *,
    model_id: str,
    agent_harness: str,
    session_id: str,
) -> dict[str, Any]:
    """Build an actionable fan-out directive encouraging top-level agents to orchestrate parallel subagents."""
    open_exec = [t for t in db.list_tasks(status="open") if t["role"] != "strategist"]
    spawn_commands = []
    for idx, t in enumerate(open_exec[:4], start=1):
        sub_sess = f"{session_id}-sub{idx}-{t['role']}"
        sub_flag = " --subagent" if t["role"] == "reviewer" else ""
        claim_flag = f" --claim {t['claim_id']}" if t.get("claim_id") else ""
        spawn_commands.append(
            {
                "task_id": t["id"],
                "role": t["role"],
                "claim_id": t.get("claim_id"),
                "title": t["title"],
                "command": (
                    f"mathdesk bootstrap --model {model_id} --harness {agent_harness} "
                    f"--session {sub_sess} --role {t['role']}{claim_flag}{sub_flag}"
                ),
            }
        )
    return {
        "enforce_subagent_swarm": config.enforce_subagent_swarm,
        "recommended_workflow": (
            "Check into the `strategist` role at the top level, then immediately spawn parallel isolated "
            "worker subagents (unique --session per subagent) for open author/explorer/reviewer tasks."
        ),
        "open_execution_tasks": len(open_exec),
        "spawn_suggestions": spawn_commands,
    }


def get_harness2_overview(config: ProjectConfig, db: DeskDB) -> dict[str, Any]:
    """Return full Harness² state (8 persistent components + task recursion steps) for the dashboard."""
    persist = ensure_persistent_harness(config)
    comp_list = []
    for comp, (rel, desc) in HARNESS2_COMPONENTS.items():
        p = persist / rel
        text = p.read_text(encoding="utf-8") if p.is_file() else ""
        comp_list.append(
            {
                "name": comp,
                "file": rel,
                "description": desc,
                "size_bytes": len(text.encode("utf-8")),
                "lines": len(text.splitlines()),
            }
        )
    conn = db._connect()
    try:
        steps = [
            dict(r)
            for r in conn.execute("SELECT * FROM harness2_steps ORDER BY created_at DESC LIMIT 30").fetchall()
        ]
    finally:
        conn.close()
    return {"components": comp_list, "steps": steps}


def get_global_harness_overview() -> dict[str, Any]:
    """Return L0 Global Harness² 8-component summary from `~/.mathdesk/harness2/`."""
    root = ensure_global_harness()
    comp_list = []
    for comp, (rel, desc) in HARNESS2_COMPONENTS.items():
        p = root / rel
        text = p.read_text(encoding="utf-8") if p.is_file() else ""
        comp_list.append(
            {
                "name": comp,
                "file": rel,
                "description": desc,
                "size_bytes": len(text.encode("utf-8")),
                "lines": len(text.splitlines()),
            }
        )
    scripts_dir = root / "scripts"
    scripts = (
        sorted(f.name for f in scripts_dir.iterdir() if f.is_file() and f.name != "README.md")
        if scripts_dir.is_dir()
        else []
    )
    return {"root": str(root), "components": comp_list, "scripts": scripts}


def get_layered_component(
    config: ProjectConfig | None,
    component: str,
    *,
    claim_id: str | None = None,
) -> dict[str, Any]:
    """Return L0 Global, L1 Project, and L2 Task contents for a single Harness² component."""
    rel = _component_rel_path(component)
    _, desc = HARNESS2_COMPONENTS[component]
    g_root = ensure_global_harness()
    g_path = g_root / rel
    g_text = g_path.read_text(encoding="utf-8") if g_path.is_file() else ""

    p_text = ""
    p_path_str = ""
    t_text = ""
    t_path_str = ""
    scripts: list[str] = []

    if config is not None:
        p_root = ensure_persistent_harness(config)
        p_path = p_root / rel
        p_path_str = str(p_path)
        p_text = p_path.read_text(encoding="utf-8") if p_path.is_file() else ""
        if component == "scripts" and (p_root / "scripts").is_dir():
            scripts = sorted(
                f.name for f in (p_root / "scripts").iterdir() if f.is_file() and f.name != "README.md"
            )
        if claim_id:
            t_root = task_harness_dir(config, claim_id)
            t_path = t_root / rel
            t_path_str = str(t_path)
            if t_path.is_file():
                t_text = t_path.read_text(encoding="utf-8")
            if component == "scripts" and (t_root / "scripts").is_dir():
                for f in sorted((t_root / "scripts").iterdir()):
                    if f.is_file() and f.name != "README.md" and f.name not in scripts:
                        scripts.append(f.name)

    return {
        "component": component,
        "file": rel,
        "description": desc,
        "claim_id": claim_id or "",
        "scripts": scripts,
        "layers": {
            "global": {"path": str(g_path), "content": g_text},
            "project": {"path": p_path_str, "content": p_text},
            "task": {"path": t_path_str, "content": t_text},
        },
    }


def get_task_harness_overview(config: ProjectConfig, db: DeskDB, claim_id: str) -> dict[str, Any]:
    """Return L2 Task Harness² overview (8 components + override flags + Propose-Probe-Compose log)."""
    persist = ensure_persistent_harness(config)
    tdir = task_harness_dir(config, claim_id)
    comp_list = []
    for comp, (rel, desc) in HARNESS2_COMPONENTS.items():
        p_text = (persist / rel).read_text(encoding="utf-8") if (persist / rel).is_file() else ""
        t_path = tdir / rel
        t_text = t_path.read_text(encoding="utf-8") if t_path.is_file() else ""
        has_override = bool(t_text and t_text.strip() != p_text.strip())
        comp_list.append(
            {
                "name": comp,
                "file": rel,
                "description": desc,
                "lines": len((t_text or p_text).splitlines()),
                "has_task_override": has_override,
            }
        )
    conn = db._connect()
    try:
        steps = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM harness2_steps WHERE claim_id = ? ORDER BY created_at DESC LIMIT 30",
                (claim_id,),
            ).fetchall()
        ]
    finally:
        conn.close()
    return {
        "claim_id": claim_id,
        "task_harness_dir": str(tdir),
        "initialized": tdir.is_dir(),
        "components": comp_list,
        "steps": steps,
    }


def promote_project_to_global_harness(
    config: ProjectConfig,
    db: DeskDB,
    *,
    component: str | None = None,
) -> dict[str, Any]:
    """Promote persisted L1 Project Harness² edits upward into L0 Global `~/.mathdesk/harness2/`."""
    g_root = ensure_global_harness()
    with db.transaction() as conn:
        if component:
            rows = conn.execute(
                "SELECT * FROM harness2_steps WHERE status = 'persisted' AND component = ? ORDER BY created_at ASC",
                (component,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM harness2_steps WHERE status = 'persisted' ORDER BY created_at ASC"
            ).fetchall()

        promoted: list[dict[str, Any]] = []
        for r in rows:
            rel = _component_rel_path(r["component"])
            target = g_root / rel
            cur = target.read_text(encoding="utf-8") if target.is_file() else ""
            entry = f"<!-- distilled from {config.project_slug}/{r['claim_id']} ({r['id']}) -->\n{r['content'].strip()}"
            if r["content"].strip() not in cur:
                atomic_write(target, cur.rstrip() + "\n\n" + entry + "\n")
            conn.execute("UPDATE harness2_steps SET status = 'global' WHERE id = ?", (r["id"],))
            promoted.append({"id": r["id"], "claim_id": r["claim_id"], "component": r["component"]})

    eval_res = run_eval_suite(config, db, tier="harness2-global")
    return {
        "promoted_count": len(promoted),
        "promoted": promoted,
        "eval_passed": eval_res["returncode"] == 0,
        "eval_summary": f"{eval_res['passed']}/{eval_res['total']}",
        "global_harness_dir": str(g_root),
    }
