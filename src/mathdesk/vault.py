"""Obsidian Vault parser, claim manager, and atomic dashboard/proof renderer."""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml

from mathdesk.config import ProjectConfig
from mathdesk.db import DeskDB
from mathdesk.lean import compute_decl_hash

FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n?", re.DOTALL)
FORMAL_BLOCK_RE = re.compile(
    r"<!-- MATHDESK:FORMAL_START -->.*?<!-- MATHDESK:FORMAL_END -->", re.DOTALL
)
HUMAN_TASKS_RE = re.compile(
    r"<!-- MATHDESK:HUMAN_TASKS_START -->(.*?)<!-- MATHDESK:HUMAN_TASKS_END -->", re.DOTALL
)


def atomic_write(path: Path, content: str) -> None:
    """Atomically write UTF-8 text to disk via temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def parse_markdown_frontmatter(path: Path) -> tuple[dict[str, Any], str]:
    text = path.read_text(encoding="utf-8")
    m = FRONTMATTER_RE.match(text)
    if not m:
        return {}, text
    meta = yaml.safe_load(m.group(1)) or {}
    body = text[m.end() :]
    return meta, body


def dump_markdown_frontmatter(meta: dict[str, Any], body: str) -> str:
    fm = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True).strip()
    return f"---\n{fm}\n---\n{body.lstrip()}"


def obsidian_uri(vault_name: str, vault_root_rel_path: str) -> str:
    return f"obsidian://open?vault={quote(vault_name)}&file={quote(vault_root_rel_path)}"


def scaffold_vault_project(config: ProjectConfig) -> list[Path]:
    """Create the initial Obsidian project directory layout."""
    root = config.vault_path
    for sub in ("claims", "experiments", "reviews", "manuscript"):
        (root / sub).mkdir(parents=True, exist_ok=True)

    created: list[Path] = []
    problem_path = root / "_Problem.md"
    if not problem_path.exists():
        atomic_write(
            problem_path,
            f"""---
type: problem
project: "{config.project_name}"
slug: "{config.project_slug}"
repo: "{config.repo_root}"
tags: [math-research, lean4, mathdesk]
---
# {config.project_name}

**Goal** — State the main conjecture, theorem, or counterexample target here.

[[_Dashboard|Coordination Dashboard]] · [[_Failures|Failure Wiki]] · [[_Evals|Eval & Learning Telemetry]]

## Problem Statement

Describe the mathematical setting, definitions, and open questions.

## Programme Overview

Claims live under `claims/` (one note per claim/lemma), SAT/Python explorations under `experiments/`, Gate 2 independent reviews under `reviews/`, and compiled proof drafts under `manuscript/`.
""",
        )
        created.append(problem_path)

    return created


def create_claim_note(
    config: ProjectConfig,
    db: DeskDB,
    *,
    claim_id: str,
    slug: str,
    title: str,
    statement: str = "State the theorem or lemma clearly in plain math / LaTeX.",
    lean_file: str = "",
    lean_decls: list[str] | None = None,
    depends_on: list[str] | None = None,
    track: str = "Main",
    polarity: str = "proves",
) -> Path:
    """Create both the Obsidian Claim note (human + formal sections) and SQLite claim record."""
    claims_dir = config.vault_path / "claims"
    claims_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{claim_id}-{slug}.md"
    claim_path = claims_dir / filename

    decl_hash, formal_snippet = ("", "")
    if lean_file:
        decl_hash, formal_snippet = compute_decl_hash(config.repo_path / lean_file, lean_decls)

    db.upsert_claim(
        claim_id=claim_id,
        slug=slug,
        title=title,
        lean_file=lean_file,
        lean_decls=lean_decls or [],
        decl_hash=decl_hash,
        depends_on=depends_on or [],
        file_path=str(claim_path),
        track=track,
        polarity=polarity,
    )

    deps_links = [f"[[{d}]]" for d in (depends_on or [])]
    meta = {
        "id": claim_id,
        "type": "claim",
        "title": title,
        "track": track,
        "polarity": polarity,
        "problem": "[[_Problem]]",
        "status": "open",
        "depends_on": deps_links,
        "lean_file": lean_file,
        "lean_decls": lean_decls or [],
        "decl_hash": decl_hash,
        "commit": "",
        "axioms": [],
        "human_signoff": False,
    }
    formal_block = _render_formal_block(config, lean_file, formal_snippet, "")
    body = f"""# {claim_id}: {title}

[[_Problem]] · [[_Dashboard]] · [[_Failures]]

## Statement

{statement}

## Human-Readable Proof

> Write the mathematical argument here. Each paragraph should name the Lean declaration it corresponds to so Gate 2 reviewers can verify prose-vs-Lean fidelity.

_Pending proof._

## Formal Proof (Lean)

{formal_block}

## Reviews & Provenance

_No Gate 2 review recorded yet._
"""
    atomic_write(claim_path, dump_markdown_frontmatter(meta, body))
    return claim_path


def _render_formal_block(
    config: ProjectConfig, lean_file: str, snippet: str, commit_sha: str
) -> str:
    link = ""
    if lean_file:
        abs_lean = (config.repo_path / lean_file).resolve()
        link = f"[Open `{lean_file}`](file://{quote(str(abs_lean))})"
        if commit_sha:
            link += f" · commit `{commit_sha[:7]}`"
    code = snippet.strip() if snippet.strip() else "-- Formal Lean declaration pending"
    indented = "\n".join(f"> {line}" for line in code.splitlines())
    return (
        "<!-- MATHDESK:FORMAL_START -->\n"
        f"{link}\n\n"
        "> [!note]- Formal Lean Proof (auto-synced from Git)\n"
        "> ```lean\n"
        f"{indented}\n"
        "> ```\n"
        "<!-- MATHDESK:FORMAL_END -->"
    )


def sync_claim_note_from_db(config: ProjectConfig, db: DeskDB, claim_id: str) -> Path | None:
    """Refresh claim frontmatter and auto-synced Lean block without touching human prose."""
    claim = db.get_claim(claim_id)
    if not claim or not claim["file_path"]:
        return None
    path = Path(claim["file_path"])
    if not path.is_file():
        return None

    meta, body = parse_markdown_frontmatter(path)
    meta["status"] = claim["status"]
    meta["track"] = claim.get("track", "Main")
    meta["polarity"] = claim.get("polarity", "proves")
    meta["lean_file"] = claim["lean_file"]
    meta["lean_decls"] = claim["lean_decls"]
    meta["decl_hash"] = claim["decl_hash"]
    meta["commit"] = claim["commit_sha"]
    meta["axioms"] = claim["axioms"]
    meta["human_signoff"] = bool(claim["human_signoff"])

    snippet = ""
    if claim["lean_file"]:
        _, snippet = compute_decl_hash(config.repo_path / claim["lean_file"], claim["lean_decls"])
    formal_block = _render_formal_block(config, claim["lean_file"], snippet, claim["commit_sha"])

    if FORMAL_BLOCK_RE.search(body):
        # A function, not a string: Lean source contains backslashes that re.sub would treat as escapes.
        body = FORMAL_BLOCK_RE.sub(lambda _: formal_block, body)
    else:
        body += f"\n\n## Formal Proof (Lean)\n\n{formal_block}\n"

    atomic_write(path, dump_markdown_frontmatter(meta, body))
    return path


def write_review_note(config: ProjectConfig, review: dict[str, Any]) -> Path:
    """Write an append-only Gate 2 review record into Obsidian `reviews/`."""
    reviews_dir = config.vault_path / "reviews"
    reviews_dir.mkdir(parents=True, exist_ok=True)
    path = reviews_dir / f"{review['review_id']}-{review['claim_id']}.md"
    findings_md = "\n".join(
        f"- **[{f.get('severity', 'nit')}]** {f.get('message', '')}"
        for f in review.get("findings", [])
    ) or "- None."

    content = f"""---
type: review
review_id: "{review['review_id']}"
claim_id: "{review['claim_id']}"
reviewer: "{review['reviewer_model']}"
commit: "{review['commit_sha']}"
verdict: "{review['verdict']}"
---
# Gate 2 Review · {review['review_id']} ({review['claim_id']})

- **Reviewer:** `{review['reviewer_model']}`
- **Commit:** `{review['commit_sha']}`
- **Verdict:** **{review['verdict']}**

## Blind Reconstruction (Submitted Before Unsealing Intent)

{review['blind_reconstruction']}

## Findings

{findings_md}

## Gate 3 Human Sign-Off

- [ ] Human sign-off for `{review['claim_id']}` at `{review['commit_sha'][:7]}` (only you tick this)
"""
    atomic_write(path, content)
    return path


def _build_mermaid_dag(claims: list[dict[str, Any]]) -> str:
    if not claims:
        return "```mermaid\nflowchart TD\n  EMPTY[\"No claims yet — run mathdesk claim add\"]\n```"

    lines = ["```mermaid", "flowchart TD"]
    style_map = {
        "signed_off": "fill:#166534,color:#fff,stroke:#14532d",
        "gate2_pass": "fill:#15803d,color:#fff,stroke:#166534",
        "gate1_pass": "fill:#b45309,color:#fff,stroke:#78350f",
        "in_progress": "fill:#1d4ed8,color:#fff,stroke:#1e3a8a",
        "exploratory": "fill:#4b5563,color:#fff,stroke:#374151",
        "stale": "fill:#991b1b,color:#fff,stroke:#7f1d1d,stroke-width:3px",
        "open": "fill:#1f2937,color:#fff,stroke:#ef4444,stroke-width:2px",
    }
    tracks: dict[str, list[dict[str, Any]]] = {}
    for c in claims:
        tracks.setdefault(c.get("track") or "Main", []).append(c)

    if len(tracks) > 1:
        for idx, (tname, tclaims) in enumerate(tracks.items()):
            lines.append(f'  subgraph T{idx}["{tname}"]')
            for c in tclaims:
                tag = "REFUTED · " if c.get("polarity") == "refutes" else ""
                label = f"{c['id']}: {tag}{c['title']} ({c['status']})".replace('"', "'")
                lines.append(f'    {c["id"]}["{label}"]')
            lines.append("  end")
        for c in claims:
            lines.append(f"  style {c['id']} {style_map.get(c['status'], style_map['open'])}")
    else:
        for c in claims:
            label = f"{c['id']}: {c['title']} ({c['status']})".replace('"', "'")
            lines.append(f'  {c["id"]}["{label}"]')
            lines.append(f"  style {c['id']} {style_map.get(c['status'], style_map['open'])}")
    for c in claims:
        for dep in c["depends_on"]:
            dep_id = dep.replace("[[", "").replace("]]", "").split("-")[0].strip()
            if dep_id:
                lines.append(f"  {dep_id} --> {c['id']}")
    lines.append("```")
    return "\n".join(lines)


def render_dashboard(config: ProjectConfig, db: DeskDB) -> Path:
    """Atomically render `_Dashboard.md`, preserving human-owned sign-off checkboxes."""
    dash_path = config.vault_path / "_Dashboard.md"
    preserved_human = "- [ ] Review pending Gate 2 claims and tick sign-off boxes below."
    if dash_path.is_file():
        m = HUMAN_TASKS_RE.search(dash_path.read_text(encoding="utf-8"))
        if m and m.group(1).strip():
            preserved_human = m.group(1).strip()

    claims = db.list_claims()
    leases = db.get_active_leases()
    open_tasks = db.list_tasks(status="open")
    awaiting_signoff = [c for c in claims if c["status"] == "gate2_pass" and not c["human_signoff"]]

    signoff_lines = "\n".join(
        f"- [ ] **Sign off {c['id']}** (`{c['title']}`) @ `{c['commit_sha'][:7]}` — run `mathdesk signoff {c['id']}` or click in dashboard"
        for c in awaiting_signoff
    ) or "_No claims currently awaiting Gate 3 human sign-off._"

    lease_lines = "\n".join(
        f"- `{l['id']}` · **{l['role']}** · `{l['model_id']}` ({l['agent_harness']}) · task `{l['task_id']}` · expires `{l['expires_at'][:19]}Z`"
        for l in leases
    ) or "_No active agent leases._"

    queue_lines = "\n".join(
        f"- `{t['id']}` · **{t['role']}** · P{t['priority']} · {t['title']} (claim: `{t['claim_id'] or '-'}`)"
        for t in open_tasks
    ) or "_Open queue is empty._"

    dag = _build_mermaid_dag(claims)
    content = f"""---
type: dashboard
generated_by: mathdesk
harness_version: "{config.harness_version}"
---
# {config.project_name} · Coordination Dashboard

> [!info] Auto-generated by MathDesk
> Agents must not edit this file manually. Live web view: `http://127.0.0.1:{config.dashboard_port}`

[[_Problem]] · [[_Failures|Failure Wiki]] · [[_Evals|Evals & Learning]]

## Only You Tick These

<!-- MATHDESK:HUMAN_TASKS_START -->
{preserved_human}
<!-- MATHDESK:HUMAN_TASKS_END -->

### Awaiting Gate 3 Human Sign-Off

{signoff_lines}

## In Flight (Active Leases)

{lease_lines}

## Open Agent Queue

{queue_lines}

## Programme Proof Graph

{dag}
"""
    atomic_write(dash_path, content)
    return dash_path


def render_failures(config: ProjectConfig, db: DeskDB) -> Path:
    """Atomically render `_Failures.md` (the Failure Wiki view)."""
    path = config.vault_path / "_Failures.md"
    failures = db.list_failures()
    if not failures:
        body = "_No dead ends or failed strategies logged yet._\n"
    else:
        chunks = []
        for f in failures:
            chunks.append(
                f"### #{f['id']} · `{f['pattern_tag']}` (Claim `{f['claim_id'] or 'general'}`)\n"
                f"- **Model:** `{f['model_id']}` (`{f['model_family']}`) · `{f['created_at'][:19]}Z`\n"
                f"- **Strategy:** {f['strategy']}\n"
                f"- **Breaks at:** {f['breaks_at']}\n"
                f"- **Salvage:** {f['salvage'] or 'None'}\n"
            )
        body = "\n".join(chunks)
    if edits := db.list_failure_edits():
        body += "\n## Corrections\n\n" + "".join(
            f"- #{e['failure_id']} {e['action']} by `{e['edited_by']}` · `{e['created_at'][:19]}Z`: {e['reason']}\n"
            for e in edits
        )

    content = f"""---
type: failure-wiki
generated_by: mathdesk
---
# {config.project_name} · Failure Wiki

> Agents read this automatically on `mathdesk bootstrap` so GPT, Claude, and Gemini never repeat each other's dead ends.

{body}
"""
    atomic_write(path, content)
    return path


def render_evals(config: ProjectConfig, db: DeskDB) -> Path:
    """Atomically render `_Evals.md` with per-model metrics and living eval history."""
    path = config.vault_path / "_Evals.md"
    metrics = db.get_metrics_summary()
    pattern_lines = "\n".join(
        f"| `{tag}` | {count} |" for tag, count in metrics["failure_patterns"].items()
    ) or "| _none_ | 0 |"

    model_lines = "\n".join(
        f"| `{fam}` | {s['total']} | {s['pass']} | {s['changes_requested']} |"
        for fam, s in metrics["model_reviews"].items()
    ) or "| _none_ | 0 | 0 | 0 |"

    eval_lines = "\n".join(
        f"- `{r['id']}` · `{r['harness_version']}` · tier `{r['tier']}` · **{r['passed']}/{r['total']} passed** (`{r['created_at'][:19]}Z`)"
        for r in metrics["recent_eval_runs"]
    ) or "_No eval runs recorded yet. Run `mathdesk eval run`._"

    content = f"""---
type: eval-telemetry
generated_by: mathdesk
harness_version: "{config.harness_version}"
---
# {config.project_name} · Evals & Learning Telemetry

- **Harness version:** `{config.harness_version}`
- **Total claims:** {metrics['total_claims']} | **Gate 2 reviews:** {metrics['total_reviews']} | **Logged failures:** {metrics['total_failures']}

## Failure Patterns (ActiveSaddler Taxonomy)

| Pattern Tag | Occurrences |
| --- | --- |
{pattern_lines}

## Cross-Model Review Metrics

| Model Family | Reviews | Passed | Changes Requested |
| --- | --- | --- | --- |
{model_lines}

## Recent Eval Runs

{eval_lines}
"""
    atomic_write(path, content)
    return path


def sync_all_views(config: ProjectConfig, db: DeskDB) -> None:
    render_dashboard(config, db)
    render_failures(config, db)
    render_evals(config, db)
