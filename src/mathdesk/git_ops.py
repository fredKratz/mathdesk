"""Git branch, worktree, and stacked-PR inspection helpers."""

from __future__ import annotations

import subprocess
from pathlib import Path


def _git(repo_root: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    return res.stdout.strip() if res.returncode == 0 else ""


def current_branch(repo_root: Path) -> str:
    return _git(repo_root, "rev-parse", "--abbrev-ref", "HEAD")


def head_sha(repo_root: Path) -> str:
    return _git(repo_root, "rev-parse", "HEAD")


def staged_files(repo_root: Path) -> list[str]:
    out = _git(repo_root, "diff", "--cached", "--name-only")
    return [line for line in out.splitlines() if line.strip()]


def create_worktree(repo_root: Path, branch: str, worktree_name: str) -> Path:
    wt_dir = repo_root / "worktrees" / worktree_name
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    if wt_dir.exists():
        return wt_dir
    subprocess.run(
        ["git", "worktree", "add", "-b", branch, str(wt_dir)],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    return wt_dir


def list_branches_ahead_of_main(repo_root: Path) -> list[str]:
    out = _git(repo_root, "branch", "--no-merged", "main", "--format=%(refname:short)")
    return [b.strip() for b in out.splitlines() if b.strip()]
