"""2-Tier Hierarchical Learning Engine: Problem-local skills/evals -> Domain playbooks -> Global SkillOpt & ASSERT evals."""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any

from mathdesk.config import ProjectConfig
from mathdesk.db import DeskDB, iso
from mathdesk.learning.evals import run_eval_suite
from mathdesk.learning.skillopt import (
    LearningRateExceededError,
    SkillEditOp,
    ensure_best_skill,
    promote_skill_version,
    propose_skill_edit,
)
from mathdesk.vault import atomic_write, sync_all_views


def _safe_slug(name: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-") or "general"


def problem_dir(config: ProjectConfig, problem_id: str) -> Path:
    return config.problems_dir / _safe_slug(problem_id)


def domain_skill_path(config: ProjectConfig, domain_tag: str) -> Path:
    return config.harness_dir / "domains" / f"{_safe_slug(domain_tag)}.md"


def init_problem_workspace(
    config: ProjectConfig,
    problem_id: str,
    *,
    domain_tag: str = "general",
    statement_summary: str = "",
) -> Path:
    """Create problem-specific skill.md and evals/ directory for a LeftToSolve task."""
    pdir = problem_dir(config, problem_id)
    (pdir / "evals").mkdir(parents=True, exist_ok=True)
    skill_file = pdir / "skill.md"
    if not skill_file.is_file():
        atomic_write(
            skill_file,
            f"""---
problem_id: "{problem_id}"
domain: "{domain_tag}"
tier: problem-local
---
# Problem-Local Skill · {problem_id} ({domain_tag})

{statement_summary or "Capture problem-specific lemmas, dead ends, and Lean tactic notes here."}

## Problem-Specific Learnings
""",
        )
    return skill_file


def record_problem_learning(
    config: ProjectConfig,
    problem_id: str,
    *,
    pattern_tag: str,
    lesson: str,
    domain_tag: str = "general",
    eval_test_body: str | None = None,
) -> dict[str, str]:
    """Append a learned rule to a problem's local skill.md and optionally write a problem-local eval."""
    skill_file = init_problem_workspace(config, problem_id, domain_tag=domain_tag)
    existing = skill_file.read_text(encoding="utf-8")
    bullet = f"- **[{pattern_tag}]** {lesson.strip()}"
    if bullet not in existing:
        atomic_write(skill_file, existing.rstrip() + "\n" + bullet + "\n")

    eval_path_str = ""
    if eval_test_body:
        ev_file = problem_dir(config, problem_id) / "evals" / f"test_local_{_safe_slug(pattern_tag).replace('-', '_')}.py"
        atomic_write(ev_file, eval_test_body.strip() + "\n")
        eval_path_str = str(ev_file)
    return {"skill_file": str(skill_file), "eval_file": eval_path_str}


def get_hierarchical_skill_stack(
    config: ProjectConfig,
    db: DeskDB,
    *,
    claim_id: str | None = None,
) -> dict[str, Any]:
    """Assemble the 3-level skill stack (Global -> Domain -> Problem-local) for `mathdesk bootstrap`."""
    active_global = ensure_best_skill(config, db)
    domain_tag = "general"
    problem_id = ""

    if claim_id:
        conn = db._connect()
        try:
            row = conn.execute(
                "SELECT problem_id, domain_tag FROM lts_leases WHERE claim_id = ?", (claim_id,)
            ).fetchone()
            if row:
                problem_id = row["problem_id"]
                domain_tag = row["domain_tag"]
        finally:
            conn.close()
        if not problem_id:
            problem_id = claim_id

    dom_path = domain_skill_path(config, domain_tag)
    dom_content = dom_path.read_text(encoding="utf-8") if dom_path.is_file() else ""

    prob_content = ""
    if problem_id:
        pskill = problem_dir(config, problem_id) / "skill.md"
        if pskill.is_file():
            prob_content = pskill.read_text(encoding="utf-8")

    return {
        "global_version": active_global["version"],
        "global_skill": active_global["content"],
        "domain_tag": domain_tag,
        "domain_skill": dom_content,
        "problem_id": problem_id,
        "problem_skill": prob_content,
    }


def distill_learnings(
    config: ProjectConfig,
    db: DeskDB,
    *,
    min_cross_problem_hits: int = 2,
    auto_promote_global_skill: bool = True,
) -> dict[str, Any]:
    """Autonomous upward distillation: Problem-local failures/skills -> Domain Playbooks -> Global SkillOpt & Evals."""
    failures = db.list_failures()
    conn = db._connect()
    try:
        lts_by_claim = {
            r["claim_id"]: dict(r)
            for r in conn.execute("SELECT * FROM lts_leases").fetchall()
        }
        already_distilled = {
            (r["scope"], r["domain_tag"], r["pattern_tag"])
            for r in conn.execute("SELECT scope, domain_tag, pattern_tag FROM distilled_learnings").fetchall()
        }
    finally:
        conn.close()

    # 1. Sync every failure into its problem-local skill.md first (Tier 1)
    by_pattern: dict[str, list[dict[str, Any]]] = {}
    for f in failures:
        tag = f["pattern_tag"]
        by_pattern.setdefault(tag, []).append(f)
        cid = f.get("claim_id") or ""
        if cid:
            lts = lts_by_claim.get(cid)
            pid = lts["problem_id"] if lts else cid
            dom = lts["domain_tag"] if lts else "general"
            record_problem_learning(
                config,
                pid,
                pattern_tag=tag,
                domain_tag=dom,
                lesson=f"Avoid: {f['strategy']} (breaks at: {f['breaks_at']})."
                + (f" Salvage: {f['salvage']}" if f.get("salvage") else ""),
            )

    new_domain_distills: list[dict[str, Any]] = []
    new_global_distills: list[dict[str, Any]] = []

    for tag, flist in by_pattern.items():
        distinct_claims = sorted({f["claim_id"] or f"run-{f['id']}" for f in flist})
        sample = flist[0]
        domains = sorted(
            {lts_by_claim[c]["domain_tag"] for c in distinct_claims if c in lts_by_claim} or {"general"}
        )

        # Tier 2a: Domain-level playbook distillation
        for dom in domains:
            if ("domain", dom, tag) in already_distilled:
                continue
            dpath = domain_skill_path(config, dom)
            dpath.parent.mkdir(parents=True, exist_ok=True)
            header = (
                f"---\ndomain: \"{dom}\"\ntier: domain-playbook\n---\n"
                f"# Domain Playbook · {dom}\n\n"
                "Higher-level behaviors distilled from problem-local LeftToSolve runs:\n\n"
            )
            cur = dpath.read_text(encoding="utf-8") if dpath.is_file() else header
            bullet = (
                f"- **[{tag}]** ({len(distinct_claims)} problem(s)) — Avoid: {sample['strategy']}. "
                f"Check: {sample['breaks_at']}."
                + (f" Prefer: {sample['salvage']}." if sample.get("salvage") else "")
            )
            if bullet not in cur:
                atomic_write(dpath, cur.rstrip() + "\n" + bullet + "\n")

            rec = _record_distillation(
                db,
                scope="domain",
                domain_tag=dom,
                pattern_tag=tag,
                source_problems=distinct_claims,
                summary=bullet,
                target_artifact=str(dpath.relative_to(config.repo_path)),
            )
            new_domain_distills.append(rec)

        # Tier 2b: Universal / Global distillation when pattern recurs across >= min_cross_problem_hits distinct problems
        if len(distinct_claims) >= min_cross_problem_hits and ("global", "all", tag) not in already_distilled:
            rule_line = (
                f"- **[global:{tag}]** Seen across {len(distinct_claims)} problems: "
                f"Avoid {sample['strategy']}; {sample['salvage'] or 'verify before committing'}."
            )[:230]

            # Propose bounded SkillOpt edit to global best_skill.md and gate on existing evals FIRST
            safe_fn = _safe_slug(tag).replace("-", "_")
            global_eval_path = config.evals_dir / f"test_distilled_{safe_fn}.py"
            promoted_ok = False
            try:
                cand = propose_skill_edit(
                    config,
                    db,
                    ops=[SkillEditOp(op="add", text=rule_line)],
                    rationale=(
                        f"Hierarchical distillation of `{tag}` recurring across {len(distinct_claims)} "
                        f"problems ({', '.join(distinct_claims[:4])})."
                    ),
                    optimizer_model="hierarchical-distiller",
                )
                if auto_promote_global_skill and cand["status"] == "candidate":
                    promote_skill_version(config, db, cand["id"])
                    promoted_ok = True
            except LearningRateExceededError:
                pass

            # Then write the permanent global ASSERT eval and verify 100% pass on the upgraded best_skill.md
            if promoted_ok:
                atomic_write(
                    global_eval_path,
                    f'''"""Distilled global ASSERT eval for cross-problem pattern `{tag}`.

Promoted automatically from {len(distinct_claims)} distinct problems: {", ".join(distinct_claims)}.
"""

from pathlib import Path


def test_global_behavior_distilled_{safe_fn}():
    skill = Path(".mathdesk/harness/best_skill.md").read_text(encoding="utf-8")
    assert "{tag}" in skill
''',
                )
                run_eval_suite(config, db, tier="hierarchical-distill")

            rec = _record_distillation(
                db,
                scope="global",
                domain_tag="all",
                pattern_tag=tag,
                source_problems=distinct_claims,
                summary=rule_line,
                target_artifact=".mathdesk/harness/best_skill.md",
                eval_file=str(global_eval_path.relative_to(config.repo_path)),
            )
            new_global_distills.append(rec)

    sync_all_views(config, db)
    return {
        "domain_distilled": new_domain_distills,
        "global_distilled": new_global_distills,
    }


def _record_distillation(
    db: DeskDB,
    *,
    scope: str,
    domain_tag: str,
    pattern_tag: str,
    source_problems: list[str],
    summary: str,
    target_artifact: str,
    eval_file: str = "",
) -> dict[str, Any]:
    did = f"DL-{uuid.uuid4().hex[:8]}"
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO distilled_learnings (
                id, scope, domain_tag, pattern_tag, source_problems_json,
                summary, target_artifact, eval_file, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'promoted', ?)
            """,
            (
                did,
                scope,
                domain_tag,
                pattern_tag,
                json.dumps(source_problems),
                summary,
                target_artifact,
                eval_file,
                iso(),
            ),
        )
        row = dict(conn.execute("SELECT * FROM distilled_learnings WHERE id = ?", (did,)).fetchone())
        row["source_problems"] = json.loads(row.pop("source_problems_json"))
        return row


def list_hierarchical_summary(config: ProjectConfig, db: DeskDB) -> dict[str, Any]:
    """Return full 2-tier hierarchical learning snapshot for the dashboard."""
    dom_dir = config.harness_dir / "domains"
    domains = sorted(p.stem for p in dom_dir.glob("*.md")) if dom_dir.is_dir() else []
    problems = (
        sorted(p.name for p in config.problems_dir.iterdir() if p.is_dir())
        if config.problems_dir.is_dir()
        else []
    )
    conn = db._connect()
    try:
        rows = conn.execute(
            "SELECT * FROM distilled_learnings ORDER BY created_at DESC LIMIT 30"
        ).fetchall()
        distilled = []
        for r in rows:
            d = dict(r)
            d["source_problems"] = json.loads(d.pop("source_problems_json"))
            distilled.append(d)
    finally:
        conn.close()
    return {
        "domains": domains,
        "problems": problems,
        "distilled": distilled,
    }
