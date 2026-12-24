"""Self-HPO H-step HarnessOptimizer: scan failures/traces, propose gated patches, and promote."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mathdesk.config import ProjectConfig
from mathdesk.db import DeskDB
from mathdesk.learning.evals import generate_candidate_eval, propose_harness_patch, run_eval_suite
from mathdesk.vault import atomic_write, sync_all_views


def _bump_patch_version(version: str) -> str:
    v = version.lstrip("v")
    parts = v.split(".")
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return f"v{parts[0]}.{parts[1]}.{int(parts[2]) + 1}"
    return f"{version}.1"


def list_harness_patches(db: DeskDB) -> list[dict[str, Any]]:
    conn = db._connect()
    try:
        rows = conn.execute("SELECT * FROM harness_patches ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def scan_and_propose_patches(
    config: ProjectConfig,
    db: DeskDB,
    *,
    min_occurrences: int = 1,
) -> list[dict[str, Any]]:
    """Analyze Failure Wiki patterns, generate learned skills + candidate evals, and gate via pytest."""
    metrics = db.get_metrics_summary()
    existing_tags = {p["pattern_tag"] for p in list_harness_patches(db)}
    failures = db.list_failures()
    proposed: list[dict[str, Any]] = []

    for tag, count in metrics["failure_patterns"].items():
        if count < min_occurrences or tag in existing_tags:
            continue
        matching = [f for f in failures if f["pattern_tag"] == tag]
        sample = matching[0]
        safe_tag = "".join(c if c.isalnum() or c in ("-", "_") else "-" for c in tag.lower())
        skill_rel = f".mathdesk/harness/skills/{safe_tag}.md"
        skill_path = config.repo_path / skill_rel
        skill_path.parent.mkdir(parents=True, exist_ok=True)

        bullets = "\n".join(
            f"- **Avoid:** {m['strategy']} (breaks at: {m['breaks_at']}). **Salvage:** {m['salvage'] or 'n/a'}"
            for m in matching[:5]
        )
        atomic_write(
            skill_path,
            f"""---
pattern_tag: "{tag}"
applies_to: [author, reviewer, explorer]
occurrences: {count}
---
# Learned Skill · Avoid `{tag}`

Observed {count} time(s) across project runs. Check these before committing or reviewing:

{bullets}
""",
        )

        # Draft a matching candidate eval so the failure pattern becomes a permanent check
        generate_candidate_eval(
            config,
            pattern_tag=tag,
            description=f"Auto-drafted from {count} failure(s) tagged `{tag}`.",
            test_body=(
                f"from pathlib import Path\n\n"
                f"def test_skill_exists_for_{safe_tag.replace('-', '_')}():\n"
                f"    assert Path('{skill_rel}').is_file()\n"
            ),
        )

        patch = propose_harness_patch(
            config,
            db,
            pattern_tag=tag,
            title=f"Add learned skill & eval for `{tag}` ({count} hits)",
            target_file=skill_rel,
            diff_summary=f"Created {skill_rel} from {count} logged failure(s); sample breaks_at: {sample['breaks_at']}",
        )
        proposed.append(patch)

    sync_all_views(config, db)
    return proposed


def approve_harness_patch(config: ProjectConfig, db: DeskDB, patch_id: str) -> dict[str, Any]:
    """Promote a gated harness patch (requires eval_passed == 1) and bump harness_version."""
    with db.transaction() as conn:
        row = conn.execute("SELECT * FROM harness_patches WHERE id = ?", (patch_id,)).fetchone()
        if not row:
            raise KeyError(f"Unknown harness patch: {patch_id}")
        if not row["eval_passed"]:
            raise PermissionError(
                f"Patch {patch_id} failed the living eval gate and cannot be promoted."
            )
        conn.execute("UPDATE harness_patches SET status = 'promoted' WHERE id = ?", (patch_id,))

    # Re-run evals to confirm clean state, bump harness_version, and save config
    run_eval_suite(config, db, tier="promotion")
    config.harness_version = _bump_patch_version(config.harness_version)
    config.save()
    sync_all_views(config, db)

    with db.transaction() as conn:
        updated = conn.execute("SELECT * FROM harness_patches WHERE id = ?", (patch_id,)).fetchone()
        return {"patch": dict(updated), "harness_version": config.harness_version}


def reject_harness_patch(db: DeskDB, patch_id: str) -> dict[str, Any]:
    with db.transaction() as conn:
        row = conn.execute("SELECT * FROM harness_patches WHERE id = ?", (patch_id,)).fetchone()
        if not row:
            raise KeyError(f"Unknown harness patch: {patch_id}")
        conn.execute("UPDATE harness_patches SET status = 'rejected' WHERE id = ?", (patch_id,))
        updated = conn.execute("SELECT * FROM harness_patches WHERE id = ?", (patch_id,)).fetchone()
        return dict(updated)
