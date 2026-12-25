"""The global ontology: lessons learned from recorded dead ends, shared by every project on this machine."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from mathdesk.db import DeskDB, iso
from mathdesk.hub import hub_root

PROBLEMS_NEEDED = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS lessons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    area TEXT NOT NULL,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    lesson TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'proposed',
    proposed_by TEXT NOT NULL,
    decided_by TEXT NOT NULL DEFAULT '',
    decided_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evidence (
    lesson_id INTEGER NOT NULL REFERENCES lessons(id),
    project TEXT NOT NULL,
    failure_id INTEGER NOT NULL,
    claim_id TEXT NOT NULL DEFAULT '',
    pattern_tag TEXT NOT NULL,
    breaks_at TEXT NOT NULL,
    logged_at TEXT NOT NULL,
    added_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (lesson_id, project, failure_id)
);
CREATE TABLE IF NOT EXISTS shown (
    lesson_id INTEGER NOT NULL REFERENCES lessons(id),
    project TEXT NOT NULL,
    lease_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (lesson_id, project, lease_id)
);
"""


class LessonError(ValueError):
    """The request breaks a rule about lessons."""


def _number(lesson_id: str) -> int:
    digits = str(lesson_id).upper().removeprefix("G")
    if not digits.isdigit():
        raise LessonError(f"not a lesson ID: {lesson_id}")
    return int(digits)


class LessonStore:
    """`~/.mathdesk/ontology.db`. Several servers write to it at once, so every change is one transaction."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or hub_root() / "ontology.db"

    @contextmanager
    def _open(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.executescript(_SCHEMA)
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @staticmethod
    def _failures(db: DeskDB, ids: list[int]) -> list[dict[str, Any]]:
        known = {f["id"]: f for f in db.list_failures()}
        unknown = [i for i in ids if i not in known]
        if unknown:
            raise LessonError(f"no such dead end on this desk: {', '.join(map(str, unknown))}")
        if not ids:
            raise LessonError("a lesson needs at least one recorded dead end as evidence")
        return [known[i] for i in dict.fromkeys(ids)]

    @staticmethod
    def _add(conn: sqlite3.Connection, lesson: int, project: str, failures: list[dict[str, Any]], by: str) -> None:
        conn.executemany(
            "INSERT OR IGNORE INTO evidence VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (lesson, project, f["id"], f["claim_id"] or "", f["pattern_tag"], f["breaks_at"], f["created_at"], by, iso())
                for f in failures
            ],
        )

    def propose(
        self, db: DeskDB, project: str, *, area: str, name: str, lesson: str, failure_ids: list[int], by: str
    ) -> dict[str, Any]:
        area, name, lesson = area.strip(), name.strip(), lesson.strip()
        if not (area and name and lesson):
            raise LessonError("a lesson needs an area, a name and the lesson itself")
        failures = self._failures(db, failure_ids)
        with self._open(write=True) as conn:
            old = conn.execute("SELECT id, status FROM lessons WHERE name = ?", (name,)).fetchone()
            if old:
                raise LessonError(f"G{old['id']} already has this name ({old['status']}). Add evidence to it instead.")
            cur = conn.execute(
                "INSERT INTO lessons (area, name, lesson, proposed_by, created_at) VALUES (?, ?, ?, ?, ?)",
                (area, name, lesson, by, iso()),
            )
            self._add(conn, cur.lastrowid, project, failures, by)
            new_id = cur.lastrowid
        return self.get(f"G{new_id}")

    def support(self, db: DeskDB, project: str, lesson_id: str, *, failure_ids: list[int], by: str) -> dict[str, Any]:
        found = self.get(lesson_id)
        if found["status"] == "rejected":
            raise LessonError(f"{found['id']} was rejected by {found['decided_by']}")
        failures = self._failures(db, failure_ids)
        with self._open(write=True) as conn:
            self._add(conn, _number(lesson_id), project, failures, by)
        return self.get(lesson_id)

    def revise(
        self, lesson_id: str, *, by: str, withdraw: bool = False,
        area: str | None = None, name: str | None = None, lesson: str | None = None,
    ) -> dict[str, Any]:  # fmt: skip
        """Let the proposer reword or withdraw a lesson that nobody has decided on yet."""
        changes = {k: v.strip() for k, v in (("area", area), ("name", name), ("lesson", lesson)) if v is not None}
        if withdraw == bool(changes):
            raise LessonError("give the new text, or withdraw the lesson, but not both")
        if not all(changes.values()):
            raise LessonError("a lesson needs an area, a name and the lesson itself")
        with self._open(write=True) as conn:
            n = _number(lesson_id)
            row = conn.execute("SELECT * FROM lessons WHERE id = ?", (n,)).fetchone()
            if not row:
                raise LessonError(f"no such lesson: {lesson_id}")
            if row["status"] != "proposed":
                raise LessonError(f"G{n} is already {row['status']}. Only a person can change it now.")
            if row["proposed_by"] != by.strip():
                raise LessonError(f"G{n} was proposed by {row['proposed_by']}, and only they can change it")
            clash = conn.execute("SELECT id FROM lessons WHERE name = ? AND id != ?", (changes.get("name", ""), n)).fetchone()
            if clash:
                raise LessonError(f"G{clash['id']} already has this name")
            if withdraw:
                changes = {"status": "rejected", "decided_by": f"{by.strip()} (withdrawn)", "decided_at": iso()}
            for col, value in changes.items():
                conn.execute(f"UPDATE lessons SET {col} = ? WHERE id = ?", (value, n))
        return self.get(lesson_id)

    def failure_edited(self, project: str, failure: dict[str, Any]) -> None:
        """Keep the evidence in step with a dead end that was corrected or withdrawn."""
        if not self.path.is_file():
            return
        with self._open(write=True) as conn:
            if failure["withdrawn"]:
                conn.execute("DELETE FROM evidence WHERE project = ? AND failure_id = ?", (project, failure["id"]))
            else:
                conn.execute(
                    "UPDATE evidence SET pattern_tag = ?, breaks_at = ? WHERE project = ? AND failure_id = ?",
                    (failure["pattern_tag"], failure["breaks_at"], project, failure["id"]),
                )

    def decide(self, lesson_id: str, *, approve: bool, by: str) -> dict[str, Any]:
        """A person's decision. Approval also needs evidence from enough different problems."""
        if not by.strip():
            raise LessonError("say who is deciding")
        with self._open(write=True) as conn:
            n = _number(lesson_id)
            if not conn.execute("SELECT 1 FROM lessons WHERE id = ?", (n,)).fetchone():
                raise LessonError(f"no such lesson: {lesson_id}")
            problems = conn.execute("SELECT count(DISTINCT project) FROM evidence WHERE lesson_id = ?", (n,)).fetchone()[0]
            if approve and problems < PROBLEMS_NEEDED:
                raise LessonError(f"needs dead ends from {PROBLEMS_NEEDED} problems, and has {problems}")
            conn.execute(
                "UPDATE lessons SET status = ?, decided_by = ?, decided_at = ? WHERE id = ?",
                ("approved" if approve else "rejected", by, iso(), n),
            )
        return self.get(lesson_id)

    def get(self, lesson_id: str) -> dict[str, Any]:
        n = _number(lesson_id)
        for lesson in self.list():
            if lesson["id"] == f"G{n}":
                return lesson
        raise LessonError(f"no such lesson: {lesson_id}")

    def list(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        with self._open() as conn:
            lessons = [dict(r) for r in conn.execute("SELECT * FROM lessons ORDER BY area COLLATE NOCASE, id")]
            evidence = [dict(r) for r in conn.execute("SELECT * FROM evidence ORDER BY project, failure_id")]
            shown = dict(conn.execute("SELECT lesson_id, count(*) FROM shown GROUP BY lesson_id").fetchall())
        for x in lessons:
            x["shown"] = shown.get(x["id"], 0)
            mine = [e for e in evidence if e["lesson_id"] == x["id"]]
            x["id"] = f"G{x['id']}"
            x["evidence"] = [{k: v for k, v in e.items() if k != "lesson_id"} for e in mine]
            x["problems"] = sorted({e["project"] for e in mine})
            # Dead ends that happened although the lesson was already approved.
            x["repeats"] = (
                sum(e["logged_at"] > x["decided_at"] for e in mine) if x["status"] == "approved" else 0
            )
        return lessons

    def record_shown(self, project: str, lease_id: str, lesson_ids: list[str]) -> None:
        if not lesson_ids:
            return
        with self._open(write=True) as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO shown VALUES (?, ?, ?, ?)",
                [(_number(i), project, lease_id, iso()) for i in lesson_ids],
            )

    def visible(self, project: str) -> list[dict[str, Any]]:
        """Lessons agents on this project may see: approved ones, and open ones it supplied evidence for."""
        return [
            x
            for x in self.list()
            if x["status"] == "approved" or (x["status"] == "proposed" and project in x["problems"])
        ]
