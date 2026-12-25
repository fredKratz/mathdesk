"""What agents and the dashboard see of the ontology."""

from __future__ import annotations

import re
from typing import Any

from mathdesk.config import ProjectConfig
from mathdesk.db import DeskDB
from mathdesk.ontology.lessons import PROBLEMS_NEEDED, LessonStore
from mathdesk.ontology.local import build_local, neighbours

MAX_LESSONS = 5
MAX_DEAD_ENDS = 6
SEALED = "Sealed until you submit your blind reconstruction. Then use `ontology_lookup` or `mathdesk ontology show`."


def _cut(text: str, limit: int = 240) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _lesson(x: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": x["id"], "area": x["area"], "name": x["name"], "lesson": x["lesson"],
        "seen": f"{len(x['evidence'])} dead ends in {len(x['problems'])} problem(s)",
        "approved": x["status"] == "approved",
    }  # fmt: skip


def _dead_end(f: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": f["id"], "claim": f["claim_id"] or "", "pattern": f["pattern_tag"], "tried": _cut(f["strategy"]),
        "broke": _cut(f["breaks_at"]), "still_useful": _cut(f["salvage"]),
    }  # fmt: skip


def _by(b: dict[str, Any]) -> str:
    text = b["theorem"] + (f", but only given: {_cut('; '.join(b['needs']))}" if b["needs"] else "")
    return text if b["passed"] else f"{text} ({b['claim']} has not passed a gate)"


def _claim_part(local: dict[str, Any], claim_id: str) -> dict[str, Any]:
    n = local["claims"][claim_id]
    near = neighbours(local, claim_id)
    out: dict[str, Any] = {"claim": claim_id, "title": n["title"], "status": n["status"], "branch": n["branch"]}
    if n["lean"] == "none":
        out["lean"] = "This claim has no Lean proof, so assumptions in its written argument are not tracked here."
    elif n["lean"] == "unread":
        out["lean"] = "Not read by the last scan. Check for unproved assumptions yourself."
    else:
        out["still_assumes"] = [
            {"name": g["name"], "statement": _cut(g["statement"], 400), "in": g["theorems"],
             "state": g["state"], "proved_by": [_by(b) for b in (g["closed_by"] or g["partly_by"])[:4]]}
            for g in n["gaps"] if g["state"] != "closed"
        ]  # fmt: skip
        out["assumptions_since_proved"] = [
            {"name": g["name"], "in": g["theorems"], "proved_by": [_by(b) for b in g["closed_by"][:2]]}
            for g in n["gaps"] if g["state"] == "closed"
        ]  # fmt: skip
        out["holds_only_if"] = [_cut(f"{x['theorem']}: {x['statement']}") for x in n["limits"][:8]]
        if n["not_found"]:
            names = _cut(", ".join(n["not_found"]))
            out["lean"] = f"Not found in the compiled file, or the name fits several theorems: {names}. Check what they assume yourself."
        elif n["lean"] == "changed":
            out["lean"] = "The claim's commit changed since the last scan, so this may be out of date."
    out["helps_close"] = [f"{c['name']} in {c['claim']}{'' if c['fully'] else ' (partly)'}" for c in n["closes"]]
    out["uses"] = [u["claim"] + (" (copied)" if u["copied"] else "") for u in n["uses"]]
    out["used_by"] = [u["claim"] for u in n["used_by"]]
    out["depends_on"] = n["depends_on"]
    out["working_nearby"] = [
        {"claim": i, "summary": _cut(w["summary"])} for i in near for w in local["claims"][i]["working"]
    ][:5]
    dead = [f for i in near for f in local["claims"][i]["dead_ends"]]
    out["dead_ends_nearby"] = [_dead_end(f) for f in dead[:MAX_DEAD_ENDS]]
    return {k: v for k, v in out.items() if v not in ([], "")}


def _pick_lessons(cfg: ProjectConfig, store: LessonStore, local: dict[str, Any], claim_id: str | None) -> list[dict]:
    """Lessons learned on this claim first, then on claims near it, then the best supported."""
    near = neighbours(local, claim_id) if claim_id else []

    def rank(x: dict[str, Any]) -> tuple:
        here = {e["claim_id"] for e in x["evidence"] if e["project"] == cfg.project_slug}
        close = 0 if claim_id in here else 1 if here & set(near) else 2
        return close, x["status"] != "approved", -len(x["evidence"])

    return sorted(store.visible(cfg.project_slug), key=rank)


def agent_slice(
    cfg: ProjectConfig, db: DeskDB, claim_id: str | None, *, lease: dict[str, Any] | None = None
) -> dict[str, Any]:
    """What an agent working on this claim should know. With a lease, records which lessons it was shown."""
    store = LessonStore()
    local = build_local(cfg, db)
    known = claim_id if claim_id in local["claims"] else None
    lessons = _pick_lessons(cfg, store, local, known)
    out: dict[str, Any] = {}
    if lease and lease["role"] == "reviewer" and not lease["blind_submitted"]:
        out["claim"] = SEALED
        # Which lessons fit this claim would give something away, so a reviewer gets the best supported.
        lessons = _pick_lessons(cfg, store, local, None)
    elif known:
        out["claim"] = _claim_part(local, known)
        out["dead_ends_here"] = [_dead_end(f) for f in local["claims"][known]["dead_ends"][:MAX_DEAD_ENDS]]
    elif not claim_id:
        out["open_gaps"] = [
            {"claim": i, "name": g["name"], "statement": _cut(g["statement"]), "state": g["state"]}
            for i, n in local["claims"].items() for g in n["gaps"] if g["state"] != "closed"
        ][:10]  # fmt: skip
    out["lessons"] = [_lesson(x) for x in lessons[:MAX_LESSONS]]
    if len(lessons) > MAX_LESSONS:
        out["more_lessons"] = len(lessons) - MAX_LESSONS
    if lease:
        store.record_shown(cfg.project_slug, lease["id"], [x["id"] for x in out["lessons"] if x["approved"]])
    return out


def open_lessons(cfg: ProjectConfig) -> list[dict[str, str]]:
    """Short list an agent can check a new dead end against. Includes lessons proposed on other problems, by
    name only, so that a second problem can support them."""
    return [
        {"id": x["id"], "name": x["name"], "status": x["status"]}
        for x in LessonStore().list()
        if x["status"] in ("approved", "proposed")
    ]


def search(cfg: ProjectConfig, db: DeskDB, query: str, limit: int = 12) -> dict[str, Any]:
    """Claims, dead ends and lessons that contain every word of the query."""
    words = query.lower().split()
    if not words:
        return {"claims": [], "dead_ends": [], "lessons": []}

    def hit(*parts: str) -> bool:
        text = " ".join(parts).lower()
        return all(w in text for w in words)

    local = build_local(cfg, db)
    claims = [
        {"claim": n["id"], "title": n["title"], "status": n["status"], "reads": n["reads"]}
        for n in local["claims"].values()
        if hit(n["id"], n["title"], n["branch"], *(g["statement"] for g in n["gaps"]))
    ]
    dead = [f for n in local["claims"].values() for f in n["dead_ends"]] + local["other_dead_ends"]
    dead = [_dead_end(f) for f in dead if hit(f["claim_id"] or "", f["pattern_tag"], f["strategy"], f["breaks_at"], f["salvage"])]
    lessons = [_lesson(x) for x in LessonStore().visible(cfg.project_slug) if hit(x["area"], x["name"], x["lesson"])]
    return {"claims": claims[:limit], "dead_ends": dead[:limit], "lessons": lessons[:limit]}


def overview(cfg: ProjectConfig, db: DeskDB) -> dict[str, Any]:
    """Everything the dashboard tab shows."""
    local = build_local(cfg, db)
    for i, n in local["claims"].items():
        n["near"] = neighbours(local, i)
    return {"local": local, "lessons": LessonStore().list()}


def summary(cfg: ProjectConfig, db: DeskDB) -> dict[str, Any]:
    """The few numbers the dashboard shows on every tab."""
    local = build_local(cfg, db)
    return {
        "scanned": bool(local["scanned_at"]),
        "open_gaps": sum(g["state"] != "closed" for n in local["claims"].values() for g in n["gaps"]),
        "not_read": sum(n["reads"] == "unread" for n in local["claims"].values()),
        "lessons_waiting": sum(
            x["status"] == "proposed" and len(x["problems"]) >= PROBLEMS_NEEDED for x in LessonStore().list()
        ),
    }


LOG_REMINDER = (
    "Has an approach broken since your last heartbeat? Log it now with `log_failure` or `mathdesk fail`, "
    "before you try the next one."
)
COMMON = frozenset("with that this from then when into using have which each every will prove proof claim lemma".split())


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]{4,}", text.lower())) - COMMON


def board_note(
    cfg: ProjectConfig, db: DeskDB, *, session_id: str, summary: str, claim_id: str | None = None
) -> dict[str, Any]:
    """What an agent should know at the moment it announces a plan: dead ends like it, and what is still open."""
    lease = next((x for x in db.get_active_leases() if x["session_id"] == session_id), None)
    if lease and lease["role"] == "reviewer" and not lease["blind_submitted"]:
        return {"claim": SEALED}
    local = build_local(cfg, db)
    plan = _words(summary)
    scored = []
    for f in [f for n in local["claims"].values() for f in n["dead_ends"]] + local["other_dead_ends"]:
        shared = plan & _words(f"{f['pattern_tag']} {f['strategy']} {f['breaks_at']}")
        if len(shared) >= 2:
            scored.append((f["claim_id"] == claim_id, len(shared), f))
    scored.sort(key=lambda x: x[:2], reverse=True)
    out: dict[str, Any] = {"similar_dead_ends": [_dead_end(f) for *_, f in scored[:3]]}
    if node := local["claims"].get(claim_id or ""):
        out["still_assumes"] = [
            f"{g['name']} ({g['state']}): {_cut(g['statement'])}" for g in node["gaps"] if g["state"] != "closed"
        ]
        out["working_nearby"] = [
            {"claim": i, "session": w["session"], "summary": _cut(w["summary"])}
            for i in [claim_id, *neighbours(local, claim_id)]
            for w in local["claims"][i]["working"] if w["session"] != session_id
        ][:5]  # fmt: skip
    out["lessons"] = [f"{x['id']}: {x['lesson']}" for x in _pick_lessons(cfg, LessonStore(), local, node and claim_id)[:3]]
    out = {k: v for k, v in out.items() if v}
    if "similar_dead_ends" in out:
        out["advice"] = "Say what you will do differently from these dead ends, or change the plan."
    return out


def desk_note(cfg: ProjectConfig, db: DeskDB) -> dict[str, Any]:
    """The open gaps and lessons, for planning. Gaps are named without their statements, which would unseal reviews."""
    claims = build_local(cfg, db)["claims"]
    return {
        "open_gaps": [
            {"claim": i, "name": g["name"], "state": g["state"], "partly_by": sorted({b["claim"] for b in g["partly_by"]})}
            for i, n in claims.items() for g in n["gaps"] if g["state"] != "closed"
        ],
        "not_read": [i for i, n in claims.items() if n["reads"] == "unread"],
        "lessons": open_lessons(cfg),
        "look_up": "`ontology_lookup` or `mathdesk ontology show <claim>`. Aim new tasks at open gaps, not at dead ends.",
    }  # fmt: skip
