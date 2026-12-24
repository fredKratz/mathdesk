"""ASSERT-style living eval suite runner, candidate promoter, and Freehand harness pruner."""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from mathdesk.config import ProjectConfig
from mathdesk.db import DeskDB


def generate_candidate_eval(
    config: ProjectConfig,
    *,
    pattern_tag: str,
    description: str,
    test_body: str,
) -> Path:
    """Draft a runnable pytest eval from a real failure or Gate 2 review finding."""
    cand_dir = config.evals_dir / "candidates"
    cand_dir.mkdir(parents=True, exist_ok=True)
    safe_tag = "".join(c if c.isalnum() or c == "_" else "_" for c in pattern_tag.lower())
    path = cand_dir / f"test_learned_{safe_tag}_{uuid.uuid4().hex[:6]}.py"
    code = f'''"""Learned eval candidate for failure pattern `{pattern_tag}`.

Origin: {description}
"""

{test_body.strip()}
'''
    path.write_text(code, encoding="utf-8")
    return path


def promote_candidate_eval(config: ProjectConfig, candidate_filename: str) -> Path:
    """Promote a candidate eval into the permanent living regression suite."""
    src = config.evals_dir / "candidates" / candidate_filename
    if not src.is_file():
        raise FileNotFoundError(f"Candidate eval not found: {src}")
    dst = config.evals_dir / src.name
    src.rename(dst)
    return dst


def run_eval_suite(config: ProjectConfig, db: DeskDB, tier: str = "all") -> dict[str, Any]:
    """Execute the project's `.mathdesk/evals/` pytest suite and record metrics in SQLite."""
    evals_dir = config.evals_dir
    if not evals_dir.is_dir():
        return {"total": 0, "passed": 0, "failed": 0, "returncode": 0, "output": "No evals directory."}

    test_files = [p for p in evals_dir.glob("test_*.py")]
    if not test_files:
        return {"total": 0, "passed": 0, "failed": 0, "returncode": 0, "output": "No promoted evals yet."}

    res = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", *[str(p) for p in test_files]],
        cwd=config.repo_path,
        capture_output=True,
        text=True,
        check=False,
    )
    out = (res.stdout or "") + "\n" + (res.stderr or "")
    passed = out.count(" passed")
    failed = out.count(" failed")
    # Parse pytest summary line e.g. "3 passed" or "2 passed, 1 failed"
    import re

    m_pass = re.search(r"(\d+)\s+passed", out)
    m_fail = re.search(r"(\d+)\s+failed", out)
    p_count = int(m_pass.group(1)) if m_pass else 0
    f_count = int(m_fail.group(1)) if m_fail else (1 if res.returncode != 0 else 0)
    total = p_count + f_count

    run = db.record_eval_run(
        harness_version=config.harness_version,
        tier=tier,
        total=total,
        passed=p_count,
        failed=f_count,
        details={"returncode": res.returncode, "output": out[-2000:]},
    )
    return {
        "eval_run_id": run["id"],
        "total": total,
        "passed": p_count,
        "failed": f_count,
        "returncode": res.returncode,
        "output": out,
    }


def propose_harness_patch(
    config: ProjectConfig,
    db: DeskDB,
    *,
    pattern_tag: str,
    title: str,
    target_file: str,
    diff_summary: str,
) -> dict[str, Any]:
    """Record a Self-HPO H-step harness patch proposal and gate it on the living eval suite."""
    eval_res = run_eval_suite(config, db, tier="patch-gate")
    eval_passed = 1 if eval_res["returncode"] == 0 else 0
    patch_id = f"HP-{uuid.uuid4().hex[:8]}"
    with db.transaction() as conn:
        from mathdesk.db import iso

        conn.execute(
            """
            INSERT INTO harness_patches (id, pattern_tag, title, diff_summary, target_file, status, eval_passed, created_at)
            VALUES (?, ?, ?, ?, ?, 'proposed', ?, ?)
            """,
            (patch_id, pattern_tag, title, diff_summary, target_file, eval_passed, iso()),
        )
        row = conn.execute("SELECT * FROM harness_patches WHERE id = ?", (patch_id,)).fetchone()
        return dict(row)


def audit_harness_bloat(config: ProjectConfig, db: DeskDB) -> list[dict[str, Any]]:
    """Freehand pruning check: list skills whose failure patterns haven't recurred recently."""
    skills_dir = config.harness_dir / "skills"
    if not skills_dir.is_dir():
        return []
    metrics = db.get_metrics_summary()
    active_patterns = metrics["failure_patterns"]
    report = []
    for skill_file in sorted(skills_dir.glob("*.md")):
        stem = skill_file.stem
        hits = active_patterns.get(stem, 0)
        report.append(
            {
                "skill": skill_file.name,
                "size_bytes": skill_file.stat().st_size,
                "pattern_hits": hits,
                "prune_candidate": hits == 0 and metrics["total_reviews"] >= 10,
            }
        )
    return report
