"""The local and global ontology. The Lean reader itself is covered by test_claim_graph."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from mathdesk.cli import app
from mathdesk.config import load_config
from mathdesk.db import DeskDB
from mathdesk.hooks.guard import check_tool_use
from mathdesk.init_wizard import initialize_project
from mathdesk.ontology import LessonError, LessonStore, agent_slice, build_local, label_hypothesis, scan, search
from mathdesk.ontology.notation import readable
from mathdesk.vault import create_claim_note
from mathdesk.web.server import DASHBOARD_HTML, create_app

sys.path.insert(0, str(Path(__file__).parent))
from test_claim_graph import LEAN, SHARED  # noqa: E402

ME = {"model_id": "claude-opus-5-6", "agent_harness": "claude-code"}


def _desk(tmp_path: Path, slug: str):
    repo = tmp_path / slug
    repo.mkdir()
    initialize_project(
        project_name=slug.upper(), project_slug=slug, repo_root=repo, vault_project_dir=tmp_path / "vault" / slug
    )
    cfg = load_config(repo)
    db = DeskDB(cfg.db_path)
    for c, track in (("C1", "Bound"), ("C2", "Bound"), ("C3", "Cases")):
        create_claim_note(cfg, db, claim_id=c, slug=c.lower(), title=f"Claim {c}")
        with db.transaction() as conn:
            conn.execute("UPDATE claims SET track = ?, status = 'open' WHERE id = ?", (track, c))
    return cfg, db


@pytest.fixture
def desk(tmp_path):
    return _desk(tmp_path, "one")


@pytest.fixture
def other(tmp_path):
    return _desk(tmp_path, "two")


def _fail(db, claim, tag="wrong-direction", strategy="reduce it"):
    return db.log_failure(
        claim_id=claim, lease_id=None, model_id="claude-opus-5-6", pattern_tag=tag, strategy=strategy,
        breaks_at="n = 3", salvage="works for n = 2",
    )["id"]  # fmt: skip


def _in_lean(db, claim):
    with db.transaction() as conn:
        conn.execute("UPDATE claims SET lean_file = 'All.lean' WHERE id = ?", (claim,))


def _status(db, claim, status):
    with db.transaction() as conn:
        conn.execute("UPDATE claims SET status = ? WHERE id = ?", (status, claim))


def _hyp(name, type_, *, claim="C1", gap=True, simple=False, by=()):
    return {
        "claim": claim, "headline": f"{claim}.main", "name": name, "type": type_, "class": "assumption",
        "simple": simple, "bundled": False, "state": "", "gap": gap,
        "by": [{"theorem": t, "claim": c, "remaining": list(r)} for t, c, r in by],
    }  # fmt: skip


def _saved_scan(cfg, hyps, links=(), undeclared=(), missing=()):
    p = cfg.mathdesk_dir / "ontology" / "lean.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    graph = {"hypotheses": hyps, "links": list(links), "undeclared_uses": list(undeclared), "missing": list(missing)}
    p.write_text(json.dumps({"scanned_at": "t", "commits": {"C1": "", "C2": ""}, "skipped": [], "graph": graph}))


# --- local ---


def test_the_tree_is_goal_then_branch_then_claim(desk):
    local = build_local(*desk)
    assert local["goal"] == "ONE"
    assert local["branches"] == [{"name": "Bound", "claims": ["C1", "C2"]}, {"name": "Cases", "claims": ["C3"]}]


def test_an_assumption_closes_only_when_the_claim_that_proves_it_has_passed(desk):
    cfg, db = desk
    _saved_scan(cfg, [_hyp("R", "Rem", by=[("C2.rem", "C2", [])])])
    assert build_local(cfg, db)["claims"]["C1"]["gaps"][0]["state"] == "unchecked"
    assert "has not passed a gate" in agent_slice(cfg, db, "C1")["claim"]["still_assumes"][0]["proved_by"][0]
    _status(db, "C2", "gate2_pass")
    node = build_local(cfg, db)["claims"]["C1"]
    assert (node["gaps"][0]["state"], node["reads"]) == ("closed", "gaps closed")


def test_a_partly_proved_gap_says_what_is_left(desk):
    cfg, db = desk
    _status(db, "C2", "gate2_pass")
    _saved_scan(
        cfg,
        [
            _hyp("htj", "Bound c x", by=[("C2.small", "C2", ["LE.le n 2"])]),
            _hyp("hn", "LE.le n 9", gap=False, simple=True),
        ],
    )
    part = agent_slice(cfg, db, "C1")["claim"]
    assert part["still_assumes"][0]["proved_by"] == ["C2.small, but only given: n ≤ 2"]
    assert part["holds_only_if"] == ["C1.main: n ≤ 9"]
    assert agent_slice(cfg, db, "C2")["claim"]["helps_close"] == ["htj in C1 (partly)"]


def test_a_label_corrects_a_gap_and_keeps_who_and_why(desk):
    cfg, db = desk
    _saved_scan(cfg, [_hyp("hint", "Integral x")])

    def label(hypothesis="hint", reason="special case"):
        label_hypothesis(cfg, db, theorem="C1.main", hypothesis=hypothesis, label="input", reason=reason, by="me")

    label()
    assert build_local(cfg, db)["claims"]["C1"]["reads"] == "no gaps"
    with pytest.raises(ValueError, match="no hypothesis"):
        label(hypothesis="nope")
    with pytest.raises(ValueError, match="reason"):
        label(reason=" ")


def test_an_unread_claim_never_looks_free_of_gaps(desk):
    cfg, db = desk
    assert build_local(cfg, db)["claims"]["C1"]["reads"] == "unread"
    assert "Not read" in agent_slice(cfg, db, "C1")["claim"]["lean"]
    _saved_scan(cfg, [])
    _in_lean(db, "C3")
    assert build_local(cfg, db)["claims"]["C3"]["reads"] == "unread"
    with db.transaction() as conn:
        conn.execute("UPDATE claims SET commit_sha = 'new' WHERE id = 'C1'")
    assert "out of date" in agent_slice(cfg, db, "C1")["claim"]["lean"]


def test_a_claim_whose_theorems_were_not_found_never_looks_free_of_gaps(desk):
    cfg, db = desk
    _status(db, "C1", "gate2_pass")
    _saved_scan(cfg, [], missing=[{"claim": "C1", "theorem": "C1.main"}])
    node = build_local(cfg, db)["claims"]["C1"]
    assert (node["reads"], node["not_found"]) == ("unread", ["C1.main"])
    part = agent_slice(cfg, db, "C1")["claim"]
    assert "C1.main" in part["lean"] and "Check" in part["lean"]
    _saved_scan(cfg, [_hyp("htj", "Bound c")], missing=[{"claim": "C1", "theorem": "C1.other"}])
    part = agent_slice(cfg, db, "C1")["claim"]
    assert part["still_assumes"] and "C1.other" in part["lean"]


def test_dead_ends_from_linked_claims_reach_the_agent(desk):
    cfg, db = desk
    _fail(db, "C2")
    _fail(db, "C3", tag="unrelated")
    link = {"kind": "uses", "source": "C1", "target": "C2", "copied": True, "decls": ["a"]}
    _saved_scan(cfg, [], links=[link], undeclared=[["C1", "C2"]])
    part = agent_slice(cfg, db, "C1")["claim"]
    assert [f["pattern"] for f in part["dead_ends_nearby"]] == ["wrong-direction"]
    assert part["uses"] == ["C2 (copied)"]
    assert build_local(cfg, db)["claims"]["C1"]["uses"][0]["recorded"] is False


@pytest.mark.skipif(not LEAN, reason="Lean 4.33 is not installed")
def test_scan_reads_compiled_files_and_reports_what_it_skipped(desk, monkeypatch):
    cfg, db = desk
    # In use, elan picks the version from the repo. Here, use the installed one directly.
    monkeypatch.setenv("PATH", f"{Path(LEAN).parent}:/usr/bin:/bin")
    (cfg.repo_path / "All.lean").write_text(SHARED)
    with db.transaction() as conn:
        conn.execute("UPDATE claims SET lean_file = 'All.lean', status = 'gate2_pass'")
        conn.execute("""UPDATE claims SET lean_decls_json = '["One.main"]' WHERE id = 'C1'""")
    (cfg.repo_path / "t.tsv").write_text("# claim\tfile\ttheorem\nC2\tAll.lean\tTwo.big\n")
    cfg.ontology_lean_path, cfg.ontology_settings, cfg.ontology_headlines = ["bui*"], ["Good"], "t.tsv"
    with pytest.raises(ValueError, match="All is not compiled"):
        scan(cfg, db)
    cfg.ontology_build = "mkdir -p build && lean -o build/All.olean All.lean"
    out = scan(cfg, db)
    assert out["read"] == ["C1", "C2"]
    assert scan(cfg, db)["read"] == [] and scan(cfg, db, full=True)["read"] == ["C1", "C2"]
    assert out["skipped"] == [{"claim": "C3", "reason": "names no theorems"}]
    gaps = {g["name"]: g["state"] for g in build_local(cfg, db)["claims"]["C1"]["gaps"]}
    assert gaps["B"] == "closed"


def test_new_settings_survive_a_save(desk):
    cfg, _ = desk
    cfg.ontology_lean_path, cfg.ontology_module, cfg.ontology_build = ["~/x/*/lib"], "M.{claim}", 'echo "hi"'
    cfg.save()
    again = load_config(cfg.repo_path)
    got = (again.ontology_lean_path, again.ontology_module, again.ontology_build)
    assert got == (["~/x/*/lib"], "M.{claim}", 'echo "hi"')


# --- global ---


def _propose(cfg, db, failures, name="Check the direction"):
    return LessonStore().propose(
        db, cfg.project_slug, area="Strategy", name=name, lesson="Test small cases first.", failure_ids=failures, by="a"
    )


def test_a_lesson_needs_a_real_dead_end(desk):
    with pytest.raises(LessonError, match="at least one"):
        _propose(*desk, [])
    with pytest.raises(LessonError, match="no such dead end"):
        _propose(*desk, [99])
    assert LessonStore().list() == []


def test_a_lesson_is_shared_only_after_two_problems_and_a_decision(desk, other):
    store = LessonStore()
    lesson = _propose(*desk, [_fail(desk[1], "C1")])["id"]
    assert [x["id"] for x in store.visible("one")] == [lesson] and store.visible("two") == []
    with pytest.raises(LessonError, match="needs dead ends from 2 problems, and has 1"):
        store.decide(lesson, approve=True, by="me")
    store.support(other[1], "two", lesson, failure_ids=[_fail(other[1], "C2")], by="b")
    assert store.visible("three") == []
    store.decide(lesson, approve=True, by="me")
    assert [x["id"] for x in store.visible("three")] == [lesson]
    store.decide(lesson, approve=False, by="me")
    assert store.visible("one") == []
    with pytest.raises(LessonError, match="rejected"):
        store.support(desk[1], "one", lesson, failure_ids=[1], by="b")


def test_the_same_name_twice_points_to_the_first(desk):
    first = _propose(*desk, [_fail(desk[1], "C1")])["id"]
    with pytest.raises(LessonError, match=first):
        _propose(*desk, [1], name="check the DIRECTION")


def test_it_counts_agents_shown_and_dead_ends_that_came_after_approval(desk, other):
    cfg, db = desk
    store = LessonStore()
    lesson = _propose(cfg, db, [_fail(db, "C1")])["id"]
    store.support(other[1], "two", lesson, failure_ids=[_fail(other[1], "C2")], by="b")
    store.decide(lesson, approve=True, by="me")
    db.create_task(role="author", title="Prove", claim_id="C1")
    lease = db.claim_next_task(**ME, session_id="s1", claim_id="C1")["lease"]
    for _ in range(2):
        agent_slice(cfg, db, "C1", lease=lease)
    store.support(db, "one", lesson, failure_ids=[_fail(db, "C1")], by="b")
    got = store.get(lesson)
    assert (got["shown"], got["repeats"]) == (1, 1)


# --- agents ---


def _cli(cfg, *args):
    res = CliRunner().invoke(app, [*args, "--repo", str(cfg.repo_path)])
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)


def test_an_author_gets_the_ontology_and_a_reviewer_waits_for_the_blind_step(desk):
    cfg, db = desk
    _saved_scan(cfg, [_hyp("htj", "SecretStatement c")])
    _fail(db, "C1")
    db.create_task(role="author", title="Prove", claim_id="C1")
    got = _cli(cfg, "bootstrap", "--model", "claude-opus-5-6", "--session", "a", "--role", "author")
    assert got["ontology"]["claim"]["still_assumes"][0]["name"] == "htj"
    assert got["ontology"]["dead_ends_here"][0]["pattern"] == "wrong-direction"

    db.create_task(role="reviewer", title="Review", claim_id="C1")
    got = _cli(cfg, "bootstrap", "--model", "claude-opus-5-6", "--session", "r", "--role", "reviewer")
    assert "SecretStatement" not in json.dumps(got["ontology"]) and "Sealed" in got["ontology"]["claim"]
    blind = _cli(cfg, "submit-blind", got["lease"]["id"], "--reconstruction", "It says that something holds for all c.")
    assert "SecretStatement" in json.dumps(blind["ontology"])


def test_logging_a_dead_end_offers_lessons_from_other_problems_by_name_only(desk, other):
    lesson = _propose(*other, [_fail(other[1], "C1")])
    cfg, db = desk
    db.create_task(role="author", title="Prove", claim_id="C1")
    lease = db.claim_next_task(**ME, session_id="s", claim_id="C1")["lease"]["id"]
    got = _cli(cfg, "fail", lease, "--model", "m", "--pattern", "p", "--strategy", "s", "--breaks-at", "b")
    assert got["open_lessons"] == [{"id": lesson["id"], "name": lesson["name"], "status": "proposed"}]
    res = _cli(cfg, "ontology", "support", lesson["id"], "--failure", str(got["id"]), "--by", "s")
    assert res["problems"] == ["one", "two"]


def test_agents_cannot_decide_on_lessons(desk):
    web = "curl -X POST localhost:8765/api/ontology/lessons/G1/approve"
    for command in ("mathdesk ontology approve G1 --by x", "mathdesk ontology reject G1 --by x", web):
        ok, why = check_tool_use(*desk, tool_name="Bash", tool_input={"command": command})
        assert not ok and "Only a person" in why


def test_search_needs_every_word_and_covers_all_three_kinds(desk):
    cfg, db = desk
    _propose(cfg, db, [_fail(db, "C1", strategy="contract a path")])
    assert [f["claim"] for f in search(cfg, db, "path contract")["dead_ends"]] == ["C1"]
    assert search(cfg, db, "path zebra")["dead_ends"] == []
    assert [x["name"] for x in search(cfg, db, "direction")["lessons"]] == ["Check the direction"]
    assert [c["claim"] for c in search(cfg, db, "claim c3")["claims"]] == ["C3"]


@pytest.mark.parametrize(
    ("raw", "nice"),
    [
        ("LE.le n 2", "n ≤ 2"),
        ("∀ (v : V n), Membership.mem w v", "∀ (v : V n), v ∈ w"),
        ("Eq (Finset.sum U fun k => w k) 1", "(Finset.sum U fun k => w k) = 1"),
        ("Exists fun J => And (S J) (LE.le 0 1)", "∃ J, (S J) ∧ (0 ≤ 1)"),
        ("broken ( text", "broken ( text"),
    ],
)
def test_statements_are_readable(raw, nice):
    assert readable(raw) == nice


def _intent(cfg, summary, session="a", claim="C1"):
    return _cli(cfg, "intent", summary, "--model", "claude-opus-5-6", "--session", session, "--claim", claim)["ontology"]


def test_announcing_a_plan_returns_dead_ends_like_it_and_who_is_nearby(desk):
    cfg, db = desk
    _saved_scan(cfg, [_hyp("htj", "Bound c", by=[("C2.small", "C2", ["LE.le n 2"])])])
    _fail(db, "C3", strategy="contract the longest path first")
    _fail(db, "C3", tag="other", strategy="split into cases")
    _intent(cfg, "Bound the large case", session="b", claim="C2")
    got = _intent(cfg, "Try to contract a longest path in the graph")
    assert [f["tried"] for f in got["similar_dead_ends"]] == ["contract the longest path first"]
    assert "do differently" in got["advice"]
    assert got["still_assumes"] == ["htj (partial): Bound c"]
    assert [w["claim"] for w in got["working_nearby"]] == ["C2"]
    assert "similar_dead_ends" not in _intent(cfg, "Something unrelated entirely")


def test_a_reviewer_announcing_a_plan_learns_nothing_before_the_blind_step(desk):
    cfg, db = desk
    _saved_scan(cfg, [_hyp("htj", "SecretStatement c")])
    db.create_task(role="reviewer", title="Review", claim_id="C1")
    _cli(cfg, "bootstrap", "--model", "claude-opus-5-6", "--session", "r", "--role", "reviewer")
    assert list(_intent(cfg, "SecretStatement review plan", session="r")) == ["claim"]


def test_planners_see_open_gaps_by_name_and_workers_are_reminded_to_log(desk):
    cfg, db = desk
    _saved_scan(cfg, [_hyp("htj", "SecretStatement c")])
    joined = _cli(cfg, "register", "--model", "claude-opus-5-6", "--session", "s", "--role", "strategist")
    for note in (joined["ontology"], _cli(cfg, "council", "read")["ontology"]):
        assert [(g["claim"], g["name"]) for g in note["open_gaps"]] == [("C1", "htj")]
        assert "SecretStatement" not in json.dumps(note)
        assert note["not_read"] == []  # C3 was not read, but it has no Lean file
    with db.transaction() as conn:
        conn.execute("UPDATE claims SET lean_file = 'All.lean' WHERE id = 'C3'")
    assert _cli(cfg, "council", "read")["ontology"]["not_read"] == ["C3"]
    db.create_task(role="author", title="Prove", claim_id="C1")
    lease = db.claim_next_task(**ME, session_id="a", claim_id="C1")["lease"]["id"]
    assert "Log it now" in _cli(cfg, "heartbeat", lease)["reminder"]


# --- corrections ---


def _refused(cfg, *args):
    res = CliRunner().invoke(app, [*args, "--repo", str(cfg.repo_path)])
    return res.exit_code == 1


def test_a_wrong_dead_end_can_be_corrected_and_the_earlier_text_is_kept(desk):
    cfg, db = desk
    n = _fail(db, "C1")
    lesson = _propose(cfg, db, [n])
    _cli(cfg, "fail-edit", str(n), "--by", "a", "--reason", "typo in the bound", "--breaks-at", "n = 5")
    assert db.list_failures()[0]["breaks_at"] == "n = 5" and db.list_failures()[0]["strategy"] == "reduce it"
    assert json.loads(db.list_failure_edits()[0]["before_json"])["breaks_at"] == "n = 3"
    assert LessonStore().get(lesson["id"])["evidence"][0]["breaks_at"] == "n = 5"
    assert "typo in the bound" in (cfg.vault_path / "_Failures.md").read_text()


def test_a_withdrawn_dead_end_no_longer_reaches_agents_or_backs_a_lesson(desk):
    cfg, db = desk
    n, kept = _fail(db, "C1", strategy="contract a path"), _fail(db, "C1", strategy="split cases")
    lesson = _propose(cfg, db, [n, kept])
    _cli(cfg, "fail-edit", str(n), "--by", "a", "--reason", "it works after all", "--withdraw")
    assert [f["tried"] for f in agent_slice(cfg, db, "C1")["dead_ends_here"]] == ["split cases"]
    assert db.get_metrics_summary()["total_failures"] == 1
    assert [e["failure_id"] for e in LessonStore().get(lesson["id"])["evidence"]] == [kept]
    assert "contract a path" not in (cfg.vault_path / "_Failures.md").read_text()


def test_a_correction_needs_a_reason_and_something_to_change(desk):
    cfg, db = desk
    n = str(_fail(db, "C1"))
    assert _refused(cfg, "fail-edit", n, "--by", "a", "--reason", "x")
    assert _refused(cfg, "fail-edit", n, "--by", "a", "--reason", " ", "--strategy", "y")
    assert _refused(cfg, "fail-edit", n, "--by", "a", "--reason", "x", "--strategy", " ")
    assert _refused(cfg, "fail-edit", n, "--by", "a", "--reason", "x", "--strategy", "y", "--withdraw")
    assert _refused(cfg, "fail-edit", "99", "--by", "a", "--reason", "x", "--withdraw")
    assert db.list_failure_edits() == []


def test_older_desks_keep_their_dead_ends(desk):
    cfg, db = desk
    _fail(db, "C1")
    with db.transaction() as conn:
        conn.execute("ALTER TABLE failures DROP COLUMN withdrawn")
    assert len(DeskDB(cfg.db_path).list_failures()) == 1


def test_only_the_proposer_can_revise_a_lesson_and_only_until_it_is_decided(desk):
    cfg, db = desk
    store = LessonStore()
    lesson = _propose(cfg, db, [_fail(db, "C1")])
    n, by = lesson["id"], lesson["proposed_by"]
    assert store.revise(n, by=by, lesson="Test it first.")["lesson"] == "Test it first."
    for bad in ({"by": "someone else", "lesson": "y"}, {"by": by, "lesson": " "}, {"by": by}):
        with pytest.raises(LessonError):
            store.revise(n, **bad)
    assert store.revise(n, by=by, withdraw=True)["status"] == "rejected"
    with pytest.raises(LessonError, match="Only a person"):
        store.revise(n, by=by, lesson="z")


def test_claims_without_lean_are_not_reported_as_unread(desk):
    cfg, db = desk
    _saved_scan(cfg, [])
    assert build_local(cfg, db)["claims"]["C3"]["reads"] == "no lean"
    assert "no Lean proof" in agent_slice(cfg, db, "C3")["claim"]["lean"]
    # Tied to Lean only by the headline table, and not compiled: that is unread.
    path = cfg.mathdesk_dir / "ontology/lean.json"
    scan_ = json.loads(path.read_text())
    path.write_text(json.dumps({**scan_, "skipped": [{"claim": "C3", "reason": "C3 is not compiled"}]}))
    assert build_local(cfg, db)["claims"]["C3"]["reads"] == "unread"


def test_submitting_without_dead_ends_gets_a_reminder(desk):
    cfg, db = desk
    for session, logs in (("a", False), ("b", True)):
        db.create_task(role="explorer", title="Look", claim_id="C3")
        lease = db.claim_next_task(**ME, session_id=session, claim_id="C3")["lease"]["id"]
        if logs:
            _cli(cfg, "fail", lease, "--model", "m", "--pattern", "p", "--strategy", "s", "--breaks-at", "b")
        res = _cli(cfg, "submit", lease, "--summary", "done", "--skip-obsidian-check")
        assert ("No dead ends were logged" in str(res.get("reminders"))) is not logs


# --- dashboard ---


def test_the_dashboard_shows_both_levels_and_decides_on_lessons(desk, other):
    cfg, db = desk
    _saved_scan(cfg, [_hyp("htj", "Bound c x")])
    _in_lean(db, "C3")
    lesson = _propose(cfg, db, [_fail(db, "C1")])["id"]
    client = TestClient(create_app(cfg))
    got = client.get("/api/ontology").json()
    assert got["local"]["claims"]["C1"]["reads"] == "conditional" and got["lessons"][0]["id"] == lesson
    assert client.get("/api/state").json()["ontology"] == {
        "scanned": True, "open_gaps": 1, "not_read": 1, "lessons_waiting": 0,
    }  # fmt: skip
    assert client.get("/api/hub").json()["lessons"][0]["id"] == lesson
    assert client.get("/api/ontology/slice/C1").json()["claim"]["still_assumes"][0]["name"] == "htj"
    assert client.get("/api/ontology/slice/nope").status_code == 404

    url = f"/api/ontology/lessons/{lesson}"
    refused = client.post(f"{url}/approve")
    assert refused.status_code == 400 and "2 problems" in refused.json()["detail"]
    LessonStore().support(other[1], "two", lesson, failure_ids=[_fail(other[1], "C2")], by="b")
    assert client.post(f"{url}/approve").json()["status"] == "approved"
    client.get("/api/ontology/slice/C1")
    assert LessonStore().get(lesson)["shown"] == 0  # looking at the page is not an agent being shown it
    assert client.post(f"{url}/delete").status_code == 422


def test_every_element_the_page_writes_to_exists():
    ids = set(re.findall(r'id="([\w-]+)"', DASHBOARD_HTML))
    used = set(re.findall(r"getElementById\('([\w-]+)'\)", DASHBOARD_HTML))
    assert used - ids == set()
    called = set(re.findall(r'on(?:click|change)="(?:event\.stopPropagation\(\); )?(\w+)\(', DASHBOARD_HTML))
    assert called - {"if"} - set(re.findall(r"function (\w+)\(", DASHBOARD_HTML)) == set()
