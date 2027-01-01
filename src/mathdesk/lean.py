"""Lean 4 declaration extractor, decl_hash computation, and generalized Gate 1 verifier."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

FORBIDDEN_TOKENS_RE = re.compile(
    r"\b(sorry|admit|sorryAx|axiom|axioms|constant|native_decide|"
    r"ofReduceBool|ofReduceNat|unsafe|implemented_by|extern|run_cmd|"
    r"elab|macro|initialize|set_option)\b"
)

DECL_HEADER_RE = re.compile(
    r"^(?:private\s+|protected\s+)?(theorem|lemma|def|structure|inductive|abbrev)\s+([A-Za-z0-9_.']+)",
    re.MULTILINE,
)


@dataclass
class LeanDecl:
    kind: str
    name: str
    start_line: int
    end_line: int
    source: str
    sha256: str


def extract_lean_declarations(lean_path: Path) -> list[LeanDecl]:
    """Extract top-level Lean declarations and their exact line ranges & content hashes."""
    if not lean_path.is_file():
        return []
    text = lean_path.read_text(encoding="utf-8")
    lines = text.splitlines()
    matches = list(DECL_HEADER_RE.finditer(text))
    decls: list[LeanDecl] = []

    for idx, m in enumerate(matches):
        start_offset = m.start()
        end_offset = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        start_line = text.count("\n", 0, start_offset) + 1
        end_line = text.count("\n", 0, end_offset)
        snippet = "\n".join(lines[start_line - 1 : max(start_line, end_line)]).strip()
        digest = hashlib.sha256(snippet.encode("utf-8")).hexdigest()[:16]
        decls.append(
            LeanDecl(
                kind=m.group(1),
                name=m.group(2),
                start_line=start_line,
                end_line=max(start_line, end_line),
                source=snippet,
                sha256=digest,
            )
        )
    return decls


def compute_decl_hash(lean_path: Path, decl_names: list[str] | None = None) -> tuple[str, str]:
    """Return (combined_sha256, combined_source_snippet) for the requested declarations."""
    decls = extract_lean_declarations(lean_path)
    if decl_names:
        wanted = set(decl_names)
        selected = [d for d in decls if d.name in wanted or d.name.split(".")[-1] in wanted]
    else:
        selected = decls
    if not selected:
        if lean_path.is_file():
            raw = lean_path.read_text(encoding="utf-8")
            return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16], raw[:2000]
        return "", ""
    combined_src = "\n\n".join(d.source for d in selected)
    h = hashlib.sha256(combined_src.encode("utf-8")).hexdigest()[:16]
    return h, combined_src


def check_source_policy(source: str, pinned_prefix: str = "") -> list[str]:
    """Conservative source policy filter adapted from Causal Proof/ci/check.py."""
    errors: list[str] = []
    if pinned_prefix and not source.startswith(pinned_prefix):
        errors.append("pinned statement prefix changed")
    cleaned = re.sub(r"^#print\s+axioms\s+[\w.']+\s*$", "", source, flags=re.MULTILINE)
    bad = FORBIDDEN_TOKENS_RE.search(cleaned)
    if bad:
        errors.append(f"restricted token found: {bad.group(1)}")
    return errors


def run_gate1_check(
    repo_root: Path,
    lean_file: str,
    pinned_statement_file: str = "ci/statement.txt",
    run_lean_build: bool = True,
    lean_project: Path | None = None,
) -> dict[str, Any]:
    """Run Gate 1 source policy and optional isolated scratch-dir Lean build."""
    proof_path = repo_root / lean_file
    if not proof_path.is_file():
        return {"verdict": "rejected", "reason": f"Lean file not found: {lean_file}"}

    source = proof_path.read_text(encoding="utf-8")
    pinned_path = repo_root / pinned_statement_file
    pinned_prefix = ""
    if pinned_path.is_file():
        raw_pinned = pinned_path.read_text(encoding="utf-8")
        # Only enforce literal prefix matching when ci/statement.txt contains Lean source (not Markdown prose).
        if not raw_pinned.lstrip().startswith("# "):
            pinned_prefix = raw_pinned
    policy_errors = check_source_policy(source, pinned_prefix)
    if policy_errors:
        return {"verdict": "rejected", "reason": "; ".join(policy_errors)}

    sha = hashlib.sha256(source.encode("utf-8")).hexdigest()
    if not run_lean_build:
        return {"verdict": "accepted", "reason": "Source policy passed (build skipped)", "sha256": sha}

    lake_bin = _find_bin("lake")
    if lake_bin is None:
        return {
            "verdict": "inconclusive",
            "reason": "lake binary not found in PATH or ~/.elan/bin; source policy passed",
            "sha256": sha,
        }

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        src = repo_root / lean_file
        dst = tmp_path / lean_file
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        # Compile the scratch copy using `lean_project` or `repo_root` as Lake workspace
        # so pre-cached dependencies (e.g. Mathlib) and sibling repo modules resolve cleanly.
        workspace = lean_project or repo_root
        try:
            subprocess.run(
                [lake_bin, "env", "lean", str(dst)],
                cwd=workspace,
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as exc:
            return {
                "verdict": "rejected",
                "reason": f"Lean compilation failed: {exc.stderr or exc.stdout}",
                "sha256": sha,
            }

    return {"verdict": "accepted", "reason": "Source policy and Lean build passed", "sha256": sha}


def _find_bin(name: str) -> str | None:
    try:
        elan_bin = Path.home() / ".elan" / "bin" / name
        if elan_bin.is_file():
            return str(elan_bin)
    except OSError:
        pass
    return shutil.which(name)


def check_environment(repo_root: Path, vault_path: Path | None = None) -> dict[str, Any]:
    """Preflight check run during `mathdesk init` and `mathdesk doctor` for Lean 4, CI gates, and hooks."""
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": ok, "detail": detail})

    for tool in ("elan", "lean", "lake", "leanchecker"):
        found = _find_bin(tool)
        if found:
            ver = ""
            if tool in ("lean", "lake"):
                res = subprocess.run([found, "--version"], cwd=repo_root, capture_output=True, text=True, check=False)
                ver = (res.stdout or res.stderr).strip().splitlines()[0] if (res.stdout or res.stderr).strip() else ""
            add(f"lean:{tool}", True, ver or found)
        else:
            add(f"lean:{tool}", False, "not found in PATH or ~/.elan/bin (install via https://github.com/leanprover/elan)")

    toolchain_file = repo_root / "lean-toolchain"
    if toolchain_file.is_file():
        add("lean-toolchain", True, toolchain_file.read_text(encoding="utf-8").strip())
    else:
        add("lean-toolchain", False, "missing lean-toolchain pin")

    add("ci/check.py", (repo_root / "ci" / "check.py").is_file(), "repo Gate 1 verifier" if (repo_root / "ci" / "check.py").is_file() else "using built-in MathDesk Gate 1")
    add("ci/test.py", (repo_root / "ci" / "test.py").is_file(), "repo negative controls" if (repo_root / "ci" / "test.py").is_file() else "not present")
    add("git", _find_bin("git") is not None, _find_bin("git") or "missing")
    add("gh", _find_bin("gh") is not None, _find_bin("gh") or "optional (needed for PR automation)")
    add("hooks:git", (repo_root / ".git" / "hooks" / "pre-commit").is_file(), "installed" if (repo_root / ".git" / "hooks" / "pre-commit").is_file() else "missing")
    add("hooks:claude", (repo_root / ".claude" / "settings.json").is_file(), "installed" if (repo_root / ".claude" / "settings.json").is_file() else "missing")
    if vault_path is not None:
        add("obsidian:vault", vault_path.is_dir(), str(vault_path))

    lean_ready = all(c["ok"] for c in checks if c["name"] in ("lean:lean", "lean:lake"))
    return {"lean_ready": lean_ready, "checks": checks}


def run_repo_gate1(
    repo_root: Path,
    lean_files: list[str],
    pinned_statement_file: str = "ci/statement.txt",
    *,
    staged: bool = False,
) -> dict[str, Any]:
    """Run the repo's own `ci/check.py` + `ci/test.py` if present; otherwise fall back to built-in Gate 1.

    With `staged`, ci/check.py gets `--staged` and ci/test.py is left to the caller.
    """
    env = os.environ.copy()
    elan_dir = str(Path.home() / ".elan" / "bin")
    if elan_dir not in env.get("PATH", ""):
        env["PATH"] = elan_dir + os.pathsep + env.get("PATH", "")

    check_py = repo_root / "ci" / "check.py"
    test_py = repo_root / "ci" / "test.py"
    if check_py.is_file():
        res = subprocess.run([sys.executable, str(check_py), *(["--staged"] if staged else [])], cwd=repo_root, env=env, capture_output=True, text=True, check=False)
        parsed: dict[str, Any] = {"verdict": "accepted" if res.returncode == 0 else "rejected", "stdout": res.stdout.strip(), "stderr": res.stderr.strip()}
        try:
            parsed.update(json.loads(res.stdout.strip().splitlines()[-1]))
        except Exception:
            pass
        # The script's JSON can turn a pass into a rejection, never the reverse.
        if res.returncode != 0:
            parsed["verdict"] = "rejected"
        if parsed["verdict"] == "accepted" and test_py.is_file() and not staged:
            tres = subprocess.run([sys.executable, str(test_py)], cwd=repo_root, env=env, capture_output=True, text=True, check=False)
            parsed["negative_controls_passed"] = tres.returncode == 0
            if tres.returncode != 0:
                parsed["verdict"] = "rejected"
                parsed["reason"] = f"ci/test.py failed: {tres.stderr or tres.stdout}"
        return parsed

    results = [run_gate1_check(repo_root, lf, pinned_statement_file, run_lean_build=True) for lf in lean_files]
    if not results:
        return {
            "verdict": "rejected",
            "reason": "nothing was checked: there is no ci/check.py, and lean_files in .mathdesk/config.toml is empty",
            "files": [],
        }
    ok = all(r["verdict"] == "accepted" for r in results)
    return {"verdict": "accepted" if ok else "rejected", "files": results}


_LEAN_DIAG_START_RE = re.compile(r"^(?:error: |warning: )?[^:\r\n]+:\d+:\d+:\s*(error|warning)(?:\([^\n)]*\))?:", re.MULTILINE)
_LINE_COL_RE = re.compile(r"[^\s:]+:\d+:\d+:")


def parse_lean_errors(output: str, *, max_blocks: int = 3, max_chars: int = 3000) -> dict[str, Any]:
    """Extract the first `max_blocks` Lean compiler error blocks (+ goal state) and a stable error hash.

    Used by `mathdesk run-check` for token hygiene and `same_error_cap` progress-based early stopping.
    """
    text = (output or "").strip()
    if not text:
        return {
            "error_count": 0,
            "sorry_count": 0,
            "error_hash": "",
            "error_blocks": [],
            "truncated_output": "",
            "raw_bytes": 0,
            "truncated_bytes": 0,
        }

    matches = list(_LEAN_DIAG_START_RE.finditer(text))
    error_blocks: list[str] = []
    sorry_count = len(re.findall(r"\bdeclaration uses 'sorry'\b|\bsorry\b", text))

    if matches:
        for idx, m in enumerate(matches):
            if m.group(1) != "error":
                continue
            start = m.start()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
            block = text[start:end].strip()
            if block:
                error_blocks.append(block)
    else:
        # Fallback when Lean prints an unstructured fatal error
        if "error" in text.lower():
            error_blocks.append(text[:max_chars])

    kept = error_blocks[: max(1, int(max_blocks))]
    truncated = "\n\n".join(kept)
    if len(truncated) > max_chars:
        truncated = truncated[: max_chars - 15].rstrip() + "\n... [truncated]"

    # Normalize file paths + line/column numbers so identical semantic errors hash identically
    normalized_blocks = [_LINE_COL_RE.sub("<loc>:", b) for b in kept]
    norm_payload = "\n---\n".join(normalized_blocks).strip()
    error_hash = hashlib.sha256(norm_payload.encode("utf-8")).hexdigest()[:16] if norm_payload else ""

    return {
        "error_count": len(error_blocks),
        "sorry_count": sorry_count,
        "error_hash": error_hash,
        "error_blocks": kept,
        "truncated_output": truncated,
        "raw_bytes": len(text.encode("utf-8")),
        "truncated_bytes": len(truncated.encode("utf-8")),
    }


def run_lean_check(
    repo_root: Path,
    lean_file: str,
    *,
    lean_project: Path | None = None,
    max_error_blocks: int = 3,
) -> dict[str, Any]:
    """Run a token-hygienic Lean check (`mathdesk run-check`), truncating output to the first 3 error blocks."""
    proof_path = repo_root / lean_file
    if not proof_path.is_file():
        return {
            "ok": False,
            "lean_file": lean_file,
            "error_count": 1,
            "sorry_count": 0,
            "error_hash": hashlib.sha256(f"missing:{lean_file}".encode("utf-8")).hexdigest()[:16],
            "truncated_output": f"Lean file not found: {lean_file}",
            "raw_bytes": 0,
            "truncated_bytes": 0,
        }

    lake_bin = _find_bin("lake")
    if lake_bin is None:
        return {
            "ok": False,
            "lean_file": lean_file,
            "error_count": 1,
            "sorry_count": 0,
            "error_hash": "missing-lake",
            "truncated_output": "lake binary not found in PATH or ~/.elan/bin",
            "raw_bytes": 0,
            "truncated_bytes": 0,
        }

    workspace = lean_project or repo_root
    # Lake builds the imports of this file before checking it. Plain Lean
    # workspaces without a Lake configuration still use the environment only.
    has_project = any((workspace / name).is_file() for name in ("lakefile.toml", "lakefile.lean"))
    command = [lake_bin, "lean"] if has_project else [lake_bin, "env", "lean"]
    res = subprocess.run(
        [*command, str(proof_path.resolve())],
        cwd=workspace,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = "\n".join(part for part in (res.stdout, res.stderr) if part).strip()
    parsed = parse_lean_errors(combined, max_blocks=max_error_blocks)
    if res.returncode and not parsed["error_blocks"]:
        # Some Lake failures occur outside Lean's file:line:column diagnostics.
        diagnostic = (res.stdout.strip() or res.stderr.strip())[:1800] or f"Lake exited with status {res.returncode}"
        parsed.update(error_count=1, error_blocks=[diagnostic], truncated_output=diagnostic,
                      truncated_bytes=len(diagnostic.encode()), error_hash=hashlib.sha256(diagnostic.encode()).hexdigest()[:16])
    return {
        "ok": res.returncode == 0 and parsed["error_count"] == 0,
        "returncode": res.returncode,
        "lean_file": lean_file,
        **parsed,
    }

