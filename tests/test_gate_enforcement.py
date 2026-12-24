"""Gate 1 must run, and pass, before a proof reaches the desk, a passing review, or a commit."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from typer.testing import CliRunner

from mathdesk.cli import app
from mathdesk.config import ProjectConfig, load_config
from mathdesk.db import DeskDB
from mathdesk.gate import GateRefused, _parse_axioms, gated_author_submit, gated_review_verdict, run_claim_gate
from mathdesk.init_wizard import initialize_project
from mathdesk.lean import _find_bin, run_repo_gate1
from mathdesk.vault import create_claim_note

STANDARD = ["propext", "Classical.choice", "Quot.sound"]
CLEAN = "theorem demo : True := by\n  trivial\n"
SORRY = "theorem demo : False := by\n  sorry\n"

# A stand-in for a repo's ci/check.py: rejects `sorry`, reports axioms the way the real one does, logs its calls.
FAKE_GATE = '''import json, os, sys
argv = sys.argv[1:]
open(os.path.join(os.environ.get("MATHDESK_REPO", "."), "gate-calls.log"), "a").write(json.dumps(argv) + "\\n")
if "--staged" in argv:
    print(json.dumps({"verdict": "accepted", "lanes": {}})); sys.exit(0)
lane = argv[argv.index("--lane") + 1]
bad = "sorry" in open("Demo.lean").read()
print(f"{lane}: " + ("FAIL sorry found" if bad else "PASS"))
line = "'demo' depends on axioms: [" + ("sorryAx" if bad else "propext,\\n Quot.sound") + "]"
print(json.dumps({"verdict": "rejected" if bad else "accepted", "lanes": {lane: {"axiom_lines": [line]}}}))
sys.exit(1 if bad else 0)
'''


def _git(cfg, *args: str) -> str:
    cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=t", "-c", "user.email=t@example.com", *args]
    return subprocess.run(cmd, cwd=cfg.repo_path, capture_output=True, text=True, check=True).stdout.strip()


def _commit(cfg, **files: str) -> str:
    """Write the files (Demo="..." is Demo.lean), commit, and return the full commit ID."""
    for name, text in files.items():
        (cfg.repo_path / f"{name}.lean").write_text(text, encoding="utf-8")
    _git(cfg, "add", *[p.name for p in cfg.repo_path.iterdir() if p.suffix in (".lean", ".py")])
    _git(cfg, "commit", "-q", "--allow-empty", "-m", "x")
    return _git(cfg, "rev-parse", "HEAD")


def _desk(tmp_path: Path, gate_script: str | None = FAKE_GATE, git: bool = True) -> tuple[ProjectConfig, DeskDB]:
    repo = tmp_path / "repo"
    repo.mkdir()
    initialize_project(
        project_name="Gate", project_slug="gate", repo_root=repo, vault_project_dir=tmp_path / "vault" / "Gate"
    )
    (repo / "Demo.lean").write_text(CLEAN, encoding="utf-8")
    cfg = load_config(repo)
    if gate_script is not None:
        (repo / "gate.py").write_text(gate_script, encoding="utf-8")
        cfg.gate_command = f'"{sys.executable}" gate.py --lane {{lane}}'
        cfg.save()
        cfg = load_config(repo)
    if git:
        _git(cfg, "init", "-q", "-b", "main")
        _commit(cfg)
    return cfg, DeskDB(cfg.db_path)


@pytest.fixture
def desk(tmp_path):
    return _desk(tmp_path)


def _author(cfg, db, claim_id="C1", lean_file="Demo.lean", role="author") -> str:
    note = create_claim_note(cfg, db, claim_id=claim_id, slug="demo", title="Demo", lean_file=lean_file, lean_decls=["demo"])
    note.write_text(note.read_text(encoding="utf-8").replace("_Pending proof._", "Done."), encoding="utf-8")
    db.create_task(role=role, title="Work", claim_id=claim_id)
    return db.claim_next_task(model_id="claude-opus-5-5", agent_harness="cli", session_id="a1", claim_id=claim_id)["lease"]["id"]


def _reviewer(db, task_id) -> str:
    lease = db.claim_next_task(model_id="gpt-5.4", agent_harness="cli", session_id="r1", task_id=task_id)["lease"]["id"]
    db.submit_blind_reconstruction(lease, "The theorem demo states True and is trivial.")
    return lease


def _provenance(db, action):
    with db.transaction() as conn:
        row = conn.execute("SELECT details_json FROM provenance WHERE action = ? ORDER BY id DESC", (action,)).fetchone()
    return json.loads(row["details_json"])


def _submit_cli(cfg, lease, *extra):
    return CliRunner().invoke(app, ["submit", lease, "--summary", "s", "--commit", _commit(cfg), "--repo", str(cfg.repo_path), *extra])


# --- submit ---


def test_submit_refuses_a_lane_with_sorry_and_keeps_the_lease(desk):
    cfg, db = desk
    lease = _author(cfg, db)
    (cfg.repo_path / "Demo.lean").write_text(SORRY, encoding="utf-8")
    res = _submit_cli(cfg, lease)  # commits the file first
    assert res.exit_code == 1
    assert db.get_lease(lease)["status"] == "active"
    assert db.get_claim("C1")["status"] == "in_progress"
    logs = list(cfg.traces_dir.glob("gate-*.log"))
    assert len(logs) == 1 and "FAIL sorry found" in logs[0].read_text(encoding="utf-8")


def test_submit_records_the_gates_axioms_and_file_hash_not_the_authors_claim(desk):
    cfg, db = desk
    res = _submit_cli(cfg, _author(cfg, db), "--axioms", "none")
    assert res.exit_code == 0, res.output
    assert "differ" in res.stderr
    assert db.get_claim("C1")["axioms"] == ["Quot.sound", "propext"]
    assert db.get_claim("C1")["status"] == "gate1_pass"
    gate = _provenance(db, "author_submit")["gate"]
    assert gate["file_sha256"] == hashlib.sha256(CLEAN.encode()).hexdigest()
    assert gate["axioms"] == ["Quot.sound", "propext"]


def test_no_axiom_warning_when_none_is_given_and_the_gate_finds_none(tmp_path):
    cfg, db = _desk(tmp_path, "import json; print(json.dumps({'verdict': 'accepted', 'axioms': []}))")
    res = _submit_cli(cfg, _author(cfg, db), "--axioms", "none")
    assert res.exit_code == 0, res.output
    assert "differ" not in res.stderr


@pytest.mark.parametrize(
    "script",
    [
        "print('all good')",  # exit 0 but no JSON verdict
        "import json; print(json.dumps({'verdict': 'accepted', 'lanes': {}}))",  # nothing was checked
        "import json; print(json.dumps({'verdict': 'local-pass', 'axioms': []}))",  # not a gate result
        "import json, sys; print(json.dumps({'verdict': 'accepted', 'axioms': []})); sys.exit(1)",
        "import json; print(json.dumps({'verdict': 'accepted', 'axioms': ['sorryAx']}))",
        "import json; open('Demo.lean', 'a').write('--x'); print(json.dumps({'verdict': 'accepted', 'axioms': []}))",
    ],
)
def test_gate_fails_closed_on_doubtful_results(tmp_path, script):
    cfg, db = _desk(tmp_path, script)
    with pytest.raises(GateRefused):
        gated_author_submit(cfg, db, lease_id=_author(cfg, db), commit_sha=_commit(cfg), summary="s")


def test_gate_does_not_inherit_a_git_hook_environment(desk, monkeypatch):
    cfg, db = desk
    (cfg.repo_path / "gate.py").write_text(
        "import json, os; print(json.dumps({'verdict': 'rejected' if 'GIT_INDEX_FILE' in os.environ else 'accepted', 'axioms': []}))"
    )
    monkeypatch.setenv("GIT_INDEX_FILE", "x")
    assert gated_author_submit(cfg, db, lease_id=_author(cfg, db), commit_sha=_commit(cfg), summary="s")["gate"]["verdict"] == "accepted"


def test_author_claim_without_a_recorded_file_is_refused_until_one_is_set(desk):
    cfg, db = desk
    lease = _author(cfg, db, lean_file="")
    with pytest.raises(GateRefused, match="set-lean"):
        gated_author_submit(cfg, db, lease_id=lease, commit_sha=_commit(cfg), summary="s")
    res = CliRunner().invoke(app, ["claim", "set-lean", "C1", "Demo.lean", "--decls", "demo", "--repo", str(cfg.repo_path)])
    assert res.exit_code == 0, res.output
    assert gated_author_submit(cfg, db, lease_id=lease, commit_sha=_commit(cfg), summary="s")["gate"]["verdict"] == "accepted"


def test_set_lean_refuses_a_reviewed_claim(desk):
    cfg, db = desk
    _author(cfg, db)
    with db.transaction() as conn:
        conn.execute("UPDATE claims SET status = 'gate2_pass'")
    res = CliRunner().invoke(app, ["claim", "set-lean", "C1", "Other.lean", "--repo", str(cfg.repo_path)])
    assert res.exit_code == 1
    assert db.get_claim("C1")["lean_file"] == "Demo.lean"


def test_non_lean_work_is_queued_for_review_but_never_marked_gate1_pass(desk):
    cfg, db = desk
    res = gated_author_submit(cfg, db, lease_id=_author(cfg, db, lean_file="ci/check.py"), commit_sha=_commit(cfg), summary="s")
    assert res["gate"]["verdict"] == "not_applicable"
    assert res["review_task_id"]
    assert db.get_claim("C1")["status"] == "in_progress"


def test_explorer_submit_does_not_run_the_gate_or_touch_a_reviewed_claim(desk):
    cfg, db = desk
    lease = _author(cfg, db, role="explorer")
    with db.transaction() as conn:
        conn.execute("UPDATE claims SET status = 'gate2_pass', axioms_json = '[\"propext\"]', commit_sha = 'old'")
    gated_author_submit(cfg, db, lease_id=lease, commit_sha=_commit(cfg), summary="s")
    claim = db.get_claim("C1")
    assert (claim["status"], claim["axioms"], claim["commit_sha"]) == ("gate2_pass", ["propext"], "old")
    assert not (cfg.repo_path / "gate-calls.log").exists()


# --- review ---


def test_passing_review_reruns_the_gate_and_records_it(desk):
    cfg, db = desk
    sub = gated_author_submit(cfg, db, lease_id=_author(cfg, db), commit_sha=_commit(cfg), summary="s")
    lease = _reviewer(db, sub["review_task_id"])
    gated_review_verdict(cfg, db, lease_id=lease, verdict="pass")
    assert db.get_claim("C1")["status"] == "gate2_pass"
    assert _provenance(db, "gate2_review")["gate"]["file_sha256"] == hashlib.sha256(CLEAN.encode()).hexdigest()
    assert len((cfg.repo_path / "gate-calls.log").read_text().splitlines()) == 2


def test_passing_review_is_refused_when_an_uncommitted_file_changed_since_submit(tmp_path):
    cfg, db = _desk(tmp_path, git=False)
    sub = gated_author_submit(cfg, db, lease_id=_author(cfg, db), commit_sha="", summary="s")
    lease = _reviewer(db, sub["review_task_id"])
    (cfg.repo_path / "Demo.lean").write_text(CLEAN + "-- edited\n", encoding="utf-8")
    with pytest.raises(GateRefused, match="changed since"):
        gated_review_verdict(cfg, db, lease_id=lease, verdict="pass")
    assert db.get_claim("C1")["status"] == "gate1_pass"
    # The reviewer can still ask for changes.
    gated_review_verdict(cfg, db, lease_id=lease, verdict="changes_requested")
    assert db.get_claim("C1")["status"] == "open"


def test_passing_review_is_refused_when_the_submission_predates_the_gate(desk):
    cfg, db = desk
    sub = db.submit_author_outcome(lease_id=_author(cfg, db), commit_sha=_commit(cfg), summary="s")
    with pytest.raises(GateRefused, match="no gate record"):
        gated_review_verdict(cfg, db, lease_id=_reviewer(db, sub["review_task_id"]), verdict="pass")


# --- the gate checks the submitted commit, wherever the main checkout is ---


def _on_branch(cfg, text: str, branch: str = "proof/x") -> str:
    """Commit Demo.lean on a branch, then put the main checkout back on main."""
    _git(cfg, "switch", "-q", "-c", branch)
    sha = _commit(cfg, Demo=text)
    _git(cfg, "switch", "-q", "main")
    return sha


def test_gate_checks_the_submitted_commit_when_the_main_checkout_is_elsewhere(desk):
    cfg, db = desk
    _commit(cfg, Demo=SORRY)
    good = _on_branch(cfg, CLEAN)
    sub = gated_author_submit(cfg, db, lease_id=_author(cfg, db), commit_sha=good[:8], summary="s")
    assert sub["gate"]["commit"] == good
    assert sub["gate"]["file_sha256"] == hashlib.sha256(CLEAN.encode()).hexdigest()
    assert db.get_claim("C1")["commit_sha"] == good
    gated_review_verdict(cfg, db, lease_id=_reviewer(db, sub["review_task_id"]), verdict="pass")
    assert db.get_claim("C1")["status"] == "gate2_pass"
    # The main checkout is untouched and no worktree is left behind.
    assert (cfg.repo_path / "Demo.lean").read_text() == SORRY
    assert len(_git(cfg, "worktree", "list").splitlines()) == 1


def test_a_bad_commit_is_refused_even_if_the_main_checkout_is_clean(desk):
    cfg, db = desk
    bad = _on_branch(cfg, SORRY)
    with pytest.raises(GateRefused):
        gated_author_submit(cfg, db, lease_id=_author(cfg, db), commit_sha=bad, summary="s")
    assert len(_git(cfg, "worktree", "list").splitlines()) == 1


@pytest.mark.parametrize("commit, why", [("deadbeef", "no such commit"), ("--all", "no such commit"), ("", "--commit")])
def test_a_missing_or_unknown_commit_is_refused(desk, commit, why):
    cfg, db = desk
    lease = _author(cfg, db)
    with pytest.raises(GateRefused, match=why):
        gated_author_submit(cfg, db, lease_id=lease, commit_sha=commit, summary="s")
    assert db.get_lease(lease)["status"] == "active"


def test_a_proof_branch_that_edits_the_gate_is_refused(desk):
    cfg, db = desk
    _git(cfg, "switch", "-q", "-c", "proof/x")
    (cfg.repo_path / "ci").mkdir(exist_ok=True)
    (cfg.repo_path / "ci" / "check.py").write_text("print('ok')")
    _git(cfg, "add", "-f", "ci/check.py")
    sha = _commit(cfg)
    _git(cfg, "switch", "-q", "main")
    with pytest.raises(GateRefused, match="ci/check.py"):
        gated_author_submit(cfg, db, lease_id=_author(cfg, db), commit_sha=sha, summary="s")


@pytest.mark.parametrize("role", ["strategist", "policy_author", "explorer"])
def test_only_an_author_submit_changes_status_commit_or_axioms(desk, role):
    cfg, db = desk
    lease = _author(cfg, db, role=role)
    with db.transaction() as conn:
        conn.execute("UPDATE claims SET status = 'gate2_pass', axioms_json = '[\"propext\"]', commit_sha = 'old'")
    assert CliRunner().invoke(
        app, ["submit", lease, "--summary", "s", "--skip-obsidian-check", "--repo", str(cfg.repo_path)]
    ).exit_code == 0
    claim = db.get_claim("C1")
    assert (claim["status"], claim["axioms"], claim["commit_sha"]) == ("gate2_pass", ["propext"], "old")


# --- submissions from before the gate, and wrong statuses ---


def _old_submission(cfg, db, text=CLEAN):
    """An author submission recorded without a gate run, as before the update."""
    sha = _on_branch(cfg, text)
    return sha, db.submit_author_outcome(lease_id=_author(cfg, db), commit_sha=sha, summary="s")


def _cli(cfg, *args):
    return CliRunner().invoke(app, [*args, "--repo", str(cfg.repo_path)])


def test_an_old_submission_can_be_gated_at_its_own_commit_and_then_reviewed(desk):
    cfg, db = desk
    sha, sub = _old_submission(cfg, db)
    with db.transaction() as conn:  # a later explorer submit had overwritten the commit
        conn.execute("UPDATE claims SET commit_sha = 'wrong'")
    res = _cli(cfg, "claim", "gate", "C1", "--by", "human")
    assert res.exit_code == 0, res.output
    assert db.get_claim("C1")["commit_sha"] == sha
    assert db.get_claim("C1")["axioms"] == ["Quot.sound", "propext"]
    gated_review_verdict(cfg, db, lease_id=_reviewer(db, sub["review_task_id"]), verdict="pass")
    assert db.get_claim("C1")["status"] == "gate2_pass"
    assert _cli(cfg, "claim", "gate", "C1", "--by", "human").exit_code == 1  # already recorded


def test_an_old_submission_that_fails_the_gate_records_nothing(desk):
    cfg, db = desk
    _, sub = _old_submission(cfg, db, SORRY)
    assert _cli(cfg, "claim", "gate", "C1", "--by", "human").exit_code == 1
    with pytest.raises(GateRefused, match="no gate record"):
        gated_review_verdict(cfg, db, lease_id=_reviewer(db, sub["review_task_id"]), verdict="pass")


def _set_status(cfg, status, *extra):
    return _cli(cfg, "claim", "set-status", "C1", status, "--reason", "never proved", "--by", "human", *extra)


def test_set_status_reopens_a_claim_and_keeps_an_audit_record(desk):
    cfg, db = desk
    sha, _ = _old_submission(cfg, db)
    assert _set_status(cfg, "open").exit_code == 0
    claim = db.get_claim("C1")
    assert (claim["status"], claim["commit_sha"], claim["axioms"]) == ("open", "", [])
    row = _provenance(db, "status_change")
    assert (row["from"]["status"], row["from"]["commit_sha"], row["to"]) == ("gate1_pass", sha, "open")
    assert (row["reason"], row["by"]) == ("never proved", "human")


@pytest.mark.parametrize("status", ["gate1_pass", "gate2_pass", "signed_off"])
def test_set_status_cannot_grant_a_gate(desk, status):
    cfg, db = desk
    _old_submission(cfg, db)
    before = db.get_claim("C1")
    assert _set_status(cfg, status).exit_code == 1
    assert db.get_claim("C1") == before


def test_set_status_restores_gate2_pass_only_at_the_reviewed_commit(desk):
    cfg, db = desk
    sha = _on_branch(cfg, CLEAN)
    sub = gated_author_submit(cfg, db, lease_id=_author(cfg, db), commit_sha=sha, summary="s")
    gated_review_verdict(cfg, db, lease_id=_reviewer(db, sub["review_task_id"]), verdict="pass")
    with db.transaction() as conn:
        conn.execute("UPDATE claims SET status = 'gate1_pass', commit_sha = 'later'")
    assert _set_status(cfg, "gate2_pass").exit_code == 0
    assert (db.get_claim("C1")["status"], db.get_claim("C1")["commit_sha"]) == ("gate2_pass", sha)
    # Once the author submits again, the old review no longer supports the status.
    db.create_task(role="author", title="More", claim_id="C1")
    lease = db.claim_next_task(model_id="claude-opus-5-5", agent_harness="cli", session_id="a2", claim_id="C1")["lease"]["id"]
    gated_author_submit(cfg, db, lease_id=lease, commit_sha=sha, summary="s")
    assert _set_status(cfg, "gate2_pass").exit_code == 1


def test_set_status_never_touches_a_signed_off_claim(desk):
    cfg, db = desk
    _author(cfg, db)
    with db.transaction() as conn:
        conn.execute("UPDATE claims SET status = 'signed_off'")
    assert _set_status(cfg, "open").exit_code == 1


# --- built-in gate, with real Lean ---


@pytest.mark.skipif(_find_bin("lake") is None, reason="needs Lean")
def test_builtin_gate_reports_axioms_from_lean(tmp_path):
    cfg, db = _desk(tmp_path, gate_script=None)
    _author(cfg, db)
    source = (
        "namespace A\ntheorem plain : True := trivial\n"
        "theorem classical (p : Prop) : p ∨ ¬p := Classical.em p\nend A\n"
    )
    (cfg.repo_path / "Demo.lean").write_text(source, encoding="utf-8")
    claim = {**db.get_claim("C1"), "lean_decls": ["classical"]}
    gate = run_claim_gate(cfg, claim)
    assert gate["verdict"] == "accepted", gate
    assert set(gate["axioms"]) == set(STANDARD)
    assert run_claim_gate(cfg, {**claim, "lean_decls": ["plain"]})["axioms"] == []
    assert run_claim_gate(cfg, {**claim, "lean_decls": ["missing"]})["verdict"] == "rejected"
    # Without named theorems, any older theorem in a shared file would count as this claim's proof.
    assert run_claim_gate(cfg, {**claim, "lean_decls": []})["verdict"] == "rejected"
    (cfg.repo_path / "Demo.lean").write_text(SORRY, encoding="utf-8")
    assert run_claim_gate(cfg, {**claim, "lean_decls": ["demo"]})["verdict"] == "rejected"
    (cfg.repo_path / "Demo.lean").write_text(CLEAN + "#exit\n", encoding="utf-8")
    assert run_claim_gate(cfg, {**claim, "lean_decls": ["demo"]})["verdict"] == "rejected"


@pytest.mark.skipif(_find_bin("lake") is None, reason="needs Lean")
def test_builtin_gate_leaves_a_repo_without_a_manifest_unchanged(tmp_path):
    cfg, db = _desk(tmp_path, gate_script=None, git=False)
    _author(cfg, db)
    (cfg.repo_path / "lakefile.toml").write_text('name = "demo"\n', encoding="utf-8")
    (cfg.repo_path / "Demo.lean").write_text(CLEAN, encoding="utf-8")

    def files():  # all but the desk's own database
        paths = [p for p in cfg.repo_path.rglob("*") if ".mathdesk" not in p.parts]
        return {p: p.stat().st_mtime_ns for p in paths}

    before = files()
    gate = run_claim_gate(cfg, db.get_claim("C1"))
    assert gate["verdict"] == "accepted", gate
    assert files() == before


def test_a_gate_run_longer_than_the_lease_keeps_the_lease(tmp_path):
    slow = "import json, time; time.sleep(3); print(json.dumps({'verdict': 'accepted', 'axioms': []}))"
    cfg, db = _desk(tmp_path, slow)
    db.lease_ttl_minutes = 1 / 60  # one second
    lease = _author(cfg, db)
    timer = threading.Timer(2, DeskDB(cfg.db_path).expire_stale_leases)  # another agent looking for work
    timer.start()
    res = gated_author_submit(cfg, db, lease_id=lease, commit_sha=_commit(cfg), summary="s")
    timer.join()
    assert res["gate"]["verdict"] == "accepted"


# --- verify and the commit hook ---


def _ci(repo: Path, check: str, test: str = "open('tests-ran', 'w')") -> None:
    (repo / "ci").mkdir(exist_ok=True)
    (repo / "ci" / "check.py").write_text(check, encoding="utf-8")
    (repo / "ci" / "test.py").write_text(test, encoding="utf-8")


def test_verify_exit_code_beats_the_scripts_json(tmp_path):
    _ci(tmp_path, "import sys; print('{\"verdict\": \"accepted\"}'); sys.exit(1)")
    assert run_repo_gate1(tmp_path, [])["verdict"] == "rejected"


def test_verify_rejects_when_there_is_nothing_to_check(tmp_path):
    res = run_repo_gate1(tmp_path, [])
    assert res["verdict"] == "rejected" and "nothing was checked" in res["reason"]


@pytest.fixture
def fresh_repo(tmp_path):
    """A repo with no commits, so that every staged file is new."""
    cfg, db = _desk(tmp_path, git=False)
    _git(cfg, "init", "-q", "-b", "main")
    return cfg, db


def _commit_hook(cfg, monkeypatch, *staged: str, branch: str = "proof/x"):
    repo = cfg.repo_path
    subprocess.run(["git", "checkout", "-q", "-b", branch], cwd=repo, check=False, capture_output=True)
    subprocess.run(["git", "add", "-f", *staged], cwd=repo, check=True)
    monkeypatch.chdir(repo)
    return CliRunner().invoke(app, ["hook", "pre-commit"])


def test_commit_hook_checks_only_staged_lanes_and_skips_negative_controls(fresh_repo, monkeypatch):
    cfg, _ = fresh_repo
    _ci(cfg.repo_path, FAKE_GATE)
    res = _commit_hook(cfg, monkeypatch, "Demo.lean")
    assert res.exit_code == 0, res.output
    assert json.loads((cfg.repo_path / "gate-calls.log").read_text()) == ["--staged"]
    assert not (cfg.repo_path / "tests-ran").exists()


def test_commit_hook_runs_the_gate_for_a_staged_file_missing_from_disk(fresh_repo, monkeypatch):
    cfg, _ = fresh_repo
    _ci(cfg.repo_path, "import sys; sys.exit(1)")
    subprocess.run(["git", "add", "-f", "Demo.lean"], cwd=cfg.repo_path, check=True)
    (cfg.repo_path / "Demo.lean").unlink()
    (cfg.repo_path / "x.txt").write_text("x")
    assert _commit_hook(cfg, monkeypatch, "x.txt").exit_code == 1


def test_commit_hook_without_ci_scripts_refuses_a_staged_file_missing_from_disk(fresh_repo, monkeypatch):
    cfg, _ = fresh_repo
    subprocess.run(["git", "add", "-f", "Demo.lean"], cwd=cfg.repo_path, check=True)
    (cfg.repo_path / "Demo.lean").unlink()
    (cfg.repo_path / "x.txt").write_text("x")
    res = _commit_hook(cfg, monkeypatch, "x.txt")
    assert res.exit_code == 1 and "Demo.lean" in res.stderr


def test_axiom_parser_handles_primes_and_wrapped_lists():
    text = "'A.foo'' depends on axioms: [propext,\n Quot.sound]\n'B.bar' does not depend on any axioms"
    assert _parse_axioms(text) == {"A.foo'": {"propext", "Quot.sound"}, "B.bar": set()}


@pytest.mark.parametrize(("test_script", "code"), [("open('tests-ran', 'w')", 0), ("import sys; sys.exit(1)", 1)])
def test_commit_hook_runs_negative_controls_when_gate_files_are_staged(fresh_repo, monkeypatch, test_script, code):
    cfg, _ = fresh_repo
    _ci(cfg.repo_path, FAKE_GATE, test_script)
    assert _commit_hook(cfg, monkeypatch, "ci/check.py", branch="policy/x").exit_code == code
    assert (cfg.repo_path / "tests-ran").exists() == (code == 0)
