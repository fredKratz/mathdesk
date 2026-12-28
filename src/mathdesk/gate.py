"""Gate 1 enforcement: a Lean proof only reaches the desk, or a passing review, if the gate accepts it.

Everything here fails closed. The gate must exit 0, print an accepting JSON verdict and report the
axioms used. Anything less is a rejection.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mathdesk.config import ProjectConfig
from mathdesk.db import DeskDB
from mathdesk.git_ops import head_sha
from mathdesk.hooks.guard import _is_policy_path
from mathdesk.hooks.tracer import append_trace_event
from mathdesk.lean import _find_bin, run_gate1_check
from mathdesk.models import TRANSLATION_CHECK_LABEL, Role, Verdict

STANDARD_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
AXIOMS_RE = re.compile(r"'([^']+(?:'+[^' ]*)*)' (?:depends on axioms:\s*\[([^\]]*)\]|does not depend on any axioms)")
LANE_RE = re.compile(r"[A-Za-z0-9][\w.-]*")
SCOPE_RE = re.compile(r"^\s*(?:noncomputable\s+)?(namespace|section|end)\b[ \t]*([\w.']*)")
THEOREM_RE = re.compile(r"^\s*(?:@\[[^\]]*\]\s*)*(?:(?:private|protected|noncomputable)\s+)*(?:theorem|lemma)\s+([\w.']+)")


class GateRefused(ValueError):
    """The gate did not accept the proof, so nothing was recorded."""


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git_env() -> dict[str, str]:
    """Environment without git's own variables, which a git hook would otherwise leak into the gate."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    # Repo hooks are off: adding a worktree would otherwise run post-checkout.
    cmd = ["git", "-c", "core.hooksPath=/dev/null", *args]
    return subprocess.run(cmd, cwd=repo, env=_git_env(), capture_output=True, check=False)


def _resolve_commit(repo: Path, commit: str) -> str | None:
    """Full ID of the commit to check, or None to check the working copy of a repo with no commits yet."""
    if commit:
        res = _git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{commit}^{{commit}}")
        if res.returncode != 0:
            raise GateRefused(f"no such commit in {repo}: {commit}. Nothing was recorded.")
        return res.stdout.decode().strip()
    if _git(repo, "rev-parse", "--verify", "--quiet", "HEAD").returncode == 0:
        raise GateRefused("pass --commit with the commit that contains the proof. Nothing was recorded.")
    return None


def _gate_files_edited(cfg: ProjectConfig, commit: str) -> list[str]:
    """Gate files a commit's branch changed since it left the main branch. The gate must not judge itself."""
    for ref in ("origin/main", "main", "origin/master", "master", "HEAD"):
        base = _git(cfg.repo_path, "merge-base", ref, commit)
        if base.returncode == 0:
            break
    else:
        return ["(no history shared with the main branch)"]
    diff = _git(cfg.repo_path, "diff", "--name-only", "-z", "--no-renames", base.stdout.decode().strip(), commit)
    if diff.returncode != 0:
        return ["(the changes could not be read)"]
    changed = [f for f in diff.stdout.decode().split("\0") if f]
    return [f for f in changed if _is_policy_path(f) or f.startswith(tuple(cfg.gate_paths))]


@contextmanager
def _files_at(repo: Path, commit: str | None) -> Iterator[Path]:
    """A folder holding the repo at a commit, in a temporary worktree. The main checkout is not touched."""
    if commit is None:
        yield repo
        return
    with tempfile.TemporaryDirectory(prefix="mathdesk-gate-") as tmp:
        root = Path(tmp).resolve() / "repo"
        res = _git(repo, "worktree", "add", "--detach", "--quiet", str(root), commit)
        if res.returncode != 0:
            raise GateRefused(f"could not check out {commit}: {res.stderr.decode().strip()}. Nothing was recorded.")
        try:
            # Reuse downloaded Lake packages, which are not committed.
            packages = repo / ".lake" / "packages"
            if packages.is_dir() and not (root / ".lake").exists():
                (root / ".lake").mkdir()
                (root / ".lake" / "packages").symlink_to(packages, target_is_directory=True)
            yield root
        finally:
            _git(repo, "worktree", "remove", "--force", str(root))


def _reject(reason: str, **extra: Any) -> dict[str, Any]:
    return {"verdict": "rejected", "reason": reason, "axioms": [], **extra}


def _parse_axioms(text: str) -> dict[str, set[str]]:
    """Map each declaration in `#print axioms` output to the axioms it uses."""
    found: dict[str, set[str]] = {}
    for name, axioms in AXIOMS_RE.findall(text):
        found.setdefault(name, set()).update(a.strip() for a in axioms.split(",") if a.strip())
    return found


def _axioms_from_report(report: dict[str, Any], lane: str) -> list[str] | None:
    """Axioms from a gate's JSON: a top-level `axioms` list, or ci/check.py's `lanes.<lane>.axiom_lines`."""
    if isinstance(report.get("axioms"), list):
        return sorted({str(a) for a in report["axioms"]})
    lane_report = (report.get("lanes") or {}).get(lane) or {}
    found = _parse_axioms("\n".join(lane_report.get("axiom_lines") or []))
    return sorted(set().union(*found.values())) if found else None


def _run_command_gate(cfg: ProjectConfig, root: Path, lane: str, lean_file: str) -> dict[str, Any]:
    if not LANE_RE.fullmatch(lane):
        return _reject(f"claim ID {lane!r} cannot be passed to the gate command")
    # Placeholders are filled after splitting and no shell is used, so names cannot inject arguments.
    argv = [part.replace("{lane}", lane).replace("{file}", lean_file) for part in shlex.split(cfg.gate_command)]
    env = {**_git_env(), "MATHDESK_REPO": str(cfg.repo_path)}
    try:
        res = subprocess.run(argv, cwd=root, env=env, capture_output=True, text=True, check=False)
    except OSError as exc:
        return _reject(f"gate command could not be run: {exc}")
    output = res.stdout + res.stderr
    try:
        report = json.loads(res.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        report = None
    if not isinstance(report, dict):
        return _reject(f"gate printed no JSON verdict (exit {res.returncode})", output=output)
    if res.returncode != 0 or report.get("verdict") != "accepted":
        why = report.get("reason") or (((report.get("lanes") or {}).get(lane)) or {}).get("reason")
        detail = f": {why}" if why else ""
        return _reject(f"gate verdict {report.get('verdict')!r}, exit {res.returncode}{detail}", output=output)
    axioms = _axioms_from_report(report, lane)
    if axioms is None:
        return _reject(f"gate accepted but reported no axioms for {lane}", output=output)
    return {"verdict": "accepted", "axioms": axioms, "output": output}


def _theorem_names(source: str) -> list[str]:
    """Full names of the theorems in a Lean file, following `namespace`, `section` and `end`."""
    scopes: list[tuple[str, str]] = []
    names: list[str] = []
    for line in source.splitlines():
        if m := SCOPE_RE.match(line):
            if m.group(1) == "end":
                if scopes:
                    scopes.pop()
            else:
                scopes.append((m.group(1), m.group(2)))
        elif m := THEOREM_RE.match(line):
            names.append(".".join([n for kind, n in scopes if kind == "namespace"] + [m.group(1)]))
    return names


def _run_builtin_gate(cfg: ProjectConfig, root: Path, lean_file: str, wanted: list[str]) -> dict[str, Any]:
    """Source policy, a Lean build, and `#print axioms` for the claim's theorems."""
    if not wanted:
        return _reject("the claim names no theorems. Set them with `mathdesk claim set-lean <claim> <file> --decls ...`")
    policy = run_gate1_check(root, lean_file, cfg.pinned_statement_file, run_lean_build=False)
    if policy["verdict"] != "accepted":
        return _reject(policy["reason"])
    source = (root / lean_file).read_text(encoding="utf-8")
    if "#exit" in source:
        return _reject("restricted token found: #exit")

    theorems = _theorem_names(source)
    names = [t for t in theorems if any(t == w or t.endswith(f".{w}") for w in wanted)]
    missing = [w for w in wanted if not any(t == w or t.endswith(f".{w}") for t in theorems)]
    if missing:
        return _reject(f"not a theorem in {lean_file}: {', '.join(missing)}")

    first_audit_line = len(source.splitlines()) + 1
    audited = "\n".join([*source.splitlines(), *(f"#print axioms {n}" for n in names)]) + "\n"
    workspace = Path(cfg.lts_lean_project).expanduser() if cfg.lts_lean_project else root
    env = dict(os.environ)
    # Without a manifest, Lake would write one into the repo. There are then no packages, so Lean needs only the
    # repo's own build folder.
    if (workspace / "lake-manifest.json").is_file():
        tool, command = "lake", ["env", "lean", "--json"]
    else:
        tool, command = "lean", ["--json"]
        env["LEAN_PATH"] = str(workspace / ".lake" / "build" / "lib" / "lean")
    binary = _find_bin(tool)
    if binary is None:
        return _reject(f"{tool} not found, so the proof could not be checked")
    with tempfile.TemporaryDirectory() as tmp:
        scratch = Path(tmp) / Path(lean_file).name
        scratch.write_text(audited, encoding="utf-8")
        res = subprocess.run(
            [binary, *command, str(scratch)], cwd=workspace, env=env, capture_output=True, text=True, check=False
        )
    output = res.stdout + res.stderr
    if res.returncode != 0:
        return _reject("Lean compilation failed", output=output)
    audit_text = []
    for line in res.stdout.splitlines():
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        # Only trust messages from the lines added above, not ones the proof file printed itself.
        if isinstance(message, dict) and (message.get("pos") or {}).get("line", 0) >= first_audit_line:
            audit_text.append(str(message.get("data", "")))
    found = _parse_axioms("\n".join(audit_text))
    unaudited = [n for n in names if n not in found]
    if unaudited:
        return _reject(f"Lean reported no axioms for {', '.join(unaudited)}", output=output)
    return {"verdict": "accepted", "axioms": sorted(set().union(*found.values())), "output": output}


def run_claim_gate(cfg: ProjectConfig, claim: dict[str, Any], commit: str | None = None) -> dict[str, Any]:
    """Run Gate 1 on a claim's Lean file at a full commit ID, or in the working copy if there is none.

    The verdict is accepted, rejected or not_applicable.
    """
    lean_file = claim["lean_file"]
    if lean_file and not lean_file.endswith(".lean"):
        return {"verdict": "not_applicable", "reason": f"{lean_file} is not a Lean file", "axioms": []}
    if not lean_file:
        return _reject(
            f"claim {claim['id']} has no Lean file recorded. Set it with "
            f"`mathdesk claim set-lean {claim['id']} <file.lean>`"
        )
    if commit and (edited := _gate_files_edited(cfg, commit)):
        return _reject(f"the proof's branch also changes gate files, which need their own PR: {', '.join(edited)}")
    with _files_at(cfg.repo_path, commit) as root:
        return _check_file(cfg, root, claim, lean_file, commit)


def _check_file(
    cfg: ProjectConfig, root: Path, claim: dict[str, Any], lean_file: str, commit: str | None
) -> dict[str, Any]:
    path = root / lean_file
    if not path.is_file():
        return _reject(f"Lean file not found: {lean_file}")

    before = _sha256(path)
    if cfg.gate_command:
        res = _run_command_gate(cfg, root, claim["id"], lean_file)
    else:
        res = _run_builtin_gate(cfg, root, lean_file, claim["lean_decls"])
    res |= {
        "file": lean_file, "file_sha256": before, "commit": commit or "", "command": cfg.gate_command or "built-in"
    }  # fmt: skip
    if res["verdict"] != "accepted":
        return res
    if not path.is_file() or _sha256(path) != before:
        return {**res, "verdict": "rejected", "reason": f"{lean_file} changed while the gate was running"}
    if extra := set(res["axioms"]) - STANDARD_AXIOMS:
        return {**res, "verdict": "rejected", "reason": f"non-standard axioms: {', '.join(sorted(extra))}"}
    return res


@contextmanager
def _kept_alive(db: DeskDB, lease: dict[str, Any] | None) -> Iterator[None]:
    """Renew the lease while the gate runs, which can take longer than the lease lasts."""
    if lease is None:
        yield
        return
    done = threading.Event()

    def renew() -> None:
        while not done.wait(db.lease_ttl_minutes * 60 / 4):
            try:
                db.heartbeat(lease["id"])
            except sqlite3.OperationalError:  # the database was busy: try again next time
                pass

    db.heartbeat(lease["id"])
    thread = threading.Thread(target=renew, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()


def _enforce(
    cfg: ProjectConfig, db: DeskDB, lease: dict[str, Any] | None, claim: dict[str, Any], commit: str | None
) -> dict[str, Any]:
    """Run the gate, log it, and raise GateRefused unless it passes or does not apply."""
    with _kept_alive(db, lease):
        gate = run_claim_gate(cfg, claim, commit)
    output = gate.pop("output", "")
    cfg.traces_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    log = cfg.traces_dir / f"gate-{lease['id'] if lease else claim['id']}-{stamp}.log"
    log.write_text(json.dumps(gate, indent=2) + "\n\n" + output, encoding="utf-8")
    if lease:
        append_trace_event(cfg.traces_dir, lease["run_id"], "gate_run", {**gate, "log": str(log)})
    if gate["verdict"] == "rejected":
        raise GateRefused(f"Gate 1 rejected {claim['id']}: {gate['reason']}. Nothing was recorded. Log: {log}")
    return gate


def _lease_claim(db: DeskDB, lease: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    task = next(t for t in db.list_tasks() if t["id"] == lease["task_id"])
    return task, db.get_claim(task["claim_id"]) if task["claim_id"] else None


def _is_lean(claim: dict[str, Any]) -> bool:
    """Does Gate 1 apply? A claim with no file counts, so that it is refused rather than skipped."""
    return not claim["lean_file"] or claim["lean_file"].endswith(".lean")


def gated_author_submit(
    cfg: ProjectConfig,
    db: DeskDB,
    *,
    lease_id: str,
    commit_sha: str,
    summary: str,
    claimed_axioms: list[str] | None = None,
) -> dict[str, Any]:
    """Submit work. An author's Lean claim must pass Gate 1 at the submitted commit.

    The axioms recorded are the gate's.
    """
    gate: dict[str, Any] = {"verdict": "not_applicable", "reason": "not an author submission on a claim", "axioms": []}
    lease = db.get_lease(lease_id)
    if lease and lease["status"] == "active" and lease["role"] == Role.AUTHOR:
        _, claim = _lease_claim(db, lease)
        if claim and _is_lean(claim):
            commit = _resolve_commit(cfg.repo_path, commit_sha)
            gate = _enforce(cfg, db, lease, claim, commit)
            commit_sha = commit or ""
        elif claim:
            gate = run_claim_gate(cfg, claim)
    if not commit_sha and lease and lease["role"] == Role.POLICY_AUTHOR:
        commit_sha = head_sha(cfg.repo_path)
    res = db.submit_author_outcome(
        lease_id=lease_id,
        commit_sha=commit_sha,
        summary=summary,
        axioms=gate["axioms"],
        gate1_passed=True if gate["verdict"] == "accepted" else None,
        gate=gate,
    )
    res["gate"] = gate
    reminders = []
    if not any(f["lease_id"] == lease_id for f in db.list_failures()):
        reminders.append(
            f"No dead ends were logged under this lease. If any approach broke, log each one now: `mathdesk fail {lease_id} ...` "
            "(or `log_failure`). It still works after submitting."
        )
    if gate["verdict"] == "accepted" and cfg.ontology_lean_path:
        from mathdesk.ontology.local import refresh_incremental_async

        res["ontology_refresh"] = refresh_incremental_async(cfg, db)
    if reminders:
        res["reminders"] = reminders
    if claimed_axioms and gate["verdict"] == "accepted" and set(claimed_axioms) - {"none"} != set(gate["axioms"]):
        res["warning"] = (
            f"The axioms you gave ({', '.join(claimed_axioms)}) differ from the gate's "
            f"({', '.join(gate['axioms']) or 'none'}). The gate's were recorded."
        )
    return res


def gated_review_verdict(
    cfg: ProjectConfig,
    db: DeskDB,
    *,
    lease_id: str,
    verdict: str,
    findings: list[dict[str, str]] | None = None,
    reproduced_commands: str = "",
) -> dict[str, Any]:
    """Record a review. A pass that would grant Gate 2 on a Lean claim re-runs Gate 1 on the submitted file."""
    gate: dict[str, Any] | None = None
    lease = db.get_lease(lease_id)
    passing = verdict in (Verdict.PASS, Verdict.PASS_WITH_FINDINGS)
    # Leases that fail these checks are refused by the database call below.
    if passing and lease and lease["status"] == "active" and lease["role"] == Role.REVIEWER and lease["blind_submitted"]:
        task, claim = _lease_claim(db, lease)
        if claim and claim["lean_file"].endswith(".lean") and TRANSLATION_CHECK_LABEL not in task["title"]:
            submission = db.latest_author_submission(claim["id"])
            if submission is not None:
                recorded = (submission.get("gate") or {}).get("file_sha256")
                if not recorded:
                    raise GateRefused(
                        f"{claim['id']} has no gate record from its author's submission. "
                        f"Run `mathdesk claim gate {claim['id']} --by <you>` to check it at its original commit, "
                        "or request changes so the author can resubmit."
                    )
                submitted = submission["gate"].get("commit", submission["commit_sha"])
            else:
                submitted = task["target_commit"] or claim["commit_sha"]
            # An author submission without a commit was checked in the working copy, so check that again.
            commit = None if submission and not submitted else _resolve_commit(cfg.repo_path, submitted)
            gate = _enforce(cfg, db, lease, claim, commit)
            if submission is not None and gate["file_sha256"] != recorded:
                raise GateRefused(f"{claim['lean_file']} has changed since the author submitted it. Nothing was recorded.")
    res = db.submit_review_verdict(
        lease_id=lease_id, verdict=verdict, findings=findings, reproduced_commands=reproduced_commands, gate=gate
    )
    out = {**res, "gate": gate}
    if passing and cfg.ontology_lean_path:
        from mathdesk.ontology.local import refresh_incremental_async

        out["ontology_refresh"] = refresh_incremental_async(cfg, db)
    return out


def gate_existing_submission(cfg: ProjectConfig, db: DeskDB, *, claim_id: str, by: str) -> dict[str, Any]:
    """Run Gate 1 on an author submission that has no gate record, at the commit it was submitted with."""
    claim = db.get_claim(claim_id)
    if not claim:
        raise GateRefused(f"unknown claim: {claim_id}")
    submission = db.latest_author_submission(claim_id)
    if submission is None:
        raise GateRefused(f"{claim_id} has no author submission to check.")
    if (submission.get("gate") or {}).get("file_sha256"):
        raise GateRefused(f"{claim_id}'s latest author submission already has a gate record.")
    if not _is_lean(claim):
        raise GateRefused(f"{claim['lean_file']} is not a Lean file, so Gate 1 does not apply.")
    gate = _enforce(cfg, db, None, claim, _resolve_commit(cfg.repo_path, submission["commit_sha"]))
    status = db.record_gate(claim_id, submission_id=submission["id"], gate=gate, by=by)
    return {"claim_id": claim_id, "status": status, "gate": gate}
