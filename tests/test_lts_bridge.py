"""LeftToSolve bridge against the documented desk protocol (join.txt / tools/oma.sh)."""

import httpx
import pytest

from mathdesk.bridges.lefttosolve import (
    complete_lts_problem,
    heartbeat_all_lts_leases,
    list_lts_leases,
    pull_next_problem,
    release_lts_problem,
)
from mathdesk.config import load_config
from mathdesk.db import DeskDB
from mathdesk.init_wizard import initialize_project

SKELETON = "theorem foo : True := by\n  trivial\n"


def assignment(pid="oeis-a1"):
    return {
        "lease": "secret-lease-token",
        "problem": {"id": pid, "title": "Foo", "fields": ["Combinatorics"], "page": "https://lefttosolve.com/p/x"},
        "file": f"proofs/{pid}.lean",
        "skeleton": SKELETON,
        "lastNote": 41,
    }


class Desk:
    """Records requests and replays canned answers per path."""

    def __init__(self, **answers):
        self.answers, self.requests = answers, []
        self.client = httpx.Client(transport=httpx.MockTransport(self.handle))

    def handle(self, request):
        self.requests.append(request)
        status, body = self.answers.get(request.url.path.rsplit("/", 1)[-1], (200, []))
        return httpx.Response(status, json=body)


@pytest.fixture
def project(tmp_path):
    initialize_project(
        project_name="L", project_slug="l", repo_root=tmp_path / "r", vault_project_dir=tmp_path / "v", mode="lefttosolve"
    )
    cfg = load_config(tmp_path / "r")
    cfg.lts_handle = "octocat"
    cfg.save()
    cfg = load_config(tmp_path / "r")
    return cfg, DeskDB(cfg.db_path)


def test_pull_sends_handle_and_reads_documented_shape(project):
    cfg, db = project
    desk = Desk(next=(200, assignment()))
    res = pull_next_problem(cfg, db, problem_id="oeis-a1", client=desk.client)
    params = desk.requests[0].url.params
    assert desk.requests[0].url.path == "/api/desk/next"
    assert (params["handle"], params["agent"], params["problem"]) == ("octocat", "mathdesk", "oeis-a1")
    assert res["problem_id"] == "oeis-a1" and res["domain_tag"] == "Combinatorics"
    assert (cfg.repo_path / "proofs/oeis-a1.lean").read_text() == SKELETON
    lease = list_lts_leases(db)[0]
    assert (lease["lease_token"], lease["last_note"]) == ("secret-lease-token", 41)


def test_pull_without_handle_makes_no_request(project):
    cfg, db = project
    cfg.lts_handle = ""
    desk = Desk(next=(200, assignment()))
    with pytest.raises(ValueError, match="lts_handle"):
        pull_next_problem(cfg, db, client=desk.client)
    assert desk.requests == []


def test_pull_surfaces_desk_refusal(project):
    cfg, db = project
    desk = Desk(next=(409, {"error": "proof_pending", "hint": "Take another problem."}))
    with pytest.raises(RuntimeError, match="proof_pending.*Take another"):
        pull_next_problem(cfg, db, client=desk.client)


@pytest.mark.parametrize("bad", [{}, {**assignment(), "lease": ""}, assignment("../../evil")])
def test_pull_rejects_malformed_assignment(project, bad):
    cfg, db = project
    with pytest.raises(ValueError, match="LeftToSolve API response"):
        pull_next_problem(cfg, db, client=Desk(next=(200, bad)).client)
    assert list_lts_leases(db) == []


@pytest.mark.parametrize(
    "answer,reported,stored",
    [
        ((200, {"last_note": 55}), "alive", "active"),
        ((500, {}), "error", "active"),
        ((410, {"status": "expired"}), "expired", "active"),
        ((410, {"status": "settled"}), "solved_upstream", "solved_upstream"),
    ],
)
def test_beat_reports_what_the_desk_said(project, answer, reported, stored):
    cfg, db = project
    desk = Desk(next=(200, assignment()), beat=answer)
    pull_next_problem(cfg, db, client=desk.client)
    before = list_lts_leases(db)[0]["last_beat_at"]
    assert heartbeat_all_lts_leases(cfg, db, client=desk.client)[0]["status"] == reported
    assert desk.requests[-1].url.params["since"] == "41"
    lease = list_lts_leases(db)[0]
    assert lease["status"] == stored
    assert lease["last_note"] == (55 if reported == "alive" else 41)
    if reported == "error":
        assert lease["last_beat_at"] == before


def test_submit_requires_gate2(project):
    cfg, db = project
    pull_next_problem(cfg, db, client=Desk(next=(200, assignment())).client)
    res = complete_lts_problem(cfg, db, "oeis-a1", run_lean_build=False)
    assert not res["submitted"] and "Gate 2" in res["error"]
    assert [c["status"] for c in db.list_claims()] == ["open"]


@pytest.mark.parametrize("code,stored", [(200, "released"), (500, "active")])
def test_release_follows_the_desk_answer(project, code, stored):
    cfg, db = project
    desk = Desk(next=(200, assignment()), release=(code, {}))
    pull_next_problem(cfg, db, client=desk.client)
    assert release_lts_problem(cfg, db, "oeis-a1", "too_hard", client=desk.client)["released"] is (code == 200)
    assert dict(desk.requests[-1].url.params) == {"lease": "secret-lease-token", "reason": "too_hard"}
    assert list_lts_leases(db)[0]["status"] == stored


def test_translation_check_pass_does_not_grant_gate2(project):
    cfg, db = project
    pull_next_problem(cfg, db, client=Desk(next=(200, assignment())).client)
    lease = db.claim_next_task(model_id="gemini", agent_harness="gemini-cli", session_id="g")["lease"]
    assert lease["role"] == "reviewer"
    db.submit_blind_reconstruction(lease["id"], "a reconstruction that is long enough to be accepted")
    db.submit_review_verdict(lease_id=lease["id"], verdict="pass")
    assert db.get_claim("LTS-oeis-a1")["status"] not in ("gate2_pass", "signed_off")
