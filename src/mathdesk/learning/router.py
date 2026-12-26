"""ActiveSaddler-inspired Learned Role Router (UCB1 bandit) & Evolutionary Takeover Watchdog."""

from __future__ import annotations

import math
from typing import Any

from mathdesk.config import ProjectConfig
from mathdesk.db import DeskDB
from mathdesk.models import Role
from mathdesk.vault import sync_all_views

ROUTABLE_ROLES = [
    Role.AUTHOR.value,
    Role.REVIEWER.value,
    Role.EXPLORER.value,
    Role.STRATEGIST.value,
    Role.PROOF_WRITER.value,
]


def compute_role_affinity(config: ProjectConfig, db: DeskDB) -> dict[str, Any]:
    """Compute empirical Model x Role affinity matrix with UCB1 exploration bonus."""
    models = list(dict.fromkeys(config.models or ["claude", "gpt", "gemini"]))
    conn = db._connect()
    try:
        prov = [dict(r) for r in conn.execute("SELECT * FROM provenance").fetchall()]
        reviews = [dict(r) for r in conn.execute("SELECT * FROM reviews").fetchall()]
        failures = [dict(r) for r in conn.execute("SELECT * FROM failures WHERE withdrawn = 0").fetchall()]
        proposals = [dict(r) for r in conn.execute("SELECT * FROM strategy_proposals").fetchall()]
    finally:
        conn.close()

    # Count trials & successes per (model_family, role)
    stats: dict[str, dict[str, dict[str, float]]] = {
        m: {r: {"trials": 0.0, "wins": 0.0, "failures": 0.0} for r in ROUTABLE_ROLES}
        for m in models
    }

    def ensure_m(fam: str) -> None:
        if fam not in stats and fam != "human":
            stats[fam] = {r: {"trials": 0.0, "wins": 0.0, "failures": 0.0} for r in ROUTABLE_ROLES}

    for p in prov:
        fam, role = p["model_family"], p["role"]
        if fam == "human" or role not in ROUTABLE_ROLES:
            continue
        ensure_m(fam)
        if p["action"] == "author_submit":
            stats[fam]["author"]["trials"] += 1
            stats[fam]["author"]["wins"] += 1
        elif p["action"] == "gate2_review":
            stats[fam]["reviewer"]["trials"] += 1
            stats[fam]["reviewer"]["wins"] += 1

    for r in reviews:
        fam = r["reviewer_family"]
        if fam == "human":
            continue
        ensure_m(fam)
        if r["verdict"] in ("pass", "pass_with_findings", "changes_requested"):
            stats[fam]["reviewer"]["trials"] = max(stats[fam]["reviewer"]["trials"], 1.0)
            stats[fam]["reviewer"]["wins"] = max(stats[fam]["reviewer"]["wins"], 1.0)

    for f in failures:
        fam = f["model_family"]
        if fam == "human":
            continue
        ensure_m(fam)
        stats[fam]["author"]["failures"] += 1
        stats[fam]["explorer"]["trials"] += 1
        if f.get("salvage"):
            stats[fam]["explorer"]["wins"] += 0.6

    for pr in proposals:
        fam = pr["proposer_family"]
        if fam == "human":
            continue
        ensure_m(fam)
        stats[fam]["strategist"]["trials"] += 1
        if pr["status"] == "approved":
            stats[fam]["strategist"]["wins"] += 1.0
        elif pr["status"] == "rejected":
            stats[fam]["strategist"]["failures"] += 1.0
        else:
            stats[fam]["strategist"]["wins"] += 0.4

    total_trials = sum(
        cell["trials"] + cell["failures"]
        for row in stats.values()
        for cell in row.values()
    )
    total_n = max(total_trials, 1.0)

    matrix: dict[str, dict[str, dict[str, Any]]] = {}
    recommended_owner: dict[str, str] = {}

    for fam, role_map in stats.items():
        matrix[fam] = {}
        for role, c in role_map.items():
            n = c["trials"] + c["failures"]
            mean = (c["wins"] / n) if n > 0 else 0.5
            # UCB1 exploration term encourages trying untried model/role pairs
            ucb = mean + (0.65 * math.sqrt(math.log(total_n + 2.0) / (n + 1.0)))
            matrix[fam][role] = {
                "trials": int(n),
                "wins": round(c["wins"], 2),
                "failures": int(c["failures"]),
                "empirical_rate": round(mean, 2),
                "ucb_score": round(ucb, 3),
            }

    for role in ROUTABLE_ROLES:
        best_fam = max(matrix.keys(), key=lambda m: matrix[m][role]["ucb_score"])
        recommended_owner[role] = best_fam

    return {
        "models": list(matrix.keys()),
        "roles": ROUTABLE_ROLES,
        "matrix": matrix,
        "recommended_owner": recommended_owner,
    }


def detect_takeover_suggestions(config: ProjectConfig, db: DeskDB) -> list[dict[str, Any]]:
    """Evolutionary watchdog: detect stalled claims/models and suggest a better-matched takeover agent."""
    affinity = compute_role_affinity(config, db)
    models = affinity["models"]
    failures = db.list_failures()
    claims = {c["id"]: c for c in db.list_claims()}
    suggestions: list[dict[str, Any]] = []

    # Group failures by (claim_id, model_family)
    by_claim_model: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for f in failures:
        cid = f.get("claim_id")
        if not cid:
            continue
        by_claim_model.setdefault((cid, f["model_family"]), []).append(f)

    seen_claims: set[str] = set()
    for (cid, fam), flist in by_claim_model.items():
        claim = claims.get(cid)
        if not claim or claim["status"] in ("signed_off", "gate2_pass"):
            continue
        if len(flist) >= 1 and cid not in seen_claims:
            seen_claims.add(cid)
            alt_models = [m for m in models if m != fam]
            best_alt = (
                max(alt_models, key=lambda m: affinity["matrix"][m]["explorer"]["ucb_score"])
                if alt_models
                else fam
            )
            best_strat = affinity["recommended_owner"].get("strategist", best_alt)
            suggestions.append(
                {
                    "id": f"TO-{cid}-{fam}",
                    "claim_id": cid,
                    "claim_title": claim["title"],
                    "stalled_model": fam,
                    "failure_count": len(flist),
                    "latest_pattern": flist[0]["pattern_tag"],
                    "suggested_model": best_alt,
                    "suggested_role": "strategist" if len(flist) >= 2 else "explorer",
                    "strategist_model": best_strat,
                    "reason": (
                        f"{fam} logged {len(flist)} dead end(s) on {cid} (`{flist[0]['pattern_tag']}`). "
                        f"Suggest rotating takeover to `{best_alt}` (or escalating to `{best_strat}` as strategist)."
                    ),
                }
            )
    return suggestions


def accept_takeover(
    config: ProjectConfig,
    db: DeskDB,
    *,
    claim_id: str,
    stalled_model: str,
    suggested_role: str = "explorer",
) -> dict[str, Any]:
    """Accept an evolutionary takeover suggestion: queue a fresh task excluding the stalled model."""
    task = db.create_task(
        role=suggested_role,
        title=f"Evolutionary takeover on {claim_id} (rotating off {stalled_model})",
        claim_id=claim_id,
        priority=96,
        exclude_models=[stalled_model],
    )
    sync_all_views(config, db)
    return {"accepted": True, "task": task}


def detect_meandering_alerts(
    config: ProjectConfig,
    db: DeskDB,
    *,
    max_open_children: int = 3,
    churn_threshold: int = 2,
) -> list[dict[str, Any]]:
    """Deterministic anti-meandering watchdog: detects fan-out bloat, churn without closure, and orphan tangents."""
    claims = db.list_claims()
    failures = db.list_failures()
    affinity = compute_role_affinity(config, db)
    best_critic = affinity["recommended_owner"].get("strategist", "gemini")
    alerts: list[dict[str, Any]] = []

    by_id = {c["id"]: c for c in claims}
    children_map: dict[str, list[dict[str, Any]]] = {}
    for c in claims:
        for dep in c["depends_on"]:
            dep_id = dep.replace("[[", "").replace("]]", "").split("-")[0].strip()
            if dep_id in by_id:
                children_map.setdefault(dep_id, []).append(c)

    # 1. Fan-out / WIP Cap alert
    for parent_id, kids in children_map.items():
        open_kids = [k for k in kids if k["status"] in ("open", "exploratory", "in_progress")]
        if len(open_kids) > max_open_children:
            alerts.append(
                {
                    "id": f"DRIFT-FANOUT-{parent_id}",
                    "kind": "tangent_bloat",
                    "claim_id": parent_id,
                    "severity": "important",
                    "suggested_critic": best_critic,
                    "message": (
                        f"{parent_id} has {len(open_kids)} open sub-branches (cap={max_open_children}) "
                        f"without closure: {', '.join(k['id'] for k in open_kids)}. Close or prune a tangent before branching further."
                    ),
                }
            )

    # 2. Zero-closure churn alert
    fails_by_claim: dict[str, list[dict[str, Any]]] = {}
    for f in failures:
        if f.get("claim_id"):
            fails_by_claim.setdefault(f["claim_id"], []).append(f)

    for cid, flist in fails_by_claim.items():
        claim = by_id.get(cid)
        if claim and claim["status"] in ("open", "exploratory", "in_progress") and len(flist) >= churn_threshold:
            stalled_fam = flist[0]["model_family"]
            alt_critics = [m for m in affinity["models"] if m != stalled_fam]
            critic = alt_critics[0] if alt_critics else best_critic
            alerts.append(
                {
                    "id": f"DRIFT-CHURN-{cid}",
                    "kind": "frontier_stagnation",
                    "claim_id": cid,
                    "severity": "important",
                    "suggested_critic": critic,
                    "message": (
                        f"{cid} has {len(flist)} logged dead ends with no Gate 1 closure. "
                        f"Queue a Red-Team Strategist critique ({critic}) to check if we are on a tangent or should pivot to counterexample search."
                    ),
                }
            )

    # 3. Orphan tangent alert (open claim disconnected from the main DAG when >1 claim exists)
    if len(claims) > 1:
        connected: set[str] = set()
        for c in claims:
            for dep in c["depends_on"]:
                dep_id = dep.replace("[[", "").replace("]]", "").split("-")[0].strip()
                if dep_id in by_id:
                    connected.add(c["id"])
                    connected.add(dep_id)
        for c in claims:
            if c["id"] not in connected and c["status"] in ("open", "exploratory"):
                alerts.append(
                    {
                        "id": f"DRIFT-ORPHAN-{c['id']}",
                        "kind": "orphan_tangent",
                        "claim_id": c["id"],
                        "severity": "nit",
                        "suggested_critic": best_critic,
                        "message": f"{c['id']} is disconnected from the main Proof DAG. Link it to the critical path or park it.",
                    }
                )

    return alerts


# --- Deterministic Policy Router, Quota Pacing & Stateless Strategist (RFC v0.4) ---

from datetime import datetime, timezone
from mathdesk.db import AtomicityError, IndependenceError
from mathdesk.hooks.tracer import append_router_decision
from mathdesk.models import TaskStatus, normalize_model_family

STATIC_PREFIX_ORDER: tuple[str, ...] = (
    "repo_rules",
    "statement_lean",
    "dynamic_ticket_and_ontology",
)

# Priority order: reviewer > policy_author > author(escalated) > author(tier1) > explorer > proof_writer
ROLE_PRIORITY_BASE: dict[str, int] = {
    Role.REVIEWER.value: 600,
    Role.POLICY_AUTHOR.value: 500,
    Role.AUTHOR.value: 300,  # escalated author (tier >= 2) receives +100 -> 400
    Role.EXPLORER.value: 200,
    Role.PROOF_WRITER.value: 100,
    Role.STRATEGIST.value: 50,
}

# (role, subkind) -> Tier 1 caps (turn_cap, ci_fail_cap, same_error_cap)
ROLE_TIER_CAPS: dict[tuple[str, str], dict[str, int | None]] = {
    ("explorer", "experiment"): {"turn_cap": 8, "ci_fail_cap": 3, "same_error_cap": 2},
    ("explorer", "lit_check"): {"turn_cap": 8, "ci_fail_cap": 3, "same_error_cap": 2},
    ("explorer", ""): {"turn_cap": 8, "ci_fail_cap": 3, "same_error_cap": 2},
    ("author", "tactic_fix"): {"turn_cap": 6, "ci_fail_cap": 3, "same_error_cap": 2},
    ("author", "formalize"): {"turn_cap": 10, "ci_fail_cap": 4, "same_error_cap": 2},
    ("author", ""): {"turn_cap": 10, "ci_fail_cap": 4, "same_error_cap": 2},
    ("policy_author", "ci"): {"turn_cap": 6, "ci_fail_cap": 3, "same_error_cap": 2},
    ("policy_author", "toolchain"): {"turn_cap": 6, "ci_fail_cap": 3, "same_error_cap": 2},
    ("policy_author", ""): {"turn_cap": 6, "ci_fail_cap": 3, "same_error_cap": 2},
    ("proof_writer", "manuscript"): {"turn_cap": 8, "ci_fail_cap": None, "same_error_cap": None},
    ("proof_writer", ""): {"turn_cap": 8, "ci_fail_cap": None, "same_error_cap": None},
    ("reviewer", "gate2"): {"turn_cap": 6, "ci_fail_cap": None, "same_error_cap": None},
    ("reviewer", ""): {"turn_cap": 6, "ci_fail_cap": None, "same_error_cap": None},
    ("strategist", "plan"): {"turn_cap": 3, "ci_fail_cap": None, "same_error_cap": None},
    ("strategist", "unblock"): {"turn_cap": 3, "ci_fail_cap": None, "same_error_cap": None},
    ("strategist", ""): {"turn_cap": 3, "ci_fail_cap": None, "same_error_cap": None},
}

# Policy tables: (role, subkind, tier) -> ordered candidate specs ("provider:model").
# Note: gpt/codex is intentionally excluded from Tier 1 across all roles in cascade_v1 & claude_sticky_v2.
ROUTING_POLICIES: dict[str, dict[tuple[str, str, int], list[str]]] = {
    "cascade_v1": {
        ("explorer", "experiment", 1): ["gemini:neon", "claude:sonnet"],
        ("explorer", "experiment", 2): ["claude:sonnet", "gemini:argon"],
        ("explorer", "experiment", 3): ["gemini:argon", "claude:opus"],
        ("explorer", "lit_check", 1): ["gemini:neon", "claude:sonnet"],
        ("explorer", "lit_check", 2): ["claude:sonnet", "gemini:argon"],
        ("explorer", "lit_check", 3): ["gemini:argon", "claude:opus"],
        ("explorer", "", 1): ["gemini:neon", "claude:sonnet"],
        ("explorer", "", 2): ["claude:sonnet", "gemini:argon"],
        ("explorer", "", 3): ["gemini:argon", "claude:opus"],
        ("author", "tactic_fix", 1): ["gemini:neon", "claude:sonnet"],
        ("author", "tactic_fix", 2): ["claude:sonnet", "claude:opus"],
        ("author", "tactic_fix", 3): ["claude:opus", "gpt:codex-frontier"],
        ("author", "formalize", 1): ["claude:sonnet", "gemini:neon"],
        ("author", "formalize", 2): ["claude:opus", "gemini:argon"],
        ("author", "formalize", 3): ["gpt:codex-frontier", "claude:opus"],
        ("author", "", 1): ["claude:sonnet", "gemini:neon"],
        ("author", "", 2): ["claude:opus", "gemini:argon"],
        ("author", "", 3): ["gpt:codex-frontier", "claude:opus"],
        ("policy_author", "", 1): ["gemini:neon", "claude:sonnet"],
        ("policy_author", "", 2): ["claude:sonnet", "claude:opus"],
        ("policy_author", "", 3): ["claude:opus", "gemini:argon"],
        ("proof_writer", "", 1): ["claude:sonnet", "gemini:neon"],
        ("proof_writer", "", 2): ["claude:opus", "gemini:argon"],
        ("reviewer", "", 1): ["gemini:neon", "claude:sonnet", "gpt:codex-mini"],
        ("reviewer", "", 2): ["claude:opus", "gemini:argon", "gpt:codex-frontier"],
        ("strategist", "", 1): ["claude:opus", "gemini:argon"],
        ("strategist", "", 2): ["gemini:argon", "claude:opus"],
        ("strategist", "", 3): ["gpt:codex-frontier", "claude:opus"],
    },
    "claude_sticky_v2": {
        ("explorer", "", 1): ["gemini:neon", "claude:sonnet"],
        ("explorer", "", 2): ["claude:sonnet", "gemini:argon"],
        ("explorer", "", 3): ["gemini:argon", "claude:opus"],
        ("author", "tactic_fix", 1): ["claude:sonnet", "gemini:neon"],
        ("author", "tactic_fix", 2): ["claude:opus", "gemini:argon"],
        ("author", "tactic_fix", 3): ["gpt:codex-frontier", "claude:opus"],
        ("author", "formalize", 1): ["claude:sonnet", "gemini:neon"],
        ("author", "formalize", 2): ["claude:opus", "gemini:argon"],
        ("author", "formalize", 3): ["gpt:codex-frontier", "claude:opus"],
        ("author", "", 1): ["claude:sonnet", "gemini:neon"],
        ("author", "", 2): ["claude:opus", "gemini:argon"],
        ("author", "", 3): ["gpt:codex-frontier", "claude:opus"],
        ("policy_author", "", 1): ["gemini:neon", "claude:sonnet"],
        ("policy_author", "", 2): ["claude:sonnet", "claude:opus"],
        ("policy_author", "", 3): ["claude:opus"],
        ("proof_writer", "", 1): ["claude:sonnet"],
        ("proof_writer", "", 2): ["claude:opus"],
        ("reviewer", "", 1): ["gemini:neon", "claude:sonnet", "gpt:codex-mini"],
        ("reviewer", "", 2): ["claude:opus", "gemini:argon", "gpt:codex-frontier"],
        ("strategist", "", 1): ["claude:opus", "gemini:argon"],
        ("strategist", "", 2): ["gemini:argon", "claude:opus"],
        ("strategist", "", 3): ["gpt:codex-frontier", "claude:opus"],
    },
    "baseline_always_frontier": {
        ("explorer", "", 1): ["gpt:codex-frontier", "claude:opus", "gemini:argon"],
        ("author", "tactic_fix", 1): ["gpt:codex-frontier", "claude:opus"],
        ("author", "formalize", 1): ["gpt:codex-frontier", "claude:opus"],
        ("author", "", 1): ["gpt:codex-frontier", "claude:opus"],
        ("policy_author", "", 1): ["gpt:codex-frontier", "claude:opus"],
        ("proof_writer", "", 1): ["claude:opus", "gpt:codex-frontier"],
        ("reviewer", "", 1): ["claude:opus", "gpt:codex-frontier", "gemini:argon"],
        ("strategist", "", 1): ["claude:opus", "gpt:codex-frontier"],
    },
}


def get_caps_for_task(role: str, subkind: str = "") -> dict[str, int | None]:
    return dict(ROLE_TIER_CAPS.get((role, subkind)) or ROLE_TIER_CAPS.get((role, ""), {"turn_cap": 8, "ci_fail_cap": 3, "same_error_cap": 2}))


def get_policy_candidates(
    role: str,
    subkind: str = "",
    tier: int = 1,
    *,
    policy_name: str = "cascade_v1",
) -> list[str]:
    table = ROUTING_POLICIES.get(policy_name, ROUTING_POLICIES["cascade_v1"])
    for key in ((role, subkind, tier), (role, "", tier), (role, "", 1)):
        if key in table:
            return list(table[key])
    return ["claude:sonnet", "gemini:neon"]


def build_handoff_digest(
    *,
    git_diff_summary: str,
    errors: list[str],
    tried_strategies: list[str],
    max_bytes: int = 2048,
) -> str:
    """Build a structured, <=2 KB handoff digest for Tier 2/3 escalation without cold-escalation information loss."""
    err_lines = "\n".join(f"- {e.strip()[:300]}" for e in errors[:3] if e.strip()) or "- (none)"
    tried_lines = "\n".join(f"- {t.strip()[:200]}" for t in tried_strategies[:6] if t.strip()) or "- (none)"
    diff_snip = (git_diff_summary or "(clean)").strip()[:500]
    digest = (
        f"## Git Diff Summary\n{diff_snip}\n\n"
        f"## Last Compiler Errors (max 3)\n{err_lines}\n\n"
        f"## Tactics/Strategies Already Tried\n{tried_lines}"
    )
    raw = digest.encode("utf-8")
    if len(raw) <= max_bytes:
        return digest
    return raw[: max_bytes - 16].decode("utf-8", errors="ignore").rstrip() + "\n...[truncated]"


def should_stop_worker(
    *,
    turn_count: int,
    turn_cap: int,
    same_error_count: int,
    same_error_cap: int | None,
    progress_made: bool,
    progress_grace_turns: int = 2,
) -> tuple[bool, str]:
    """Progress-based early stopping: abort immediately on repeated identical error, grant grace if errors decrease."""
    if same_error_cap is not None and same_error_cap > 0 and same_error_count >= same_error_cap:
        return True, "same_error_cap"
    effective_cap = turn_cap + (progress_grace_turns if progress_made else 0)
    if turn_cap > 0 and turn_count >= effective_cap:
        return True, "turn_cap"
    return False, "continue"


def should_trigger_strategist(db: DeskDB) -> tuple[bool, str]:
    """Stateless 1-shot strategist trigger: only fire when queue is empty, a task is blocked, or follow-ups await."""
    tasks = db.list_tasks()
    blocked = [t for t in tasks if t["status"] == TaskStatus.BLOCKED_NEEDS_STRATEGY]
    if blocked:
        return True, f"blocked_needs_strategy ({len(blocked)} task(s): {', '.join(t['id'] for t in blocked[:3])})"
    open_exec = [t for t in tasks if t["status"] == TaskStatus.OPEN and t["role"] != Role.STRATEGIST]
    leased_exec = [t for t in tasks if t["status"] == TaskStatus.LEASED and t["role"] != Role.STRATEGIST]
    if not open_exec and not leased_exec:
        return True, "queue_empty"
    followups = db.list_followup_proposals(status="pending")
    if followups:
        return True, f"pending_followup_proposals ({len(followups)})"
    return False, "idle"


def compute_task_score(
    task: dict[str, Any],
    caller_family: str,
    *,
    sticky_cache_affinity: bool = True,
    now_dt: datetime | None = None,
) -> float:
    """Compute deterministic routing priority score (role priority + escalation + age boost + sticky cache)."""
    role = task["role"]
    tier = int(task.get("current_tier", 1))
    base = float(ROLE_PRIORITY_BASE.get(role, 100))
    if role == Role.AUTHOR and tier >= 2:
        base += 100.0  # author(escalated) > author(tier1)

    prio = float(task.get("priority", 50))
    now = now_dt or datetime.now(timezone.utc)
    age_boost = 0.0
    created_raw = task.get("created_at") or ""
    if created_raw:
        try:
            created_dt = datetime.fromisoformat(created_raw)
            if created_dt.tzinfo is None:
                created_dt = created_dt.replace(tzinfo=timezone.utc)
            age_mins = max(0.0, (now - created_dt).total_seconds() / 60.0)
            age_boost = min(80.0, age_mins / 15.0)
        except ValueError:
            age_boost = 0.0

    sticky_bonus = 0.0
    if sticky_cache_affinity and role == Role.AUTHOR and task.get("last_model_family") == caller_family:
        sticky_bonus = 25.0

    return base + prio + age_boost + sticky_bonus


def _provider_headroom(config: ProjectConfig, db: DeskDB, provider: str) -> dict[str, Any]:
    fam = normalize_model_family(provider)
    lim5 = int(config.quota_5h_tokens.get(fam, 2_000_000))
    lim7 = int(config.quota_7d_tokens.get(fam, 20_000_000))
    return db.get_quota_headroom(fam, limit_5h=lim5, limit_7d=lim7, soft_cap_pct=config.quota_soft_cap_pct)


def pick_fallback_provider(
    config: ProjectConfig,
    db: DeskDB,
    *,
    role: str,
    subkind: str = "",
    tier: int = 1,
    exclude_families: set[str] | None = None,
    policy_name: str | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Select the highest-priority eligible provider under soft-cap (or reserve band for Tier 3 / reviewer)."""
    excl = set(exclude_families or ())
    specs = get_policy_candidates(role, subkind, tier, policy_name=policy_name or config.routing_policy_name)
    reserve_allowed = (tier >= 3) or (role == Role.REVIEWER)
    for spec in specs:
        fam = normalize_model_family(spec.split(":")[0])
        if fam in excl:
            continue
        hr = _provider_headroom(config, db, fam)
        if hr["hard_capped"]:
            continue
        if hr["soft_capped"] and not reserve_allowed:
            continue
        return spec, hr
    return None, None


def route_next_task(
    config: ProjectConfig,
    db: DeskDB,
    *,
    model_id: str,
    agent_harness: str,
    session_id: str,
    preferred_role: str | None = None,
    claim_id: str | None = None,
    task_id: str | None = None,
    is_subagent: bool = False,
    branch: str = "",
    worktree_path: str = "",
) -> dict[str, Any]:
    """Deterministic policy router wrapping DeskDB.claim_next_task with quota pacing, priority ordering & sticky cache."""
    db.expire_stale_leases()
    family = normalize_model_family(model_id)
    headroom = _provider_headroom(config, db, family)

    # Role isolation: strategist sessions can never lease execution work
    sess = None
    conn = db._connect()
    try:
        srow = conn.execute("SELECT pinned_role FROM agent_sessions WHERE session_id = ?", (session_id,)).fetchone()
        sess = dict(srow) if srow else None
    finally:
        conn.close()
    if sess and sess["pinned_role"] == Role.STRATEGIST and preferred_role and preferred_role != Role.STRATEGIST:
        raise IndependenceError(
            f"Role isolation: strategist session '{session_id}' cannot lease '{preferred_role}' work."
        )

    # Fetch open candidates matching explicit filters
    open_tasks = db.list_tasks(status=TaskStatus.OPEN)
    if task_id:
        open_tasks = [t for t in open_tasks if t["id"] == task_id]
    if preferred_role:
        open_tasks = [t for t in open_tasks if t["role"] == preferred_role]
    if claim_id:
        open_tasks = [t for t in open_tasks if t["claim_id"] == claim_id]

    if sess and sess["pinned_role"] == Role.STRATEGIST:
        open_tasks = [t for t in open_tasks if t["role"] == Role.STRATEGIST]

    # Sort deterministically by pipeline-unblocking priority + age boost + sticky cache
    open_tasks.sort(
        key=lambda t: (
            -compute_task_score(t, family, sticky_cache_affinity=config.sticky_cache_affinity),
            t["created_at"],
            t["id"],
        )
    )

    if not open_tasks:
        return {
            "assigned": False,
            "status": "empty",
            "message": "No eligible open tasks for this model/session.",
            "quota_headroom": headroom,
        }

    backoff_info: dict[str, Any] | None = None
    last_err: Exception | None = None

    for cand in open_tasks:
        tier = int(cand.get("current_tier", 1))
        role = cand["role"]
        subkind = cand.get("subkind", "")
        reserve_allowed = (tier >= 3) or (role == Role.REVIEWER)

        # Protect Codex/GPT from Tier 1 burn unless caller explicitly targeted a task_id or policy allows it
        if config.routing_enabled and not task_id and tier == 1 and role != Role.REVIEWER:
            policy_specs = get_policy_candidates(role, subkind, tier, policy_name=config.routing_policy_name)
            allowed_t1_fams = {normalize_model_family(s.split(":")[0]) for s in policy_specs}
            if family not in allowed_t1_fams:
                fallback, _ = pick_fallback_provider(
                    config, db, role=role, subkind=subkind, tier=tier, exclude_families={family}
                )
                backoff_info = {
                    "assigned": False,
                    "status": "backoff",
                    "reason": f"provider '{family}' is excluded from Tier 1 for {role}:{subkind or 'default'} under policy '{config.routing_policy_name}'",
                    "provider": family,
                    "fallback_provider": fallback,
                    "quota_headroom": headroom,
                    "candidate_task_id": cand["id"],
                }
                continue

        # Leaky-bucket 80% soft-cap pacing (reserve top 20% for Tier 3 escalations & Gate 2 reviewers)
        if config.routing_enabled and (headroom["hard_capped"] or (headroom["soft_capped"] and not reserve_allowed)):
            fallback, _ = pick_fallback_provider(
                config, db, role=role, subkind=subkind, tier=tier, exclude_families={family}
            )
            backoff_info = {
                "assigned": False,
                "status": "backoff",
                "reason": (
                    f"provider '{family}' exceeded quota soft cap "
                    f"({int((1.0 - headroom['headroom_pct']) * 100)}% used, soft_cap={int(config.quota_soft_cap_pct * 100)}%)"
                ),
                "provider": family,
                "fallback_provider": fallback,
                "quota_headroom": headroom,
                "candidate_task_id": cand["id"],
            }
            continue

        # Attempt atomic BEGIN IMMEDIATE lease on this candidate
        try:
            res = db.claim_next_task(
                model_id=model_id,
                agent_harness=agent_harness,
                session_id=session_id,
                preferred_role=preferred_role,
                claim_id=claim_id,
                task_id=cand["id"],
                branch=branch,
                worktree_path=worktree_path,
                is_subagent=is_subagent,
            )
        except (IndependenceError, AtomicityError) as exc:
            last_err = exc
            if task_id:
                raise
            continue

        if res is None:
            continue

        # Record sticky cache affinity on the task
        sticky_hit = bool(cand.get("last_model_family") == family)
        with db.transaction() as conn:
            conn.execute(
                "UPDATE tasks SET last_model_family = ? WHERE id = ?",
                (family, cand["id"]),
            )
        res["task"]["last_model_family"] = family

        caps = get_caps_for_task(role, subkind)
        append_router_decision(
            config.traces_dir,
            res["lease"]["run_id"],
            task_id=cand["id"],
            role=role,
            subkind=subkind,
            tier=tier,
            assigned_model=model_id,
            quota_headroom_pct=headroom["headroom_pct"],
            stop_reason="leased",
            cache_sticky=sticky_hit,
        )
        return {
            "assigned": True,
            "status": "leased",
            "static_prefix_order": list(STATIC_PREFIX_ORDER),
            "caps": caps,
            "handoff_digest": cand.get("handoff_digest", ""),
            "quota_headroom": headroom,
            "routing_decision": {
                "policy": config.routing_policy_name,
                "tier": tier,
                "subkind": subkind,
                "cache_sticky": sticky_hit,
                "headroom_pct": headroom["headroom_pct"],
            },
            **res,
        }

    if backoff_info is not None:
        return backoff_info
    if task_id and last_err is not None:
        raise last_err
    return {
        "assigned": False,
        "status": "empty",
        "message": "No eligible open tasks for this model/session.",
        "quota_headroom": headroom,
    }

