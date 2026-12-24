"""Compile signed-off Obsidian claims + Lean declarations into a unified manuscript."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mathdesk.config import ProjectConfig
from mathdesk.db import DeskDB
from mathdesk.vault import atomic_write, parse_markdown_frontmatter


def _topo_sort(claims: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id = {c["id"]: c for c in claims}
    visited: set[str] = set()
    order: list[dict[str, Any]] = []

    def dfs(cid: str) -> None:
        if cid in visited or cid not in by_id:
            return
        visited.add(cid)
        for dep in by_id[cid]["depends_on"]:
            dep_id = dep.replace("[[", "").replace("]]", "").split("-")[0].strip()
            if dep_id in by_id:
                dfs(dep_id)
        order.append(by_id[cid])

    for c in claims:
        dfs(c["id"])
    return order


def compile_proof_manuscript(
    config: ProjectConfig,
    db: DeskDB,
    *,
    include_unsigned: bool = False,
) -> tuple[Path, Path]:
    """Generate `manuscript/Proof-Draft.md` and `manuscript/Proof-Draft.tex` in topological order."""
    claims = db.list_claims()
    selected = claims if include_unsigned else [c for c in claims if c["human_signoff"]]
    ordered = _topo_sort(selected)

    md_sections = [
        f"# {config.project_name} — Compiled Proof Manuscript\n",
        f"> Compiled by MathDesk from {len(ordered)} verified claims.\n",
    ]
    tex_sections = [
        r"\documentclass{article}",
        r"\usepackage{amsmath,amssymb,amsthm}",
        f"\\title{{{config.project_name} --- Compiled Proof}}",
        r"\begin{document}",
        r"\maketitle",
    ]
    appendix_rows = []

    for idx, c in enumerate(ordered, start=1):
        prose = "_No prose found._"
        if c["file_path"] and Path(c["file_path"]).is_file():
            _, body = parse_markdown_frontmatter(Path(c["file_path"]))
            # Strip auto-synced Lean block for clean narrative reading
            prose = body.split("## Formal Proof (Lean)")[0].strip()

        md_sections.append(f"## {idx}. {c['id']}: {c['title']}\n\n{prose}\n")
        tex_sections.append(f"\\section{{{c['id']}: {c['title']}}}\n{prose}\n")
        decls = ", ".join(c["lean_decls"]) or "-"
        axioms = ", ".join(c["axioms"]) or "-"
        appendix_rows.append(
            f"| `{c['id']}` | `{c['commit_sha'][:7] or '-'}` | `{decls}` | `{axioms}` | `{c['status']}` |"
        )

    appendix = (
        "## Formal Verification Appendix\n\n"
        "| Claim | Commit | Lean Declarations | Axioms | Gate Status |\n"
        "| --- | --- | --- | --- | --- |\n"
        + ("\n".join(appendix_rows) if appendix_rows else "| _none_ | - | - | - | - |")
        + "\n"
    )
    md_sections.append(appendix)
    tex_sections.append(r"\end{document}")

    ms_dir = config.vault_path / "manuscript"
    ms_dir.mkdir(parents=True, exist_ok=True)
    md_path = ms_dir / "Proof-Draft.md"
    tex_path = ms_dir / "Proof-Draft.tex"
    atomic_write(md_path, "\n".join(md_sections))
    atomic_write(tex_path, "\n".join(tex_sections))
    return md_path, tex_path
