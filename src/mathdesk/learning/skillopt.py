"""SkillOpt (Microsoft Research AgentOpt): bounded, validation-gated skill evolution on `best_skill.md`."""

from __future__ import annotations

import difflib
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from mathdesk.config import ProjectConfig
from mathdesk.db import DeskDB, iso
from mathdesk.learning.evals import run_eval_suite
from mathdesk.vault import atomic_write, sync_all_views

DEFAULT_BEST_SKILL = """# MathDesk Best Skill (SkillOpt v1)

## Core Research Protocol
- Read the Failure Wiki before starting any proof or experiment; never repeat a logged dead end unchanged.
- Keep commits atomic: never mix Lean proof files with `ci/` policy files or toolchain pins.
- Update the leased claim's Human-Readable Proof in Obsidian before calling `mathdesk submit`.
- For Gate 2 reviews, submit a blind reconstruction from pinned Lean source BEFORE unsealing vault intent.
"""


class LearningRateExceededError(ValueError):
    """Raised when a proposed skill edit exceeds SkillOpt's textual learning rate."""


@dataclass
class SkillEditOp:
    op: Literal["add", "delete", "replace"]
    target: str = ""
    text: str = ""


def best_skill_path(config: ProjectConfig) -> Path:
    return config.harness_dir / "best_skill.md"


def ensure_best_skill(config: ProjectConfig, db: DeskDB) -> dict[str, Any]:
    """Ensure `best_skill.md` and its initial v1 row in `skill_versions` exist."""
    path = best_skill_path(config)
    with db.transaction() as conn:
        active = conn.execute(
            "SELECT * FROM skill_versions WHERE status = 'active' ORDER BY version DESC LIMIT 1"
        ).fetchone()
        if active:
            if not path.is_file():
                atomic_write(path, active["content"])
            return dict(active)

        initial = path.read_text(encoding="utf-8") if path.is_file() else DEFAULT_BEST_SKILL
        atomic_write(path, initial)
        sid = f"SK-{uuid.uuid4().hex[:8]}"
        conn.execute(
            """
            INSERT INTO skill_versions (
                id, version, parent_version, content, diff_summary, rationale,
                ops_count, delta_chars, val_passed, val_total, status, optimizer_model, created_at
            ) VALUES (?, 1, NULL, ?, 'Initial baseline skill', 'Initialized by MathDesk SkillOpt',
                      0, 0, 0, 0, 'active', 'system', ?)
            """,
            (sid, initial, iso()),
        )
        return dict(conn.execute("SELECT * FROM skill_versions WHERE id = ?", (sid,)).fetchone())


def list_skill_versions(db: DeskDB) -> list[dict[str, Any]]:
    conn = db._connect()
    try:
        rows = conn.execute("SELECT * FROM skill_versions ORDER BY version DESC, created_at DESC").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def apply_bounded_ops(
    current: str,
    ops: list[SkillEditOp],
    *,
    max_ops: int = 3,
    max_delta_chars: int = 500,
    max_total_chars: int = 4000,
) -> tuple[str, int, str]:
    """Apply SkillOpt bounded textual edits enforcing the textual learning rate."""
    if not ops:
        raise ValueError("At least one edit operation is required.")
    if len(ops) > max_ops:
        raise LearningRateExceededError(
            f"Textual learning rate exceeded: {len(ops)} ops > max_ops={max_ops}."
        )

    updated = current
    total_delta = 0
    for item in ops:
        if item.op == "add":
            addition = item.text.strip()
            if not addition:
                continue
            if addition not in updated:
                updated = updated.rstrip() + "\n" + addition + "\n"
                total_delta += len(addition)
        elif item.op == "delete":
            if item.target and item.target in updated:
                updated = updated.replace(item.target, "")
                total_delta += len(item.target)
        elif item.op == "replace":
            if not item.target or item.target not in updated:
                raise ValueError(f"Replace target not found in best_skill.md: {item.target!r}")
            updated = updated.replace(item.target, item.text, 1)
            total_delta += abs(len(item.text) - len(item.target)) + min(len(item.text), len(item.target))

    if total_delta > max_delta_chars:
        raise LearningRateExceededError(
            f"Textual learning rate exceeded: {total_delta} delta chars > max_delta_chars={max_delta_chars}."
        )
    if len(updated) > max_total_chars:
        raise LearningRateExceededError(
            f"Skill compactness budget exceeded: {len(updated)} chars > max_total_chars={max_total_chars}."
        )

    diff = "\n".join(
        difflib.unified_diff(
            current.splitlines(),
            updated.splitlines(),
            fromfile="best_skill.md (current)",
            tofile="best_skill.md (candidate)",
            lineterm="",
        )
    )
    return updated, total_delta, diff


def propose_skill_edit(
    config: ProjectConfig,
    db: DeskDB,
    *,
    ops: list[SkillEditOp],
    rationale: str,
    optimizer_model: str = "skillopt",
    max_ops: int = 3,
    max_delta_chars: int = 500,
    max_total_chars: int = 4000,
) -> dict[str, Any]:
    """Run SkillOpt's bounded edit + held-out validation gate to create a candidate skill version."""
    active = ensure_best_skill(config, db)
    candidate_text, delta_chars, diff_summary = apply_bounded_ops(
        active["content"],
        ops,
        max_ops=max_ops,
        max_delta_chars=max_delta_chars,
        max_total_chars=max_total_chars,
    )

    # Validation Gate: run living ASSERT eval suite before accepting as promotable candidate
    eval_res = run_eval_suite(config, db, tier="skillopt-val")
    val_passed = int(eval_res["passed"])
    val_total = int(eval_res["total"])
    gate_ok = eval_res["returncode"] == 0 and (
        val_total == 0 or val_passed >= active["val_passed"]
    )
    status = "candidate" if gate_ok else "rejected"

    sid = f"SK-{uuid.uuid4().hex[:8]}"
    with db.transaction() as conn:
        max_ver = conn.execute("SELECT COALESCE(MAX(version), 1) FROM skill_versions").fetchone()[0]
        next_ver = int(max_ver) + 1
        conn.execute(
            """
            INSERT INTO skill_versions (
                id, version, parent_version, content, diff_summary, rationale,
                ops_count, delta_chars, val_passed, val_total, status, optimizer_model, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sid,
                next_ver,
                active["version"],
                candidate_text,
                diff_summary,
                rationale,
                len(ops),
                delta_chars,
                val_passed,
                val_total,
                status,
                optimizer_model,
                iso(),
            ),
        )
        row = conn.execute("SELECT * FROM skill_versions WHERE id = ?", (sid,)).fetchone()
        return dict(row)


def reflect_and_propose_from_failures(
    config: ProjectConfig,
    db: DeskDB,
    *,
    optimizer_model: str = "skillopt-reflector",
) -> dict[str, Any] | None:
    """Backward-pass reflection: turn the top unaddressed Failure Wiki pattern into a bounded SkillOpt edit."""
    active = ensure_best_skill(config, db)
    failures = db.list_failures()
    if not failures:
        return None

    # Find first failure pattern not already distilled into best_skill.md
    for f in failures:
        tag = f["pattern_tag"]
        if tag in active["content"]:
            continue
        rule_line = (
            f"- **[{tag}]** Avoid: {f['strategy']} (breaks at: {f['breaks_at']})."
            + (f" Instead: {f['salvage']}." if f["salvage"] else "")
        )
        # Keep within textual learning rate
        rule_line = rule_line[:240]
        return propose_skill_edit(
            config,
            db,
            ops=[SkillEditOp(op="add", text=rule_line)],
            rationale=f"Backward-pass reflection from failure `{tag}` logged by {f['model_id']}.",
            optimizer_model=optimizer_model,
        )
    return None


def promote_skill_version(config: ProjectConfig, db: DeskDB, skill_id: str) -> dict[str, Any]:
    """Atomically promote a validated candidate into `best_skill.md` (active)."""
    with db.transaction() as conn:
        row = conn.execute("SELECT * FROM skill_versions WHERE id = ?", (skill_id,)).fetchone()
        if not row:
            raise KeyError(f"Unknown skill version: {skill_id}")
        if row["status"] == "rejected":
            raise PermissionError(f"Skill {skill_id} failed the validation gate and cannot be promoted.")
        conn.execute("UPDATE skill_versions SET status = 'archived' WHERE status = 'active'")
        conn.execute("UPDATE skill_versions SET status = 'active' WHERE id = ?", (skill_id,))
        updated = dict(conn.execute("SELECT * FROM skill_versions WHERE id = ?", (skill_id,)).fetchone())

    atomic_write(best_skill_path(config), updated["content"])
    sync_all_views(config, db)
    return updated


def rollback_skill_version(config: ProjectConfig, db: DeskDB, skill_id: str) -> dict[str, Any]:
    """Instant rollback to any archived/previous SkillOpt version."""
    return promote_skill_version(config, db, skill_id)
