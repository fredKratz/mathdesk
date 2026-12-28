"""Transactional SQLite Desk with provenance-enforced independence and atomicity."""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from mathdesk.models import TRANSLATION_CHECK_LABEL, ClaimStatus, Role, TaskStatus, Verdict, normalize_model_family


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or utcnow()).isoformat()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS claims (
    id TEXT PRIMARY KEY,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    lean_file TEXT NOT NULL DEFAULT '',
    lean_decls_json TEXT NOT NULL DEFAULT '[]',
    decl_hash TEXT NOT NULL DEFAULT '',
    commit_sha TEXT NOT NULL DEFAULT '',
    pr_number INTEGER,
    axioms_json TEXT NOT NULL DEFAULT '[]',
    depends_on_json TEXT NOT NULL DEFAULT '[]',
    human_signoff INTEGER NOT NULL DEFAULT 0,
    file_path TEXT NOT NULL DEFAULT '',
    track TEXT NOT NULL DEFAULT 'Main',
    polarity TEXT NOT NULL DEFAULT 'proves',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ontology_labels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    theorem TEXT NOT NULL,
    hypothesis TEXT NOT NULL,
    label TEXT NOT NULL,
    reason TEXT NOT NULL,
    set_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    claim_id TEXT,
    role TEXT NOT NULL,
    subkind TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 50,
    status TEXT NOT NULL DEFAULT 'open',
    current_tier INTEGER NOT NULL DEFAULT 1,
    max_tier INTEGER NOT NULL DEFAULT 3,
    handoff_digest TEXT NOT NULL DEFAULT '',
    last_model_family TEXT NOT NULL DEFAULT '',
    same_error_count INTEGER NOT NULL DEFAULT 0,
    last_error_hash TEXT NOT NULL DEFAULT '',
    turn_count INTEGER NOT NULL DEFAULT 0,
    last_error_lines INTEGER NOT NULL DEFAULT -1,
    target_commit TEXT NOT NULL DEFAULT '',
    allowed_paths_json TEXT NOT NULL DEFAULT '[]',
    exclude_models_json TEXT NOT NULL DEFAULT '[]',
    exclude_sessions_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (claim_id) REFERENCES claims(id)
);

CREATE TABLE IF NOT EXISTS leases (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    agent_harness TEXT NOT NULL,
    model_id TEXT NOT NULL,
    model_family TEXT NOT NULL,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    branch TEXT NOT NULL DEFAULT '',
    worktree_path TEXT NOT NULL DEFAULT '',
    allowed_paths_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'active',
    blind_submitted INTEGER NOT NULL DEFAULT 0,
    blind_reconstruction TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id)
);

CREATE TABLE IF NOT EXISTS provenance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id TEXT,
    task_id TEXT,
    lease_id TEXT,
    run_id TEXT,
    action TEXT NOT NULL,
    role TEXT NOT NULL,
    model_id TEXT NOT NULL,
    model_family TEXT NOT NULL,
    agent_harness TEXT NOT NULL,
    session_id TEXT NOT NULL,
    commit_sha TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id TEXT,
    lease_id TEXT,
    model_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'finding',
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id TEXT,
    lease_id TEXT,
    model_id TEXT NOT NULL,
    model_family TEXT NOT NULL,
    pattern_tag TEXT NOT NULL,
    strategy TEXT NOT NULL,
    breaks_at TEXT NOT NULL,
    lean_error TEXT NOT NULL DEFAULT '',
    salvage TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    withdrawn INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS failure_edits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    failure_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    before_json TEXT NOT NULL,
    reason TEXT NOT NULL,
    edited_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reviews (
    id TEXT PRIMARY KEY,
    claim_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    lease_id TEXT NOT NULL,
    reviewer_model TEXT NOT NULL,
    reviewer_family TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    blind_reconstruction TEXT NOT NULL,
    verdict TEXT NOT NULL,
    findings_json TEXT NOT NULL DEFAULT '[]',
    reproduced_commands TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eval_runs (
    id TEXT PRIMARY KEY,
    harness_version TEXT NOT NULL,
    tier TEXT NOT NULL,
    total INTEGER NOT NULL,
    passed INTEGER NOT NULL,
    failed INTEGER NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS harness_patches (
    id TEXT PRIMARY KEY,
    pattern_tag TEXT NOT NULL,
    title TEXT NOT NULL,
    diff_summary TEXT NOT NULL,
    target_file TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'proposed',
    eval_passed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS skill_versions (
    id TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    parent_version INTEGER,
    content TEXT NOT NULL,
    diff_summary TEXT NOT NULL DEFAULT '',
    rationale TEXT NOT NULL DEFAULT '',
    ops_count INTEGER NOT NULL DEFAULT 0,
    delta_chars INTEGER NOT NULL DEFAULT 0,
    val_passed INTEGER NOT NULL DEFAULT 0,
    val_total INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'candidate',
    optimizer_model TEXT NOT NULL DEFAULT 'system',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS council_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sender TEXT NOT NULL,
    model_family TEXT NOT NULL DEFAULT 'human',
    target_models TEXT NOT NULL DEFAULT 'all',
    claim_id TEXT,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS strategy_proposals (
    id TEXT PRIMARY KEY,
    proposer_model TEXT NOT NULL,
    proposer_family TEXT NOT NULL,
    focus_claim_id TEXT,
    title TEXT NOT NULL,
    rationale TEXT NOT NULL,
    proposed_claims_json TEXT NOT NULL DEFAULT '[]',
    proposed_tasks_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'proposed',
    created_at TEXT NOT NULL,
    proposer_session TEXT NOT NULL DEFAULT '',
    approved_by TEXT NOT NULL DEFAULT '',
    approved_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS session_compactions (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    model_id TEXT NOT NULL DEFAULT '',
    model_family TEXT NOT NULL DEFAULT '',
    leases_before INTEGER NOT NULL DEFAULT 0,
    context_tokens_before INTEGER NOT NULL DEFAULT 0,
    digest TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_compactions_session_ts ON session_compactions(session_id, created_at);

CREATE TABLE IF NOT EXISTS agent_sessions (
    session_id TEXT PRIMARY KEY,
    model_id TEXT NOT NULL,
    model_family TEXT NOT NULL,
    agent_harness TEXT NOT NULL,
    pinned_role TEXT NOT NULL DEFAULT 'auto',
    current_role TEXT NOT NULL DEFAULT '',
    current_claim_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'connected',
    last_seen_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lts_leases (
    problem_id TEXT PRIMARY KEY,
    claim_id TEXT NOT NULL,
    lease_token TEXT NOT NULL,
    domain_tag TEXT NOT NULL DEFAULT 'general',
    source_url TEXT NOT NULL DEFAULT '',
    statement_path TEXT NOT NULL DEFAULT '',
    last_note INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    last_beat_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS distilled_learnings (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    domain_tag TEXT NOT NULL DEFAULT 'general',
    pattern_tag TEXT NOT NULL,
    source_problems_json TEXT NOT NULL DEFAULT '[]',
    summary TEXT NOT NULL,
    target_artifact TEXT NOT NULL,
    eval_file TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'promoted',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS harness2_steps (
    id TEXT PRIMARY KEY,
    claim_id TEXT NOT NULL,
    phase TEXT NOT NULL,
    component TEXT NOT NULL,
    edit_kind TEXT NOT NULL DEFAULT 'domain',
    editor_model TEXT NOT NULL,
    rationale TEXT NOT NULL,
    content TEXT NOT NULL,
    probe_result TEXT NOT NULL DEFAULT '',
    probe_improved INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'proposed',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS intents (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    model_family TEXT NOT NULL,
    claim_id TEXT,
    target_scope TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS desk_controls (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    max_active_leases INTEGER NOT NULL DEFAULT 6,
    checkpoint_every_n_leases INTEGER NOT NULL DEFAULT 0,
    last_checkpoint_lease_count INTEGER NOT NULL DEFAULT 0,
    swarm_paused INTEGER NOT NULL DEFAULT 0,
    require_red_team INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quota_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    model_id TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    tier INTEGER NOT NULL DEFAULT 1,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_cached INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_quota_ledger_provider_time
    ON quota_ledger (provider, created_at);

CREATE TABLE IF NOT EXISTS followup_proposals (
    id TEXT PRIMARY KEY,
    proposer_session TEXT NOT NULL DEFAULT '',
    proposer_model TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL,
    subkind TEXT NOT NULL DEFAULT '',
    claim_id TEXT,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL
);
"""


class IndependenceError(PermissionError):
    """Raised when an agent attempts to violate reviewer/author independence."""


class AtomicityError(RuntimeError):
    """Raised when a concurrent or out-of-scope mutation violates atomicity."""


class DeskDB:
    """SQLite-backed operational desk with strict transaction isolation."""

    def __init__(
        self,
        db_path: Path,
        strict_cross_model: bool = False,
        lease_ttl_minutes: int = 30,
        review_backpressure_limit: int = 3,
        enforce_subagent_swarm: bool = True,
    ):
        self.db_path = Path(db_path)
        self.strict_cross_model = strict_cross_model
        self.lease_ttl_minutes = lease_ttl_minutes
        self.review_backpressure_limit = review_backpressure_limit
        self.enforce_subagent_swarm = enforce_subagent_swarm
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(SCHEMA_SQL)
            # Safe forward migration for existing desk.db files
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(claims)").fetchall()}
            if "track" not in cols:
                conn.execute("ALTER TABLE claims ADD COLUMN track TEXT NOT NULL DEFAULT 'Main'")
            if "polarity" not in cols:
                conn.execute("ALTER TABLE claims ADD COLUMN polarity TEXT NOT NULL DEFAULT 'proves'")
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(failures)").fetchall()}
            if "withdrawn" not in cols:
                conn.execute("ALTER TABLE failures ADD COLUMN withdrawn INTEGER NOT NULL DEFAULT 0")
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(strategy_proposals)").fetchall()}
            for col in ("proposer_session", "approved_by", "approved_at"):
                if col not in cols:
                    conn.execute(f"ALTER TABLE strategy_proposals ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
            task_cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            task_migrations = [
                ("subkind", "TEXT NOT NULL DEFAULT ''"),
                ("current_tier", "INTEGER NOT NULL DEFAULT 1"),
                ("max_tier", "INTEGER NOT NULL DEFAULT 3"),
                ("handoff_digest", "TEXT NOT NULL DEFAULT ''"),
                ("last_model_family", "TEXT NOT NULL DEFAULT ''"),
                ("same_error_count", "INTEGER NOT NULL DEFAULT 0"),
                ("last_error_hash", "TEXT NOT NULL DEFAULT ''"),
                ("turn_count", "INTEGER NOT NULL DEFAULT 0"),
                ("last_error_lines", "INTEGER NOT NULL DEFAULT -1"),
            ]
            for col, col_def in task_migrations:
                if col not in task_cols:
                    conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} {col_def}")
            comp_cols = {r["name"] for r in conn.execute("PRAGMA table_info(session_compactions)").fetchall()}
            if "context_tokens_before" not in comp_cols:
                conn.execute("ALTER TABLE session_compactions ADD COLUMN context_tokens_before INTEGER NOT NULL DEFAULT 0")
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            if conn.in_transaction:
                conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    # --- Claims ---

    def upsert_claim(
        self,
        claim_id: str,
        slug: str,
        title: str,
        *,
        status: str = ClaimStatus.OPEN,
        lean_file: str = "",
        lean_decls: list[str] | None = None,
        decl_hash: str = "",
        commit_sha: str = "",
        pr_number: int | None = None,
        axioms: list[str] | None = None,
        depends_on: list[str] | None = None,
        file_path: str = "",
        track: str = "Main",
        polarity: str = "proves",
    ) -> dict[str, Any]:
        """Insert or update a claim. Automatically detects decl_hash drift and marks stale."""
        now = iso()
        with self.transaction() as conn:
            existing = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
            effective_status = status
            human_signoff = existing["human_signoff"] if existing else 0

            # Cryptographic staleness: if decl_hash changed on a previously reviewed/signed claim, void it!
            if (
                existing
                and existing["decl_hash"]
                and decl_hash
                and existing["decl_hash"] != decl_hash
                and existing["status"] in (ClaimStatus.GATE2_PASS, ClaimStatus.SIGNED_OFF)
            ):
                effective_status = ClaimStatus.STALE
                human_signoff = 0

            conn.execute(
                """
                INSERT INTO claims (
                    id, slug, title, status, lean_file, lean_decls_json, decl_hash,
                    commit_sha, pr_number, axioms_json, depends_on_json, human_signoff,
                    file_path, track, polarity, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    slug=excluded.slug,
                    title=excluded.title,
                    status=excluded.status,
                    lean_file=excluded.lean_file,
                    lean_decls_json=excluded.lean_decls_json,
                    decl_hash=excluded.decl_hash,
                    commit_sha=excluded.commit_sha,
                    pr_number=excluded.pr_number,
                    axioms_json=excluded.axioms_json,
                    depends_on_json=excluded.depends_on_json,
                    human_signoff=excluded.human_signoff,
                    file_path=excluded.file_path,
                    track=excluded.track,
                    polarity=excluded.polarity,
                    updated_at=excluded.updated_at
                """,
                (
                    claim_id,
                    slug,
                    title,
                    str(effective_status),
                    lean_file,
                    json.dumps(lean_decls or []),
                    decl_hash,
                    commit_sha,
                    pr_number,
                    json.dumps(axioms or []),
                    json.dumps(depends_on or []),
                    human_signoff,
                    file_path,
                    track,
                    polarity,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
            return self._decode_claim(row)

    def get_claim(self, claim_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
            return self._decode_claim(row) if row else None
        finally:
            conn.close()

    def list_claims(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT * FROM claims ORDER BY id ASC").fetchall()
            return [self._decode_claim(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def _decode_claim(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["lean_decls"] = json.loads(d.pop("lean_decls_json"))
        d["axioms"] = json.loads(d.pop("axioms_json"))
        d["depends_on"] = json.loads(d.pop("depends_on_json"))
        d["human_signoff"] = bool(d["human_signoff"])
        return d

    # --- Tasks & Leases ---

    def create_task(
        self,
        role: str,
        title: str,
        *,
        claim_id: str | None = None,
        subkind: str = "",
        description: str = "",
        priority: int = 50,
        current_tier: int = 1,
        max_tier: int = 3,
        handoff_digest: str = "",
        last_model_family: str = "",
        target_commit: str = "",
        allowed_paths: list[str] | None = None,
        exclude_models: list[str] | None = None,
        exclude_sessions: list[str] | None = None,
    ) -> dict[str, Any]:
        task_id = f"T-{uuid.uuid4().hex[:8]}"
        now = iso()
        digest = handoff_digest[:2048]
        with self.transaction() as conn:
            if claim_id and not conn.execute("SELECT 1 FROM claims WHERE id = ?", (claim_id,)).fetchone():
                raise ValueError(f"Unknown claim: {claim_id}. Create it first with `mathdesk claim add`.")
            conn.execute(
                """
                INSERT INTO tasks (
                    id, claim_id, role, subkind, title, description, priority, status,
                    current_tier, max_tier, handoff_digest, last_model_family,
                    target_commit, allowed_paths_json, exclude_models_json,
                    exclude_sessions_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    claim_id,
                    str(role),
                    str(subkind or ""),
                    title,
                    description,
                    priority,
                    TaskStatus.OPEN,
                    max(1, int(current_tier)),
                    max(1, int(max_tier)),
                    digest,
                    normalize_model_family(last_model_family) if last_model_family else "",
                    target_commit,
                    json.dumps(allowed_paths or []),
                    json.dumps(exclude_models or []),
                    json.dumps(exclude_sessions or []),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._decode_task(row)

    def list_tasks(self, status: str | None = None) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            if status:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE status = ? ORDER BY priority DESC, created_at ASC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tasks ORDER BY priority DESC, created_at ASC"
                ).fetchall()
            return [self._decode_task(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def _decode_task(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["allowed_paths"] = json.loads(d.pop("allowed_paths_json"))
        d["exclude_models"] = json.loads(d.pop("exclude_models_json"))
        d["exclude_sessions"] = json.loads(d.pop("exclude_sessions_json"))
        return d

    @staticmethod
    def _close_session_if_idle(conn: sqlite3.Connection, session_id: str | None, now: str) -> None:
        """Mark an agent session 'closed' once it holds no active lease.

        bootstrap sets a session to 'working'; without this, finished agents stayed
        'working' forever and the roster counted every bootstrap ever made.
        """
        if not session_id:
            return
        still_active = conn.execute(
            "SELECT 1 FROM leases WHERE session_id = ? AND status = 'active' LIMIT 1",
            (session_id,),
        ).fetchone()
        if still_active:
            return
        conn.execute(
            "UPDATE agent_sessions SET status = 'closed', last_seen_at = ? "
            "WHERE session_id = ? AND status != 'closed'",
            (now, session_id),
        )

    def expire_stale_leases(self) -> int:
        now = iso()
        with self.transaction() as conn:
            stale = conn.execute(
                "SELECT id, task_id, session_id FROM leases WHERE status = 'active' AND expires_at < ?",
                (now,),
            ).fetchall()
            for row in stale:
                conn.execute("UPDATE leases SET status = 'expired' WHERE id = ?", (row["id"],))
                conn.execute(
                    "UPDATE tasks SET status = 'open', updated_at = ? WHERE id = ? AND status = 'leased'",
                    (now, row["task_id"]),
                )
                self._close_session_if_idle(conn, row["session_id"], now)
            return len(stale)

    def _check_independence(
        self,
        conn: sqlite3.Connection,
        task: dict[str, Any],
        model_family: str,
        session_id: str,
        *,
        allow_subagent_fallback: bool = False,
    ) -> str | None:
        """Return a rejection reason if (model_family, session_id) is ineligible, else None."""
        if session_id in task["exclude_sessions"]:
            return f"session {session_id} is excluded from task {task['id']}"
        enforce_cross_model = self.strict_cross_model and not allow_subagent_fallback
        if enforce_cross_model and model_family in task["exclude_models"]:
            return f"model family '{model_family}' is excluded from task {task['id']}"

        # Provenance-computed independence for Gate 2 reviews
        if task["role"] == Role.REVIEWER and task["claim_id"]:
            prov_rows = conn.execute(
                """
                SELECT model_family, session_id FROM provenance
                WHERE claim_id = ? AND action IN ('author_submit', 'push_gate1')
                """,
                (task["claim_id"],),
            ).fetchall()
            for pr in prov_rows:
                if pr["session_id"] == session_id:
                    return "reviewer cannot inherit or match the authoring session"
                if enforce_cross_model and pr["model_family"] == model_family:
                    return (
                        f"cross-model independence violated: '{model_family}' authored "
                        f"claim {task['claim_id']} and cannot perform Gate 2 review"
                    )
        return None

    def _get_controls_conn(self, conn: sqlite3.Connection) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM desk_controls WHERE id = 1").fetchone()
        if not row:
            now = iso()
            conn.execute(
                """
                INSERT OR IGNORE INTO desk_controls (
                    id, max_active_leases, checkpoint_every_n_leases,
                    last_checkpoint_lease_count, swarm_paused, require_red_team, updated_at
                ) VALUES (1, 6, 0, 0, 0, 1, ?)
                """,
                (now,),
            )
            row = conn.execute("SELECT * FROM desk_controls WHERE id = 1").fetchone()
        d = dict(row)
        total_leases = conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0]
        active_exec = conn.execute(
            "SELECT COUNT(*) FROM leases WHERE status = 'active' AND role != 'strategist'"
        ).fetchone()[0]
        since_cp = max(0, total_leases - int(d["last_checkpoint_lease_count"]))
        cp_limit = int(d["checkpoint_every_n_leases"])
        d["swarm_paused"] = bool(d["swarm_paused"])
        d["require_red_team"] = bool(d["require_red_team"])
        d["total_leases"] = total_leases
        d["active_exec_leases"] = active_exec
        d["leases_since_checkpoint"] = since_cp
        d["checkpoint_reached"] = cp_limit > 0 and since_cp >= cp_limit
        return d

    def get_controls(self) -> dict[str, Any]:
        with self.transaction() as conn:
            return self._get_controls_conn(conn)

    def update_controls(
        self,
        *,
        max_active_leases: int | None = None,
        checkpoint_every_n_leases: int | None = None,
        swarm_paused: bool | None = None,
        require_red_team: bool | None = None,
    ) -> dict[str, Any]:
        now = iso()
        with self.transaction() as conn:
            cur = self._get_controls_conn(conn)
            new_max = int(max_active_leases) if max_active_leases is not None else int(cur["max_active_leases"])
            new_cp = (
                int(checkpoint_every_n_leases)
                if checkpoint_every_n_leases is not None
                else int(cur["checkpoint_every_n_leases"])
            )
            new_paused = (1 if swarm_paused else 0) if swarm_paused is not None else (1 if cur["swarm_paused"] else 0)
            new_rt = (1 if require_red_team else 0) if require_red_team is not None else (1 if cur["require_red_team"] else 0)
            # When enabling checkpoint from 0 -> >0, anchor baseline at current total_leases so it doesn't immediately trip
            new_last_cp = int(cur["last_checkpoint_lease_count"])
            if checkpoint_every_n_leases is not None and int(cur["checkpoint_every_n_leases"]) == 0 and new_cp > 0:
                new_last_cp = int(cur["total_leases"])
            conn.execute(
                """
                UPDATE desk_controls
                SET max_active_leases = ?, checkpoint_every_n_leases = ?,
                    last_checkpoint_lease_count = ?, swarm_paused = ?,
                    require_red_team = ?, updated_at = ?
                WHERE id = 1
                """,
                (max(0, new_max), max(0, new_cp), new_last_cp, new_paused, new_rt, now),
            )
            return self._get_controls_conn(conn)

    def resume_checkpoint(self) -> dict[str, Any]:
        """Unpause the swarm and reset the checkpoint lease counter to the current total_leases."""
        now = iso()
        with self.transaction() as conn:
            cur = self._get_controls_conn(conn)
            conn.execute(
                """
                UPDATE desk_controls
                SET swarm_paused = 0, last_checkpoint_lease_count = ?, updated_at = ?
                WHERE id = 1
                """,
                (int(cur["total_leases"]), now),
            )
            return self._get_controls_conn(conn)

    def _maybe_trigger_checkpoint_strategy(self, conn: sqlite3.Connection) -> dict[str, Any] | None:
        """Every N leases, auto-queue a high-priority Strategist audit task without blocking workers."""
        ctrl = self._get_controls_conn(conn)
        if not ctrl["checkpoint_reached"]:
            return None
        now = iso()
        # Advance checkpoint baseline so the next audit triggers cleanly N leases later
        conn.execute(
            "UPDATE desk_controls SET last_checkpoint_lease_count = ?, updated_at = ? WHERE id = 1",
            (int(ctrl["total_leases"]), now),
        )
        # Deduplicate if an open/leased [CHECKPOINT] strategist review is already active
        existing = conn.execute(
            "SELECT * FROM tasks WHERE role = 'strategist' AND status IN ('open', 'leased') AND title LIKE '[CHECKPOINT] %' LIMIT 1"
        ).fetchone()
        if existing:
            return self._decode_task(existing)
        tid = f"T-{uuid.uuid4().hex[:8]}"
        n_leases = int(ctrl["checkpoint_every_n_leases"])
        title = f"[CHECKPOINT] Strategist & Red-Team Audit after {n_leases} leases (total: {ctrl['total_leases']})"
        desc = (
            "Periodic budget checkpoint triggered automatically. Audit all recent progress, Failure Wiki entries, "
            "and Claim DAG status. Post a concise Progress vs. Drift assessment to the Research Council, "
            "red-team any incremental tangents, and propose a focused course correction if needed."
        )
        conn.execute(
            """
            INSERT INTO tasks (
                id, claim_id, role, title, description, priority, status,
                target_commit, allowed_paths_json, exclude_models_json, exclude_sessions_json,
                created_at, updated_at
            ) VALUES (?, NULL, 'strategist', ?, ?, 98, 'open', '', '[]', '[]', '[]', ?, ?)
            """,
            (tid, title, desc, now, now),
        )
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        return self._decode_task(row)

    def _check_budget_controls(self, conn: sqlite3.Connection, task: dict[str, Any]) -> str | None:
        """Enforce live GUI Swarm Controls (manual pause switch & max concurrent execution leases)."""
        if task["role"] == Role.STRATEGIST:
            return None
        ctrl = self._get_controls_conn(conn)
        if ctrl["swarm_paused"]:
            return "swarm paused by human control switch; resume in dashboard to claim execution tasks"
        max_l = int(ctrl["max_active_leases"])
        if max_l > 0 and int(ctrl["active_exec_leases"]) >= max_l:
            return (
                f"concurrency cap reached ({ctrl['active_exec_leases']}/{max_l} active execution leases); "
                "wait for a worker to finish or raise max_active_leases in dashboard"
            )
        return None

    def _check_swarm_rules(
        self,
        conn: sqlite3.Connection,
        task: dict[str, Any],
        session_id: str,
    ) -> str | None:
        """Enforce Strategist delegation & 1-active-execution-lease-per-session swarm fan-out."""
        if not self.enforce_subagent_swarm:
            return None
        if task["role"] != Role.STRATEGIST:
            sess = conn.execute(
                "SELECT pinned_role FROM agent_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if sess and sess["pinned_role"] == Role.STRATEGIST:
                return (
                    f"swarm rule: strategist session '{session_id}' cannot claim execution role "
                    f"'{task['role']}' directly; spawn a fresh worker subagent with a unique --session ID"
                )
            active_exec = conn.execute(
                """
                SELECT id, role FROM leases
                WHERE session_id = ? AND status = 'active' AND role != 'strategist'
                """,
                (session_id,),
            ).fetchone()
            if active_exec:
                return (
                    f"swarm rule: session '{session_id}' already holds active {active_exec['role']} lease "
                    f"({active_exec['id']}); spawn a fresh subagent session for parallel work"
                )
        return None

    def _check_single_writer(self, conn: sqlite3.Connection, task: dict[str, Any]) -> str | None:
        """Enforce single-writer atomicity per claim (different claims work in separate git worktrees)."""
        if task["role"] not in (Role.AUTHOR, Role.POLICY_AUTHOR):
            return None
        if task["claim_id"]:
            active = conn.execute(
                """
                SELECT l.id FROM leases l
                JOIN tasks t ON l.task_id = t.id
                WHERE l.status = 'active' AND l.role IN ('author', 'policy_author')
                  AND t.claim_id = ?
                """,
                (task["claim_id"],),
            ).fetchone()
            if active:
                return f"claim {task['claim_id']} already has an active writer lease ({active['id']})"
        return None

    def claim_next_task(
        self,
        *,
        model_id: str,
        agent_harness: str,
        session_id: str,
        preferred_role: str | None = None,
        claim_id: str | None = None,
        task_id: str | None = None,
        branch: str = "",
        worktree_path: str = "",
        is_subagent: bool = False,
    ) -> dict[str, Any] | None:
        """Atomically select and lease the highest-priority eligible task."""
        self.expire_stale_leases()
        family = normalize_model_family(model_id)
        now = utcnow()
        expires = now + timedelta(minutes=self.lease_ttl_minutes)

        with self.transaction() as conn:
            query = "SELECT * FROM tasks WHERE status = 'open'"
            params: list[Any] = []
            if task_id:
                query += " AND id = ?"
                params.append(task_id)
            if preferred_role:
                query += " AND role = ?"
                params.append(preferred_role)
            if claim_id:
                query += " AND claim_id = ?"
                params.append(claim_id)
            query += " ORDER BY priority DESC, created_at ASC"

            candidates = [self._decode_task(r) for r in conn.execute(query, params).fetchall()]

            # Kanban Review Backpressure: when >= limit open reviews pile up and caller is eligible
            # for at least one review, prioritize reviews and pause handing out new author/explorer tasks.
            backpressure_active = False
            if not preferred_role and not task_id and self.review_backpressure_limit > 0:
                open_reviews = [
                    self._decode_task(r)
                    for r in conn.execute("SELECT * FROM tasks WHERE status = 'open' AND role = 'reviewer'").fetchall()
                ]
                eligible_reviews = [
                    r
                    for r in open_reviews
                    if self._check_independence(
                        conn, r, family, session_id, allow_subagent_fallback=is_subagent
                    )
                    is None
                ]
                if len(open_reviews) >= self.review_backpressure_limit and eligible_reviews:
                    backpressure_active = True
                    candidates = [c for c in candidates if c["role"] == Role.REVIEWER]

            chosen: dict[str, Any] | None = None
            last_reason: str | None = None

            for cand in candidates:
                budget_err = self._check_budget_controls(conn, cand)
                if budget_err:
                    last_reason = budget_err
                    continue
                ind_err = self._check_independence(
                    conn, cand, family, session_id, allow_subagent_fallback=is_subagent
                )
                if ind_err:
                    last_reason = ind_err
                    continue
                swarm_err = self._check_swarm_rules(conn, cand, session_id)
                if swarm_err:
                    last_reason = swarm_err
                    continue
                lock_err = self._check_single_writer(conn, cand)
                if lock_err:
                    last_reason = lock_err
                    continue
                chosen = cand
                break

            if chosen is None:
                if task_id and last_reason:
                    if "independence" in last_reason or "excluded" in last_reason or "session" in last_reason:
                        raise IndependenceError(last_reason)
                    raise AtomicityError(last_reason)
                return None

            lease_id = f"L-{uuid.uuid4().hex[:8]}"
            run_id = f"R-{uuid.uuid4().hex[:8]}"
            conn.execute(
                """
                INSERT INTO leases (
                    id, task_id, run_id, agent_harness, model_id, model_family,
                    session_id, role, branch, worktree_path, allowed_paths_json,
                    status, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                """,
                (
                    lease_id,
                    chosen["id"],
                    run_id,
                    agent_harness,
                    model_id,
                    family,
                    session_id,
                    chosen["role"],
                    branch,
                    worktree_path,
                    json.dumps(chosen["allowed_paths"]),
                    iso(now),
                    iso(expires),
                ),
            )
            conn.execute(
                "UPDATE tasks SET status = 'leased', updated_at = ? WHERE id = ?",
                (iso(now), chosen["id"]),
            )
            if chosen["claim_id"] and chosen["role"] == Role.AUTHOR:
                conn.execute(
                    "UPDATE claims SET status = 'in_progress', updated_at = ? WHERE id = ? AND status = 'open'",
                    (iso(now), chosen["claim_id"]),
                )
            conn.execute(
                """
                INSERT INTO provenance (
                    claim_id, task_id, lease_id, run_id, action, role,
                    model_id, model_family, agent_harness, session_id, created_at
                ) VALUES (?, ?, ?, ?, 'lease_acquired', ?, ?, ?, ?, ?, ?)
                """,
                (
                    chosen["claim_id"],
                    chosen["id"],
                    lease_id,
                    run_id,
                    chosen["role"],
                    model_id,
                    family,
                    agent_harness,
                    session_id,
                    iso(now),
                ),
            )

            lease_row = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            conn.execute(
                """
                INSERT INTO agent_sessions (
                    session_id, model_id, model_family, agent_harness, pinned_role,
                    current_role, current_claim_id, status, last_seen_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'working', ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    model_id=excluded.model_id,
                    model_family=excluded.model_family,
                    agent_harness=excluded.agent_harness,
                    current_role=excluded.current_role,
                    current_claim_id=excluded.current_claim_id,
                    status='working',
                    last_seen_at=excluded.last_seen_at
                """,
                (
                    session_id,
                    model_id,
                    family,
                    agent_harness,
                    preferred_role or "auto",
                    chosen["role"],
                    chosen["claim_id"] or "",
                    iso(now),
                    iso(now),
                ),
            )
            self._maybe_trigger_checkpoint_strategy(conn)
            return {
                "lease": self._decode_lease(lease_row),
                "task": chosen,
                "backpressure_active": backpressure_active,
                "failures": self._get_failures_conn(conn, chosen["claim_id"]),
                "notes": self._get_notes_conn(conn, chosen["claim_id"]),
                "active_intents": self._get_active_intents_conn(conn, chosen["claim_id"]),
            }

    def register_agent_session(
        self,
        *,
        session_id: str,
        model_id: str,
        agent_harness: str,
        pinned_role: str = "auto",
        status: str = "connected",
    ) -> dict[str, Any]:
        """Persist a connected agent session and its pinned role in DeskDB."""
        now = iso()
        family = normalize_model_family(model_id)
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO agent_sessions (
                    session_id, model_id, model_family, agent_harness, pinned_role,
                    current_role, current_claim_id, status, last_seen_at, created_at
                ) VALUES (?, ?, ?, ?, ?, '', '', ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    model_id=excluded.model_id,
                    model_family=excluded.model_family,
                    agent_harness=excluded.agent_harness,
                    pinned_role=excluded.pinned_role,
                    status=excluded.status,
                    last_seen_at=excluded.last_seen_at
                """,
                (session_id, model_id, family, agent_harness, pinned_role, status, now, now),
            )
            return dict(
                conn.execute("SELECT * FROM agent_sessions WHERE session_id = ?", (session_id,)).fetchone()
            )

    def set_agent_pinned_role(self, session_id: str, pinned_role: str) -> dict[str, Any]:
        now = iso()
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM agent_sessions WHERE session_id = ?", (session_id,)).fetchone()
            if not row:
                raise KeyError(f"Unknown agent session: {session_id}")
            conn.execute(
                "UPDATE agent_sessions SET pinned_role = ?, last_seen_at = ? WHERE session_id = ?",
                (pinned_role, now, session_id),
            )
            return dict(
                conn.execute("SELECT * FROM agent_sessions WHERE session_id = ?", (session_id,)).fetchone()
            )

    def reap_stale_sessions(self, idle_minutes: int = 15) -> dict[str, int]:
        """Expire overdue leases and mark idle/abandoned sessions without active leases as 'closed'."""
        expired_leases = self.expire_stale_leases()
        cutoff = iso(utcnow() - timedelta(minutes=idle_minutes))
        now = iso()
        closed_sessions = 0
        with self.transaction() as conn:
            rows = conn.execute(
                """
                SELECT s.session_id FROM agent_sessions s
                WHERE s.status != 'closed'
                  AND s.last_seen_at < ?
                  AND NOT EXISTS (
                      SELECT 1 FROM leases l
                      WHERE l.session_id = s.session_id AND l.status = 'active'
                  )
                """,
                (cutoff,),
            ).fetchall()
            for r in rows:
                conn.execute(
                    "UPDATE agent_sessions SET status = 'closed', last_seen_at = ? WHERE session_id = ?",
                    (now, r["session_id"]),
                )
                closed_sessions += 1
        return {"expired_leases": expired_leases, "closed_sessions": closed_sessions}

    def list_agent_sessions(self) -> list[dict[str, Any]]:
        self.reap_stale_sessions()
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM agent_sessions ORDER BY last_seen_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def list_recent_notes(self, limit: int = 40) -> list[dict[str, Any]]:
        """Return recent internal agent-to-agent notes (findings, handoffs, peer spawns, blockers)."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM notes ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_lease(self, lease_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            return self._decode_lease(row) if row else None
        finally:
            conn.close()

    def get_active_leases(self) -> list[dict[str, Any]]:
        self.expire_stale_leases()
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM leases WHERE status = 'active' ORDER BY created_at DESC"
            ).fetchall()
            return [self._decode_lease(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def _decode_lease(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["allowed_paths"] = json.loads(d.pop("allowed_paths_json"))
        d["blind_submitted"] = bool(d["blind_submitted"])
        return d

    def heartbeat(self, lease_id: str, since_note_id: int = 0) -> dict[str, Any]:
        now = utcnow()
        expires = now + timedelta(minutes=self.lease_ttl_minutes)
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            if not row:
                raise KeyError(f"Unknown lease: {lease_id}")
            if row["status"] != "active":
                return {"stop": True, "status": row["status"], "notes": []}
            conn.execute(
                "UPDATE leases SET expires_at = ? WHERE id = ?", (iso(expires), lease_id)
            )
            task = conn.execute("SELECT claim_id FROM tasks WHERE id = ?", (row["task_id"],)).fetchone()
            notes = self._get_notes_conn(conn, task["claim_id"] if task else None, since_id=since_note_id)
            preempt_hint = ""
            if row["role"] != Role.REVIEWER:
                open_reviews = [
                    self._decode_task(r)
                    for r in conn.execute("SELECT * FROM tasks WHERE status = 'open' AND role = 'reviewer'").fetchall()
                ]
                eligible = [
                    r
                    for r in open_reviews
                    if self._check_independence(conn, r, row["model_family"], row["session_id"]) is None
                ]
                if len(eligible) >= 2:
                    preempt_hint = (
                        f"{len(eligible)} Gate 2 review(s) waiting for {row['model_family']}; "
                        "checkpoint & release when at a clean stopping point."
                    )
            return {
                "stop": False,
                "expires_at": iso(expires),
                "notes": notes,
                "active_intents": self._get_active_intents_conn(conn, task["claim_id"] if task else None),
                "preempt_hint": preempt_hint,
            }

    # --- Agensh 1.5: Intent Broadcasts & Peer Sub-Task Spawning ---

    def _get_active_intents_conn(self, conn: sqlite3.Connection, claim_id: str | None = None) -> list[dict[str, Any]]:
        now = iso()
        if claim_id:
            rows = conn.execute(
                """
                SELECT * FROM intents
                WHERE status = 'active' AND expires_at >= ? AND (claim_id = ? OR claim_id IS NULL)
                ORDER BY created_at DESC LIMIT 20
                """,
                (now, claim_id),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM intents WHERE status = 'active' AND expires_at >= ? ORDER BY created_at DESC LIMIT 30",
                (now,),
            ).fetchall()
        return [dict(r) for r in rows]

    def broadcast_intent(
        self,
        *,
        session_id: str,
        model_id: str,
        summary: str,
        claim_id: str | None = None,
        target_scope: str = "",
        ttl_minutes: int = 30,
    ) -> dict[str, Any]:
        """Broadcast an agent's short-term exploration/proof intent so parallel peers avoid duplicating work."""
        now = utcnow()
        expires = now + timedelta(minutes=ttl_minutes)
        iid = f"INT-{uuid.uuid4().hex[:8]}"
        fam = normalize_model_family(model_id)
        with self.transaction() as conn:
            conn.execute(
                "UPDATE intents SET status = 'superseded' WHERE session_id = ? AND status = 'active'",
                (session_id,),
            )
            conn.execute(
                """
                INSERT INTO intents (
                    id, session_id, model_id, model_family, claim_id, target_scope,
                    summary, status, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                """,
                (iid, session_id, model_id, fam, claim_id, target_scope.strip(), summary.strip(), iso(now), iso(expires)),
            )
            return dict(conn.execute("SELECT * FROM intents WHERE id = ?", (iid,)).fetchone())

    def list_active_intents(self, claim_id: str | None = None) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            return self._get_active_intents_conn(conn, claim_id=claim_id)
        finally:
            conn.close()

    def spawn_peer_subtask(
        self,
        *,
        parent_lease_id: str,
        role: str,
        title: str,
        claim_id: str | None = None,
        description: str = "",
        priority: int = 78,
        max_open_peer_tasks_per_claim: int = 3,
    ) -> dict[str, Any]:
        """Allow any active worker to drop a bounded prerequisite sub-task onto the board for a peer subagent."""
        allowed_peer_roles = {Role.AUTHOR.value, Role.EXPLORER.value, Role.REVIEWER.value, Role.PROOF_WRITER.value}
        if role not in allowed_peer_roles:
            raise ValueError(f"Peer sub-tasks may only target roles in {sorted(allowed_peer_roles)}, got '{role}'.")
        now = iso()
        with self.transaction() as conn:
            lease = conn.execute("SELECT * FROM leases WHERE id = ? AND status = 'active'", (parent_lease_id,)).fetchone()
            if not lease:
                raise PermissionError(f"Active lease required to spawn peer sub-task (got '{parent_lease_id}').")
            parent_task = conn.execute("SELECT claim_id FROM tasks WHERE id = ?", (lease["task_id"],)).fetchone()
            eff_claim = claim_id or (parent_task["claim_id"] if parent_task else None)

            # Deduplicate identical open sub-task on the same claim
            dup = conn.execute(
                "SELECT * FROM tasks WHERE status = 'open' AND claim_id IS ? AND title = ?",
                (eff_claim, title.strip()),
            ).fetchone()
            if dup:
                return {"created": False, "deduplicated": True, "task": self._decode_task(dup)}

            # WIP cap per claim to prevent unbounded sub-task explosion
            if eff_claim:
                open_cnt = conn.execute(
                    "SELECT COUNT(*) FROM tasks WHERE status = 'open' AND claim_id = ? AND title LIKE '[PEER] %'",
                    (eff_claim,),
                ).fetchone()[0]
                if open_cnt >= max_open_peer_tasks_per_claim:
                    raise AtomicityError(
                        f"Peer sub-task WIP cap reached ({open_cnt}/{max_open_peer_tasks_per_claim}) for claim {eff_claim}."
                    )

            tid = f"T-{uuid.uuid4().hex[:8]}"
            tagged_title = title.strip() if title.strip().startswith("[PEER]") else f"[PEER] {title.strip()}"
            conn.execute(
                """
                INSERT INTO tasks (
                    id, claim_id, role, title, description, priority, status,
                    target_commit, allowed_paths_json, exclude_models_json, exclude_sessions_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'open', '', '[]', '[]', ?, ?, ?)
                """,
                (
                    tid,
                    eff_claim,
                    role,
                    tagged_title,
                    description.strip(),
                    priority,
                    json.dumps([lease["session_id"]]) if role == Role.REVIEWER else "[]",
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO notes (lease_id, claim_id, model_id, kind, content, created_at)
                VALUES (?, ?, ?, 'finding', ?, ?)
                """,
                (
                    parent_lease_id,
                    eff_claim,
                    lease["model_id"],
                    f"Spawned peer sub-task {tid} ({role}): {tagged_title}",
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
            return {"created": True, "deduplicated": False, "task": self._decode_task(row)}

    # --- Notes & Failure Wiki ---

    def add_note(
        self,
        *,
        lease_id: str | None,
        claim_id: str | None,
        model_id: str,
        kind: str,
        content: str,
    ) -> dict[str, Any]:
        now = iso()
        with self.transaction() as conn:
            if lease_id and not claim_id:
                row = conn.execute(
                    "SELECT t.claim_id FROM leases l JOIN tasks t ON l.task_id = t.id WHERE l.id = ?",
                    (lease_id,),
                ).fetchone()
                if row:
                    claim_id = row["claim_id"]
            cur = conn.execute(
                """
                INSERT INTO notes (claim_id, lease_id, model_id, kind, content, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (claim_id, lease_id, model_id, kind, content, now),
            )
            return dict(conn.execute("SELECT * FROM notes WHERE id = ?", (cur.lastrowid,)).fetchone())

    def log_failure(
        self,
        *,
        claim_id: str | None,
        lease_id: str | None,
        model_id: str,
        pattern_tag: str,
        strategy: str,
        breaks_at: str,
        lean_error: str = "",
        salvage: str = "",
    ) -> dict[str, Any]:
        now = iso()
        family = normalize_model_family(model_id)
        with self.transaction() as conn:
            if lease_id and not claim_id:
                row = conn.execute(
                    "SELECT t.claim_id FROM leases l JOIN tasks t ON l.task_id = t.id WHERE l.id = ?",
                    (lease_id,),
                ).fetchone()
                if row:
                    claim_id = row["claim_id"]
            cur = conn.execute(
                """
                INSERT INTO failures (
                    claim_id, lease_id, model_id, model_family, pattern_tag,
                    strategy, breaks_at, lean_error, salvage, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    claim_id,
                    lease_id,
                    model_id,
                    family,
                    pattern_tag,
                    strategy,
                    breaks_at,
                    lean_error,
                    salvage,
                    now,
                ),
            )
            return dict(conn.execute("SELECT * FROM failures WHERE id = ?", (cur.lastrowid,)).fetchone())

    def edit_failure(
        self, failure_id: int, *, by: str, reason: str, withdraw: bool = False, **changes: str | None
    ) -> dict[str, Any]:
        """Correct a dead end, or withdraw one that is wrong. The earlier text is kept in `failure_edits`."""
        changes = {k: v.strip() for k, v in changes.items() if v is not None}
        if unknown := set(changes) - {"pattern_tag", "strategy", "breaks_at", "salvage"}:
            raise ValueError(f"these cannot be edited: {', '.join(sorted(unknown))}")
        if not (by.strip() and reason.strip()):
            raise ValueError("say who is making the change, and why")
        if withdraw == bool(changes):
            raise ValueError("give the corrected text, or withdraw the entry, but not both")
        if blank := [k for k, v in changes.items() if not v and k != "salvage"]:
            raise ValueError(f"cannot be empty: {', '.join(blank)}")
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM failures WHERE id = ? AND withdrawn = 0", (failure_id,)).fetchone()
            if not row:
                raise ValueError(f"no such dead end on this desk: {failure_id}")
            conn.execute(
                "INSERT INTO failure_edits (failure_id, action, before_json, reason, edited_by, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (failure_id, "withdrawn" if withdraw else "corrected", json.dumps(dict(row)), reason.strip(), by.strip(), iso()),
            )
            for col, value in ({"withdrawn": 1} if withdraw else changes).items():
                conn.execute(f"UPDATE failures SET {col} = ? WHERE id = ?", (value, failure_id))
            return dict(conn.execute("SELECT * FROM failures WHERE id = ?", (failure_id,)).fetchone())

    def list_failure_edits(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM failure_edits ORDER BY id DESC").fetchall()]
        finally:
            conn.close()

    def list_failures(self, claim_id: str | None = None) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            return self._get_failures_conn(conn, claim_id)
        finally:
            conn.close()

    @staticmethod
    def _get_failures_conn(conn: sqlite3.Connection, claim_id: str | None) -> list[dict[str, Any]]:
        if claim_id:
            rows = conn.execute(
                "SELECT * FROM failures WHERE claim_id = ? AND withdrawn = 0 ORDER BY id DESC", (claim_id,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM failures WHERE withdrawn = 0 ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _get_notes_conn(
        conn: sqlite3.Connection, claim_id: str | None, since_id: int = 0
    ) -> list[dict[str, Any]]:
        if claim_id:
            rows = conn.execute(
                "SELECT * FROM notes WHERE claim_id = ? AND id > ? ORDER BY id ASC",
                (claim_id, since_id),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM notes WHERE id > ? ORDER BY id ASC", (since_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    # --- Submission, Push Gate, Sealed Blind Review, and Human Sign-Off ---

    def release_lease(self, lease_id: str, handoff: str) -> dict[str, Any]:
        if not handoff or len(handoff.strip()) < 10:
            raise ValueError("Releasing a lease requires a meaningful handoff note (>= 10 chars).")
        now = iso()
        with self.transaction() as conn:
            lease = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            if not lease:
                raise KeyError(f"Unknown lease: {lease_id}")
            task = conn.execute("SELECT * FROM tasks WHERE id = ?", (lease["task_id"],)).fetchone()
            conn.execute("UPDATE leases SET status = 'released' WHERE id = ?", (lease_id,))
            conn.execute(
                "UPDATE tasks SET status = 'open', updated_at = ? WHERE id = ?",
                (now, lease["task_id"]),
            )
            conn.execute(
                """
                INSERT INTO notes (claim_id, lease_id, model_id, kind, content, created_at)
                VALUES (?, ?, ?, 'handoff', ?, ?)
                """,
                (task["claim_id"], lease_id, lease["model_id"], handoff.strip(), now),
            )
            self._close_session_if_idle(conn, lease["session_id"], now)
            return {"lease_id": lease_id, "status": "released", "task_reopened": task["id"]}

    def submit_author_outcome(
        self,
        *,
        lease_id: str,
        commit_sha: str,
        summary: str,
        axioms: list[str] | None = None,
        decl_hash: str = "",
        gate1_passed: bool | None = True,
        auto_queue_review: bool = True,
        gate: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record a submission. `gate1_passed=None` means no gate applied: review it, but do not mark gate1_pass."""
        now = iso()
        with self.transaction() as conn:
            lease = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            if not lease or lease["status"] != "active":
                raise AtomicityError(f"Lease {lease_id} is not active.")
            task = conn.execute("SELECT * FROM tasks WHERE id = ?", (lease["task_id"],)).fetchone()
            claim_id = task["claim_id"]

            conn.execute("UPDATE leases SET status = 'submitted' WHERE id = ?", (lease_id,))
            self._close_session_if_idle(conn, lease["session_id"], now)
            conn.execute(
                "UPDATE tasks SET status = 'completed', updated_at = ? WHERE id = ?",
                (now, task["id"]),
            )
            conn.execute(
                """
                INSERT INTO provenance (
                    claim_id, task_id, lease_id, run_id, action, role,
                    model_id, model_family, agent_harness, session_id, commit_sha, details_json, created_at
                ) VALUES (?, ?, ?, ?, 'author_submit', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    claim_id,
                    task["id"],
                    lease_id,
                    lease["run_id"],
                    lease["role"],
                    lease["model_id"],
                    lease["model_family"],
                    lease["agent_harness"],
                    lease["session_id"],
                    commit_sha,
                    json.dumps({"summary": summary, "gate1_passed": gate1_passed, "gate": gate}),
                    now,
                ),
            )
            review_task_id: str | None = None
            if claim_id and gate1_passed is not False:
                if gate1_passed:
                    conn.execute(
                        """
                        UPDATE claims SET status = 'gate1_pass', commit_sha = ?,
                            axioms_json = ?, decl_hash = CASE WHEN ? != '' THEN ? ELSE decl_hash END,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (commit_sha, json.dumps(axioms or []), decl_hash, decl_hash, now, claim_id),
                    )
                if auto_queue_review and lease["role"] in (Role.AUTHOR, Role.POLICY_AUTHOR):
                    review_task_id = f"T-{uuid.uuid4().hex[:8]}"
                    conn.execute(
                        """
                        INSERT INTO tasks (
                            id, claim_id, role, title, description, priority, status,
                            target_commit, allowed_paths_json, exclude_models_json,
                            exclude_sessions_json, created_at, updated_at
                        ) VALUES (?, ?, 'reviewer', ?, ?, 90, 'open', ?, '[]', ?, ?, ?, ?)
                        """,
                        (
                            review_task_id,
                            claim_id,
                            f"Gate 2 independent review for {claim_id} @ {commit_sha[:7]}",
                            f"Perform sealed blind reconstruction and verification for {claim_id}.",
                            commit_sha,
                            json.dumps([lease["model_family"]]),
                            json.dumps([lease["session_id"]]),
                            now,
                            now,
                        ),
                    )
            return {
                "lease_id": lease_id,
                "status": "submitted",
                "claim_id": claim_id,
                "review_task_id": review_task_id,
            }

    def latest_author_submission(self, claim_id: str) -> dict[str, Any] | None:
        """Newest author submission on a claim: its details, ID and commit. None if no author has submitted.

        If the submission was gated afterwards, `gate` is that later record.
        """
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT id, commit_sha, details_json FROM provenance
                WHERE claim_id = ? AND action = 'author_submit' AND role = 'author'
                ORDER BY id DESC LIMIT 1
                """,
                (claim_id,),
            ).fetchone()
            if not row:
                return None
            details = json.loads(row["details_json"] or "{}")
            for later in conn.execute(
                "SELECT details_json FROM provenance WHERE claim_id = ? AND action = 'gate_record' ORDER BY id",
                (claim_id,),
            ):
                record = json.loads(later["details_json"])
                if record["submission_id"] == row["id"]:
                    details["gate"] = record["gate"]
            return {**details, "id": row["id"], "commit_sha": row["commit_sha"]}
        finally:
            conn.close()

    @staticmethod
    def _audit(conn: sqlite3.Connection, claim_id: str, action: str, by: str, commit: str, details: dict[str, Any]) -> None:
        """Provenance row for a change made outside any lease."""
        conn.execute(
            """
            INSERT INTO provenance (
                claim_id, action, role, model_id, model_family, agent_harness, session_id,
                commit_sha, details_json, created_at
            ) VALUES (?, ?, 'maintenance', ?, '', 'cli', '', ?, ?, ?)
            """,
            (claim_id, action, by, commit, json.dumps({**details, "by": by}), iso()),
        )

    def record_gate(self, claim_id: str, *, submission_id: int, gate: dict[str, Any], by: str) -> str:
        """Attach an accepted gate run to an earlier submission. Returns the claim's status."""
        if gate["verdict"] != "accepted":
            raise ValueError("Only an accepted gate run can be recorded.")
        with self.transaction() as conn:
            claim = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
            before = {k: claim[k] for k in ("status", "commit_sha", "axioms_json")}
            self._audit(
                conn, claim_id, "gate_record", by, gate["commit"],
                {"submission_id": submission_id, "gate": gate, "from": before},
            )  # fmt: skip
            # A reviewed claim, or one being worked on again, keeps its status.
            if claim["status"] not in (ClaimStatus.OPEN, ClaimStatus.GATE1_PASS):
                return str(claim["status"])
            conn.execute(
                "UPDATE claims SET status = 'gate1_pass', commit_sha = ?, axioms_json = ?, updated_at = ? WHERE id = ?",
                (gate["commit"], json.dumps(gate["axioms"]), iso(), claim_id),
            )
            return str(ClaimStatus.GATE1_PASS)

    def set_claim_status(self, claim_id: str, status: str, *, reason: str, by: str) -> dict[str, Any]:
        """Correct a wrong status, with an audit record. It can restore a review's result but never grant one."""
        if not reason.strip() or not by.strip():
            raise ValueError("A reason and a name are required.")
        with self.transaction() as conn:
            claim = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
            if not claim:
                raise ValueError(f"Unknown claim: {claim_id}")
            if claim["status"] == ClaimStatus.SIGNED_OFF or claim["human_signoff"]:
                raise ValueError(f"{claim_id} is signed off by a human, so its status cannot be changed here.")
            commit, axioms, evidence = "", "[]", ""
            if status == ClaimStatus.GATE2_PASS:
                review = conn.execute(
                    """
                    SELECT r.* FROM reviews r LEFT JOIN tasks t ON t.id = r.task_id
                    WHERE r.claim_id = ? AND r.verdict != 'inconclusive' AND COALESCE(t.title, '') NOT LIKE ?
                    ORDER BY r.created_at DESC LIMIT 1
                    """,
                    (claim_id, f"%{TRANSLATION_CHECK_LABEL}%"),
                ).fetchone()
                if not review or review["verdict"] not in (Verdict.PASS, Verdict.PASS_WITH_FINDINGS):
                    raise ValueError(f"{claim_id} has no passing review as its latest result.")
                if not review["commit_sha"]:
                    raise ValueError(f"Review {review['id']} names no commit.")
                newer = conn.execute(
                    """
                    SELECT 1 FROM provenance WHERE claim_id = ? AND action = 'author_submit'
                    AND role = 'author' AND created_at > ?
                    """,
                    (claim_id, review["created_at"]),
                ).fetchone()
                if newer:
                    raise ValueError(f"The author submitted again after review {review['id']}, so it needs a new review.")
                commit, axioms, evidence = review["commit_sha"], claim["axioms_json"], review["id"]
            elif status not in (ClaimStatus.OPEN, ClaimStatus.EXPLORATORY, ClaimStatus.STALE):
                raise ValueError(
                    f"{status} cannot be set by hand. `mathdesk claim gate` gives gate1_pass, and only a human signs off."
                )
            before = {k: claim[k] for k in ("status", "commit_sha", "axioms_json")}
            self._audit(
                conn, claim_id, "status_change", by, commit,
                {"from": before, "to": status, "reason": reason.strip(), "review": evidence},
            )  # fmt: skip
            conn.execute(
                "UPDATE claims SET status = ?, commit_sha = ?, axioms_json = ?, updated_at = ? WHERE id = ?",
                (status, commit, axioms, iso(), claim_id),
            )
        return {"claim_id": claim_id, "from": before["status"], "to": status, "commit_sha": commit, "review": evidence}

    def submit_blind_reconstruction(self, lease_id: str, reconstruction: str) -> dict[str, Any]:
        """Phase 1 of Gate 2: record blind reconstruction before revealing vault intent."""
        if not reconstruction or len(reconstruction.strip()) < 20:
            raise ValueError("Blind reconstruction must be substantive (>= 20 chars).")
        with self.transaction() as conn:
            lease = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            if not lease or lease["status"] != "active":
                raise AtomicityError(f"Lease {lease_id} is not active.")
            if lease["role"] != Role.REVIEWER:
                raise PermissionError("Only reviewer leases can submit a blind reconstruction.")
            conn.execute(
                "UPDATE leases SET blind_submitted = 1, blind_reconstruction = ? WHERE id = ?",
                (reconstruction.strip(), lease_id),
            )
            task = conn.execute("SELECT * FROM tasks WHERE id = ?", (lease["task_id"],)).fetchone()
            claim = (
                self._decode_claim(
                    conn.execute("SELECT * FROM claims WHERE id = ?", (task["claim_id"],)).fetchone()
                )
                if task["claim_id"]
                else None
            )
            return {
                "lease_id": lease_id,
                "blind_submitted": True,
                "unsealed_claim": claim,
            }

    def submit_review_verdict(
        self,
        *,
        lease_id: str,
        verdict: str,
        findings: list[dict[str, str]] | None = None,
        reproduced_commands: str = "",
        gate: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Phase 2 of Gate 2: requires blind reconstruction first; records verdict & advances gate."""
        now = iso()
        findings = findings or []
        with self.transaction() as conn:
            lease = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            if not lease or lease["status"] != "active":
                raise AtomicityError(f"Lease {lease_id} is not active.")
            if lease["role"] != Role.REVIEWER:
                raise PermissionError("Only reviewer leases can submit a Gate 2 verdict.")
            if not lease["blind_submitted"]:
                raise PermissionError(
                    "Sealed review protocol violation: submit blind reconstruction first (`submit-blind`)."
                )
            task = conn.execute("SELECT * FROM tasks WHERE id = ?", (lease["task_id"],)).fetchone()
            claim_id = task["claim_id"]
            review_id = f"REV-{uuid.uuid4().hex[:8]}"

            conn.execute(
                """
                INSERT INTO reviews (
                    id, claim_id, task_id, lease_id, reviewer_model, reviewer_family,
                    commit_sha, blind_reconstruction, verdict, findings_json,
                    reproduced_commands, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    review_id,
                    claim_id or "",
                    task["id"],
                    lease_id,
                    lease["model_id"],
                    lease["model_family"],
                    task["target_commit"],
                    lease["blind_reconstruction"],
                    str(verdict),
                    json.dumps(findings),
                    reproduced_commands,
                    now,
                ),
            )
            conn.execute("UPDATE leases SET status = 'submitted' WHERE id = ?", (lease_id,))
            self._close_session_if_idle(conn, lease["session_id"], now)
            conn.execute(
                "UPDATE tasks SET status = 'completed', updated_at = ? WHERE id = ?",
                (now, task["id"]),
            )
            conn.execute(
                """
                INSERT INTO provenance (
                    claim_id, task_id, lease_id, run_id, action, role,
                    model_id, model_family, agent_harness, session_id, commit_sha, details_json, created_at
                ) VALUES (?, ?, ?, ?, 'gate2_review', 'reviewer', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    claim_id,
                    task["id"],
                    lease_id,
                    lease["run_id"],
                    lease["model_id"],
                    lease["model_family"],
                    lease["agent_harness"],
                    lease["session_id"],
                    task["target_commit"],
                    json.dumps({"verdict": str(verdict), "findings_count": len(findings), "gate": gate}),
                    now,
                ),
            )

            if claim_id:
                if verdict in (Verdict.PASS, Verdict.PASS_WITH_FINDINGS):
                    if TRANSLATION_CHECK_LABEL not in task["title"]:
                        conn.execute(
                            "UPDATE claims SET status = 'gate2_pass', updated_at = ? WHERE id = ?",
                            (now, claim_id),
                        )
                elif verdict == Verdict.CHANGES_REQUESTED:
                    conn.execute(
                        "UPDATE claims SET status = 'open', updated_at = ? WHERE id = ?",
                        (now, claim_id),
                    )
                    # Auto-queue a fix task excluding the reviewer from also self-reviewing later
                    fix_id = f"T-{uuid.uuid4().hex[:8]}"
                    conn.execute(
                        """
                        INSERT INTO tasks (
                            id, claim_id, role, title, description, priority, status,
                            target_commit, allowed_paths_json, exclude_models_json,
                            exclude_sessions_json, created_at, updated_at
                        ) VALUES (?, ?, 'author', ?, ?, 85, 'open', ?, '[]', '[]', ?, ?, ?)
                        """,
                        (
                            fix_id,
                            claim_id,
                            f"Address Gate 2 findings for {claim_id}",
                            json.dumps(findings),
                            task["target_commit"],
                            json.dumps([lease["session_id"]]),
                            now,
                            now,
                        ),
                    )

            return {
                "review_id": review_id,
                "claim_id": claim_id,
                "verdict": str(verdict),
                "findings": findings,
                "reviewer_model": lease["model_id"],
                "commit_sha": task["target_commit"],
                "blind_reconstruction": lease["blind_reconstruction"],
            }

    def human_signoff(self, claim_id: str) -> dict[str, Any]:
        """Gate 3: Human-only sign-off. Unlocks proof-writing when dependencies are signed off."""
        now = iso()
        with self.transaction() as conn:
            claim = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
            if not claim:
                raise KeyError(f"Unknown claim: {claim_id}")
            if claim["status"] not in (ClaimStatus.GATE2_PASS, ClaimStatus.SIGNED_OFF):
                raise PermissionError(
                    f"Claim {claim_id} is '{claim['status']}'; must pass Gate 2 independent review before Gate 3 sign-off."
                )
            conn.execute(
                "UPDATE claims SET human_signoff = 1, status = 'signed_off', updated_at = ? WHERE id = ?",
                (now, claim_id),
            )
            conn.execute(
                """
                INSERT INTO provenance (
                    claim_id, action, role, model_id, model_family,
                    agent_harness, session_id, commit_sha, created_at
                ) VALUES (?, 'human_signoff', 'human', 'human', 'human', 'human', 'human', ?, ?)
                """,
                (claim_id, claim["commit_sha"], now),
            )
            return self._decode_claim(
                conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
            )

    def record_eval_run(
        self, harness_version: str, tier: str, total: int, passed: int, failed: int, details: dict[str, Any]
    ) -> dict[str, Any]:
        run_id = f"EV-{uuid.uuid4().hex[:8]}"
        now = iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO eval_runs (id, harness_version, tier, total, passed, failed, details_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (run_id, harness_version, tier, total, passed, failed, json.dumps(details), now),
            )
            return dict(conn.execute("SELECT * FROM eval_runs WHERE id = ?", (run_id,)).fetchone())

    def get_metrics_summary(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            claims = [self._decode_claim(r) for r in conn.execute("SELECT * FROM claims").fetchall()]
            reviews = [dict(r) for r in conn.execute("SELECT * FROM reviews ORDER BY created_at DESC").fetchall()]
            failures = self._get_failures_conn(conn, None)
            eval_runs = [dict(r) for r in conn.execute("SELECT * FROM eval_runs ORDER BY created_at DESC LIMIT 20").fetchall()]
            pattern_counts: dict[str, int] = {}
            for f in failures:
                pattern_counts[f["pattern_tag"]] = pattern_counts.get(f["pattern_tag"], 0) + 1
            model_reviews: dict[str, dict[str, int]] = {}
            for r in reviews:
                fam = r["reviewer_family"]
                model_reviews.setdefault(fam, {"total": 0, "pass": 0, "changes_requested": 0})
                model_reviews[fam]["total"] += 1
                if r["verdict"] in ("pass", "pass_with_findings"):
                    model_reviews[fam]["pass"] += 1
                elif r["verdict"] == "changes_requested":
                    model_reviews[fam]["changes_requested"] += 1
            return {
                "claims_by_status": {
                    s: sum(1 for c in claims if c["status"] == s)
                    for s in [st.value for st in ClaimStatus]
                },
                "total_claims": len(claims),
                "total_reviews": len(reviews),
                "total_failures": len(failures),
                "failure_patterns": dict(sorted(pattern_counts.items(), key=lambda kv: -kv[1])),
                "model_reviews": model_reviews,
                "recent_eval_runs": eval_runs,
            }
        finally:
            conn.close()

    # --- Quota Ledger, Escalation, Progress Tracking & Follow-up Proposals (RFC v0.4) ---

    def set_claim_lean(
        self,
        claim_id: str,
        *,
        lean_file: str,
        lean_decls: list[str] | None = None,
        decl_hash: str = "",
    ) -> dict[str, Any]:
        """Record a claim's Lean file and target declarations inside a BEGIN IMMEDIATE transaction."""
        now = iso()
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone()
            if not row:
                raise KeyError(f"Unknown claim: {claim_id}")
            decls_json = json.dumps(lean_decls if lean_decls is not None else json.loads(row["lean_decls_json"]))
            new_hash = decl_hash or row["decl_hash"]
            conn.execute(
                "UPDATE claims SET lean_file = ?, lean_decls_json = ?, decl_hash = ?, updated_at = ? WHERE id = ?",
                (lean_file, decls_json, new_hash, now, claim_id),
            )
            return self._decode_claim(conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,)).fetchone())

    def record_quota_usage(
        self,
        provider: str,
        *,
        model_id: str = "",
        tokens_in: int = 0,
        tokens_cached: int = 0,
        tokens_out: int = 0,
        run_id: str = "",
        task_id: str = "",
        role: str = "",
        tier: int = 1,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        """Record provider token usage in quota_ledger inside BEGIN IMMEDIATE."""
        prov = normalize_model_family(provider)
        ts = created_at or iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO quota_ledger (
                    provider, model_id, run_id, task_id, role, tier,
                    tokens_in, tokens_cached, tokens_out, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    prov,
                    model_id,
                    run_id,
                    task_id,
                    role,
                    max(1, int(tier)),
                    max(0, int(tokens_in)),
                    max(0, int(tokens_cached)),
                    max(0, int(tokens_out)),
                    ts,
                ),
            )
            return dict(conn.execute("SELECT * FROM quota_ledger WHERE id = ?", (cur.lastrowid,)).fetchone())

    def get_quota_headroom(
        self,
        provider: str,
        *,
        limit_5h: int = 2_000_000,
        limit_7d: int = 20_000_000,
        soft_cap_pct: float = 0.80,
        now_dt: datetime | None = None,
    ) -> dict[str, Any]:
        """Compute rolling 5h and 7d effective token burn & remaining headroom for a provider."""
        prov = normalize_model_family(provider)
        now = now_dt or utcnow()
        cut_5h = iso(now - timedelta(hours=5))
        cut_7d = iso(now - timedelta(days=7))
        conn = self._connect()
        try:
            r5 = conn.execute(
                """
                SELECT COALESCE(SUM(tokens_in + tokens_out), 0) AS total,
                       COALESCE(SUM(tokens_cached), 0) AS cached
                FROM quota_ledger WHERE provider = ? AND created_at >= ?
                """,
                (prov, cut_5h),
            ).fetchone()
            r7 = conn.execute(
                """
                SELECT COALESCE(SUM(tokens_in + tokens_out), 0) AS total,
                       COALESCE(SUM(tokens_cached), 0) AS cached
                FROM quota_ledger WHERE provider = ? AND created_at >= ?
                """,
                (prov, cut_7d),
            ).fetchone()
        finally:
            conn.close()

        # Cached input tokens count at 0.1x effective quota weight
        used_5h = max(0.0, float(r5["total"]) - 0.9 * float(r5["cached"]))
        used_7d = max(0.0, float(r7["total"]) - 0.9 * float(r7["cached"]))
        pct_5h = (used_5h / limit_5h) if limit_5h > 0 else 0.0
        pct_7d = (used_7d / limit_7d) if limit_7d > 0 else 0.0
        burn_pct = max(pct_5h, pct_7d)
        headroom_pct = max(0.0, round(1.0 - burn_pct, 4))
        return {
            "provider": prov,
            "used_5h": int(used_5h),
            "limit_5h": int(limit_5h),
            "pct_5h": round(pct_5h, 4),
            "used_7d": int(used_7d),
            "limit_7d": int(limit_7d),
            "pct_7d": round(pct_7d, 4),
            "headroom_pct": headroom_pct,
            "soft_capped": burn_pct >= soft_cap_pct,
            "hard_capped": burn_pct >= 1.0,
        }

    def record_task_check_progress(
        self,
        task_id: str,
        *,
        error_hash: str,
        error_lines: int,
        turn_delta: int = 1,
    ) -> dict[str, Any]:
        """Track turn count, same-error streak, and error-line delta for progress-based stopping."""
        now = iso()
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                raise KeyError(f"Unknown task: {task_id}")
            prev_hash = row["last_error_hash"] or ""
            prev_count = int(row["same_error_count"] or 0)
            prev_lines = int(row["last_error_lines"] if row["last_error_lines"] is not None else -1)
            new_turns = int(row["turn_count"] or 0) + max(0, int(turn_delta))

            if not error_hash or error_lines == 0:
                new_same = 0
                progress_made = True
            else:
                new_same = (prev_count + 1) if (error_hash == prev_hash) else 1
                progress_made = prev_lines < 0 or error_lines < prev_lines

            conn.execute(
                """
                UPDATE tasks
                SET same_error_count = ?, last_error_hash = ?, turn_count = ?,
                    last_error_lines = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_same, error_hash, new_turns, int(error_lines), now, task_id),
            )
            return {
                "task_id": task_id,
                "turn_count": new_turns,
                "same_error_count": new_same,
                "last_error_hash": error_hash,
                "error_lines": int(error_lines),
                "progress_made": progress_made,
            }

    def escalate_task(
        self,
        task_id: str,
        *,
        handoff_digest: str,
        reason: str = "",
        lease_id: str | None = None,
        failed_model_family: str = "",
    ) -> dict[str, Any]:
        """Escalate a task to the next tier or terminate at blocked_needs_strategy (guaranteed finite)."""
        now = iso()
        digest = (handoff_digest or "").encode("utf-8")[:2048].decode("utf-8", errors="ignore")
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                raise KeyError(f"Unknown task: {task_id}")
            task = self._decode_task(row)
            if lease_id:
                lrow = conn.execute("SELECT session_id FROM leases WHERE id = ?", (lease_id,)).fetchone()
                conn.execute("UPDATE leases SET status = 'escalated' WHERE id = ?", (lease_id,))
                if lrow:
                    self._close_session_if_idle(conn, lrow["session_id"], now)

            cur_tier = int(task.get("current_tier", 1))
            max_tier = int(task.get("max_tier", 3))
            next_tier = cur_tier + 1
            fam = normalize_model_family(failed_model_family) if failed_model_family else task.get("last_model_family", "")

            if next_tier <= max_tier:
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'open', current_tier = ?, handoff_digest = ?,
                        last_model_family = ?, same_error_count = 0, last_error_hash = '',
                        turn_count = 0, updated_at = ?
                    WHERE id = ?
                    """,
                    (next_tier, digest, fam, now, task_id),
                )
                updated = self._decode_task(conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())
                return {"escalated": True, "blocked": False, "task": updated, "strategist_task": None, "reason": reason}

            # Exhausted all tiers -> deterministic terminal state blocked_needs_strategy + 1-shot strategist unblock
            conn.execute(
                """
                UPDATE tasks
                SET status = ?, handoff_digest = ?, last_model_family = ?,
                    same_error_count = 0, updated_at = ?
                WHERE id = ?
                """,
                (TaskStatus.BLOCKED_NEEDS_STRATEGY, digest, fam, now, task_id),
            )
            updated = self._decode_task(conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())

            # Deduplicate strategist unblock task for this blocked task
            existing_strat = conn.execute(
                "SELECT * FROM tasks WHERE role = 'strategist' AND status IN ('open', 'leased') AND title LIKE ? LIMIT 1",
                (f"%Unblock {task_id}%",),
            ).fetchone()
            if existing_strat:
                strat_task = self._decode_task(existing_strat)
            else:
                sid = f"T-{uuid.uuid4().hex[:8]}"
                conn.execute(
                    """
                    INSERT INTO tasks (
                        id, claim_id, role, subkind, title, description, priority, status,
                        current_tier, max_tier, handoff_digest, last_model_family,
                        target_commit, allowed_paths_json, exclude_models_json,
                        exclude_sessions_json, created_at, updated_at
                    ) VALUES (?, ?, 'strategist', 'unblock', ?, ?, 95, 'open', 1, 3, ?, '', '', '[]', '[]', '[]', ?, ?)
                    """,
                    (
                        sid,
                        task["claim_id"],
                        f"Unblock {task_id}: {task['title'][:80]}",
                        f"Task {task_id} exhausted all {max_tier} tiers ({reason}). Inspect handoff_digest and decompose or pivot.",
                        digest,
                        now,
                        now,
                    ),
                )
                strat_task = self._decode_task(conn.execute("SELECT * FROM tasks WHERE id = ?", (sid,)).fetchone())
            return {
                "escalated": False,
                "blocked": True,
                "task": updated,
                "strategist_task": strat_task,
                "reason": reason,
            }

    def propose_followup(
        self,
        *,
        role: str,
        reason: str,
        claim_id: str | None = None,
        subkind: str = "",
        proposer_session: str = "",
        proposer_model: str = "",
    ) -> dict[str, Any]:
        """Queue a lightweight follow-up work proposal for the next stateless strategist pass."""
        if not reason.strip():
            raise ValueError("Proposal reason cannot be empty.")
        pid = f"FP-{uuid.uuid4().hex[:8]}"
        now = iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO followup_proposals (
                    id, proposer_session, proposer_model, role, subkind, claim_id, reason, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (pid, proposer_session, proposer_model, str(role), str(subkind or ""), claim_id, reason.strip(), now),
            )
            return dict(conn.execute("SELECT * FROM followup_proposals WHERE id = ?", (pid,)).fetchone())

    def list_followup_proposals(self, status: str | None = "pending") -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            if status:
                rows = conn.execute(
                    "SELECT * FROM followup_proposals WHERE status = ? ORDER BY created_at ASC", (status,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM followup_proposals ORDER BY created_at ASC").fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_leases_since_last_compaction(self, session_id: str, *, window_hours: int = 6) -> int:
        """Count leases taken by `session_id` since its latest compaction (or within `window_hours`)."""
        conn = self._connect()
        try:
            last = conn.execute(
                "SELECT created_at FROM session_compactions WHERE session_id = ? ORDER BY created_at DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            if last and last["created_at"]:
                return int(
                    conn.execute(
                        "SELECT COUNT(*) FROM leases WHERE session_id = ? AND created_at > ?",
                        (session_id, last["created_at"]),
                    ).fetchone()[0]
                )
            return int(
                conn.execute(
                    f"SELECT COUNT(*) FROM leases WHERE session_id = ? AND created_at >= datetime('now', '-{int(window_hours)} hours')",
                    (session_id,),
                ).fetchone()[0]
            )
        finally:
            conn.close()

    def get_context_tokens_since_last_compaction(self, session_id: str, *, window_hours: int = 6) -> int:
        """Sum cumulative estimated/reported context tokens for `session_id` since its latest compaction."""
        conn = self._connect()
        try:
            last = conn.execute(
                "SELECT created_at FROM session_compactions WHERE session_id = ? ORDER BY created_at DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            if last and last["created_at"]:
                row = conn.execute(
                    """
                    SELECT COALESCE(SUM(q.tokens_in + q.tokens_out), 0)
                    FROM quota_ledger q
                    JOIN leases l ON l.run_id = q.run_id
                    WHERE l.session_id = ? AND l.created_at > ?
                    """,
                    (session_id, last["created_at"]),
                ).fetchone()
            else:
                row = conn.execute(
                    f"""
                    SELECT COALESCE(SUM(q.tokens_in + q.tokens_out), 0)
                    FROM quota_ledger q
                    JOIN leases l ON l.run_id = q.run_id
                    WHERE l.session_id = ? AND l.created_at >= datetime('now', '-{int(window_hours)} hours')
                    """,
                    (session_id,),
                ).fetchone()
            return int(row[0] or 0) if row else 0
        finally:
            conn.close()

    def record_compaction(
        self,
        session_id: str,
        *,
        model_id: str = "",
        digest: str,
        context_tokens: int | None = None,
        max_bytes: int = 2048,
    ) -> dict[str, Any]:
        """Record a <=2 KB compacted context checkpoint for `session_id`, resetting its lease & context counters."""
        sid = session_id.strip()
        if not sid:
            raise ValueError("session_id cannot be empty.")
        clean = (digest or "").strip()
        if len(clean) < 10:
            raise ValueError("Compaction digest must summarize active state (>= 10 chars).")
        raw = clean.encode("utf-8")
        if len(raw) > max_bytes:
            clean = raw[: max_bytes - 16].decode("utf-8", errors="ignore").rstrip() + "\n...[truncated]"

        leases_before = self.get_leases_since_last_compaction(sid)
        ctx_before = (
            max(0, int(context_tokens))
            if context_tokens is not None
            else self.get_context_tokens_since_last_compaction(sid)
        )
        fam = normalize_model_family(model_id) if model_id else "unknown"
        cid = f"CMP-{uuid.uuid4().hex[:8]}"
        now = iso()
        with self.transaction() as conn:
            if not model_id:
                srow = conn.execute(
                    "SELECT model_id, model_family FROM agent_sessions WHERE session_id = ?", (sid,)
                ).fetchone()
                if srow:
                    model_id = srow["model_id"] or ""
                    fam = srow["model_family"] or normalize_model_family(model_id)
            conn.execute(
                """
                INSERT INTO session_compactions (
                    id, session_id, model_id, model_family, leases_before, context_tokens_before, digest, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (cid, sid, model_id, fam, leases_before, ctx_before, clean, now),
            )
            conn.execute(
                """
                INSERT INTO notes (claim_id, lease_id, model_id, kind, content, created_at)
                VALUES (NULL, NULL, ?, 'handoff', ?, ?)
                """,
                (model_id or sid, f"[COMPACT {sid} after {leases_before} leases, ~{ctx_before:,} tokens]\n{clean}", now),
            )
            rec = dict(conn.execute("SELECT * FROM session_compactions WHERE id = ?", (cid,)).fetchone())
        return rec

    def list_compactions(self, limit: int = 30) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM session_compactions ORDER BY created_at DESC LIMIT ?", (int(limit),)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
