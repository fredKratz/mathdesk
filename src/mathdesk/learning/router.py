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
import json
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
        ("proof_writer", "", 1): ["claude:sonnet", "gemini:neon"],
        ("proof_writer", "", 2): ["claude:opus", "gemini:argon"],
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
    """Select the eligible provider with the most remaining headroom under soft-cap (or reserve band for Tier 3 / reviewer)."""
    excl = set(exclude_families or ())
    specs = get_policy_candidates(role, subkind, tier, policy_name=policy_name or config.routing_policy_name)
    reserve_allowed = (tier >= 3) or (role == Role.REVIEWER)
    eligible: list[tuple[float, int, str, dict[str, Any]]] = []
    for idx, spec in enumerate(specs):
        fam = normalize_model_family(spec.split(":")[0])
        if fam in excl:
            continue
        hr = _provider_headroom(config, db, fam)
        if hr["hard_capped"]:
            continue
        if hr["soft_capped"] and not reserve_allowed:
            continue
        eligible.append((float(hr["headroom_pct"]), -idx, spec, hr))
    if not eligible:
        return None, None
    eligible.sort(reverse=True)
    _, _, best_spec, best_hr = eligible[0]
    return best_spec, best_hr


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

    # Role isolation & per-family compaction cadence gate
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
    cadence = get_compact_cadence(config, db, family)
    max_ctx_tokens = int((getattr(config, "max_context_tokens_by_family", None) or {}).get(family, 90_000))
    session_leases = db.get_leases_since_last_compaction(session_id, window_hours=6) if (config.routing_enabled and cadence > 0) else 0
    session_ctx_tokens = db.get_context_tokens_since_last_compaction(session_id, window_hours=6) if (config.routing_enabled and max_ctx_tokens > 0) else 0
    hit_lease_cap = cadence > 0 and session_leases >= cadence
    hit_ctx_cap = max_ctx_tokens > 0 and session_ctx_tokens >= max_ctx_tokens
    if config.routing_enabled and (hit_lease_cap or hit_ctx_cap):
        trigger_detail = (
            f"context budget ({session_ctx_tokens:,}/{max_ctx_tokens:,} tokens)"
            if hit_ctx_cap
            else f"compaction cadence ({session_leases}/{cadence} leases)"
        )
        return {
            "assigned": False,
            "status": "compact_required",
            "reason": (
                f"Session '{session_id}' ({family}) reached its {trigger_detail} since last compaction. "
                "Distill your working state into <=2 KB (goal, verified facts, open blockers, dead ends, next step), "
                "call `submit_compaction` (or `mathdesk compact`), and run `/compact` or hand off to a fresh subagent to immediately unblock."
            ),
            "session_id": session_id,
            "model_family": family,
            "leases_since_compaction": session_leases,
            "compact_cadence": cadence,
            "context_tokens_since_compaction": session_ctx_tokens,
            "max_context_tokens": max_ctx_tokens,
            "quota_headroom": headroom,
        }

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
        failover_reason = ""

        # Protect Codex/GPT from Tier 1 burn while a preferred Tier 1 provider is available,
        # but fail over automatically if all preferred providers are capped or the task has waited past grace.
        if config.routing_enabled and not task_id and tier == 1 and role != Role.REVIEWER:
            policy_specs = get_policy_candidates(role, subkind, tier, policy_name=config.routing_policy_name)
            allowed_t1_fams = {normalize_model_family(s.split(":")[0]) for s in policy_specs}
            if family not in allowed_t1_fams:
                fallback, _ = pick_fallback_provider(
                    config, db, role=role, subkind=subkind, tier=tier, exclude_families={family}
                )
                task_age_mins = 0.0
                created_raw = cand.get("created_at") or ""
                if created_raw:
                    try:
                        cdt = datetime.fromisoformat(created_raw)
                        if cdt.tzinfo is None:
                            cdt = cdt.replace(tzinfo=timezone.utc)
                        task_age_mins = max(0.0, (datetime.now(timezone.utc) - cdt).total_seconds() / 60.0)
                    except ValueError:
                        task_age_mins = 0.0
                grace = max(0, int(getattr(config, "tier1_failover_grace_minutes", 5)))
                if fallback is None:
                    failover_reason = "preferred_providers_capped"
                elif grace > 0 and task_age_mins >= grace:
                    failover_reason = "starvation_grace_elapsed"
                else:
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

        # Optional leaky-bucket 80% soft-cap pacing (disabled by default so agents are never artificially halted;
        # context growth is managed via `compact_required` instead).
        if (
            config.routing_enabled
            and getattr(config, "quota_enforcement_enabled", False)
            and (headroom["hard_capped"] or (headroom["soft_capped"] and not reserve_allowed))
        ):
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

        # Auto-tune per-family compaction cadence on checkpoint boundaries (or every 10 leases)
        cadence_tuned = None
        if config.routing_enabled:
            ctrl = db.get_controls()
            step = int(ctrl.get("checkpoint_every_n_leases") or 0)
            tune_every = step if step > 0 else 10
            total_l = int(ctrl.get("total_leases") or 0)
            if total_l > 0 and total_l % tune_every == 0:
                learned = learn_compaction_cadence(config, db, apply=True)
                if learned["recommended_cadence"] != learned["current_cadence"]:
                    cadence_tuned = learned["recommended_cadence"]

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
            stop_reason=failover_reason or "leased",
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
                "failover_reason": failover_reason,
                "leases_until_compaction": max(0, cadence - (session_leases + 1)) if cadence > 0 else None,
                "context_tokens_since_compaction": session_ctx_tokens,
                "max_context_tokens": max_ctx_tokens,
                **({"cadence_tuned": cadence_tuned} if cadence_tuned else {}),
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


_ROLE_BASELINE_TOKENS: dict[str, tuple[int, int]] = {
    # (base_tokens_in, base_tokens_out) per completed lease when no explicit provider telemetry is reported
    Role.AUTHOR.value: (24_000, 3_500),
    Role.EXPLORER.value: (18_000, 2_500),
    Role.REVIEWER.value: (16_000, 2_000),
    Role.POLICY_AUTHOR.value: (14_000, 2_000),
    Role.PROOF_WRITER.value: (20_000, 4_000),
    Role.STRATEGIST.value: (12_000, 1_800),
}


def record_lease_quota_if_missing(
    config: ProjectConfig,
    db: DeskDB,
    lease_id: str,
    *,
    summary_text: str = "",
    stop_reason: str = "submitted",
) -> dict[str, Any] | None:
    """Auto-record estimated token burn into quota_ledger on lease completion if not already recorded for run_id.

    Avoids double-counting whenever an agent or harness explicitly called `record_quota` for the same `run_id`.
    """
    lease = db.get_lease(lease_id)
    if not lease:
        return None
    run_id = lease.get("run_id") or ""
    if run_id:
        conn = db._connect()
        try:
            existing = conn.execute(
                "SELECT 1 FROM quota_ledger WHERE run_id = ? LIMIT 1", (run_id,)
            ).fetchone()
            if existing:
                return None
        finally:
            conn.close()

    role = lease.get("role", "explorer")
    base_in, base_out = _ROLE_BASELINE_TOKENS.get(role, (16_000, 2_000))
    tier = 1
    cache_sticky = False
    turn_count = 0

    task_id = lease.get("task_id") or ""
    if task_id:
        conn = db._connect()
        try:
            trow = conn.execute(
                "SELECT current_tier, turn_count, last_model_family FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if trow:
                tier = int(trow["current_tier"] or 1)
                turn_count = int(trow["turn_count"] or 0)
                cache_sticky = bool(trow["last_model_family"] == lease.get("model_family"))
        finally:
            conn.close()

    # Scale estimate modestly by trace activity (tool calls / run-check turns) and summary size
    trace_events = 0
    trace_bytes = 0
    if run_id:
        tp = config.traces_dir / f"{run_id}.jsonl"
        if tp.is_file():
            raw = tp.read_text(encoding="utf-8", errors="ignore")
            trace_bytes = len(raw.encode("utf-8"))
            for line in raw.splitlines():
                if not line.strip():
                    continue
                trace_events += 1
                try:
                    ev = json.loads(line)
                    if ev.get("event") == "router_decision" and ev.get("cache_sticky"):
                        cache_sticky = True
                except json.JSONDecodeError:
                    pass

    activity_mult = 1.0 + min(2.0, 0.12 * max(0, trace_events - 1) + 0.15 * turn_count)
    tier_mult = {1: 0.85, 2: 1.1, 3: 1.35}.get(tier, 1.0)
    if stop_reason == "released":
        tier_mult *= 0.6
    est_in = int(base_in * activity_mult * tier_mult + trace_bytes // 4)
    est_out = int(base_out * activity_mult * tier_mult + len(summary_text) // 3)
    cache_ratio = 0.72 if cache_sticky else 0.50
    est_cached = int(est_in * cache_ratio)

    return db.record_quota_usage(
        lease.get("model_family") or lease.get("model_id") or "unknown",
        model_id=lease.get("model_id") or "",
        tokens_in=est_in,
        tokens_cached=est_cached,
        tokens_out=est_out,
        run_id=run_id,
        task_id=task_id,
        role=role,
        tier=tier,
    )


def compute_routing_stats(config: ProjectConfig, db: DeskDB) -> dict[str, Any]:
    """Compute live routing efficiency, lease completion rates, escalation telemetry, and quota headroom."""
    # 1. Scan traces for router_decision events
    routed_run_ids: set[str] = set()
    tier_counts: dict[str, int] = {"1": 0, "2": 0, "3": 0}
    sticky_hits = 0
    rd_count = 0
    if config.traces_dir.is_dir():
        for tp in config.traces_dir.glob("*.jsonl"):
            for line in tp.read_text(encoding="utf-8", errors="ignore").splitlines():
                if "router_decision" not in line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if ev.get("event") != "router_decision":
                    continue
                rd_count += 1
                rid = ev.get("run_id") or tp.stem
                routed_run_ids.add(rid)
                tkey = str(int(ev.get("tier", 1)))
                tier_counts[tkey] = tier_counts.get(tkey, 0) + 1
                if ev.get("cache_sticky"):
                    sticky_hits += 1

    conn = db._connect()
    try:
        leases = [dict(r) for r in conn.execute("SELECT * FROM leases").fetchall()]
        tasks = [dict(r) for r in conn.execute("SELECT * FROM tasks").fetchall()]
        claims = [dict(r) for r in conn.execute("SELECT status FROM claims").fetchall()]
        quota_rows = int(conn.execute("SELECT COUNT(*) FROM quota_ledger").fetchone()[0])
        followups = int(conn.execute("SELECT COUNT(*) FROM followup_proposals").fetchone()[0])
    finally:
        conn.close()

    def _bucket_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
        counts = {"total": len(rows), "submitted": 0, "expired": 0, "released": 0, "active": 0}
        for r in rows:
            st = r.get("status", "")
            if st in counts:
                counts[st] += 1
        terminal = counts["submitted"] + counts["expired"] + counts["released"]
        counts["submit_rate_pct"] = round(100.0 * counts["submitted"] / terminal, 2) if terminal else 0.0
        return counts

    routed_leases = [l for l in leases if l.get("run_id") in routed_run_ids]
    unrouted_leases = [l for l in leases if l.get("run_id") not in routed_run_ids]

    by_fam_role: dict[str, list[dict[str, Any]]] = {}
    for l in leases:
        key = f"{l.get('model_family', 'unknown')}:{l.get('role', 'unknown')}"
        by_fam_role.setdefault(key, []).append(l)
    family_role_summary = {k: _bucket_summary(v) for k, v in sorted(by_fam_role.items())}

    # Task escalation & run-check progress telemetry
    escalated_tasks = sum(1 for t in tasks if int(t.get("current_tier") or 1) > 1)
    digest_tasks = sum(1 for t in tasks if (t.get("handoff_digest") or "").strip())
    run_check_tasks = sum(1 for t in tasks if int(t.get("turn_count") or 0) > 0)
    same_error_hits = sum(
        1 for t in tasks if int(t.get("same_error_count") or 0) >= int(config.same_error_cap or 2)
    )
    blocked_strategy = sum(1 for t in tasks if t.get("status") == TaskStatus.BLOCKED_NEEDS_STRATEGY)

    # Quota headroom per provider
    providers = list(dict.fromkeys([*(config.models or []), "claude", "gpt", "gemini"]))
    quota_headroom: dict[str, Any] = {}
    for p in providers:
        lim5 = int(config.quota_5h_tokens.get(p, 2_000_000))
        lim7 = int(config.quota_7d_tokens.get(p, 20_000_000))
        quota_headroom[p] = db.get_quota_headroom(
            p, limit_5h=lim5, limit_7d=lim7, soft_cap_pct=config.quota_soft_cap_pct
        )

    # Outcome yield
    claim_counts: dict[str, int] = {}
    for c in claims:
        st = c["status"]
        claim_counts[st] = claim_counts.get(st, 0) + 1
    verified_claims = (
        claim_counts.get("gate1_pass", 0)
        + claim_counts.get("gate2_pass", 0)
        + claim_counts.get("signed_off", 0)
    )
    total_submitted = sum(1 for l in leases if l.get("status") == "submitted")

    return {
        "project": config.project_name,
        "routing_enabled": config.routing_enabled,
        "routing_policy": config.routing_policy_name,
        "leases": {
            "overall": _bucket_summary(leases),
            "routed": _bucket_summary(routed_leases),
            "unrouted": _bucket_summary(unrouted_leases),
            "by_family_role": family_role_summary,
        },
        "router_telemetry": {
            "router_decision_events": rd_count,
            "tier_counts": tier_counts,
            "sticky_cache_hits": sticky_hits,
            "sticky_cache_hit_rate_pct": round(100.0 * sticky_hits / rd_count, 2) if rd_count else 0.0,
            "escalated_tasks": escalated_tasks,
            "tasks_with_handoff_digest": digest_tasks,
            "tasks_with_run_check_progress": run_check_tasks,
            "same_error_cap_hits": same_error_hits,
            "blocked_needs_strategy": blocked_strategy,
            "followup_proposals": followups,
        },
        "quota": {
            "ledger_rows": quota_rows,
            "providers": quota_headroom,
        },
        "outcomes": {
            "claims_by_status": claim_counts,
            "verified_claims": verified_claims,
            "verified_claims_per_submitted_lease": round(verified_claims / total_submitted, 3) if total_submitted else 0.0,
        },
        "compaction": learn_compaction_cadence(config, db, apply=False),
    }


def get_compact_cadence(config: ProjectConfig, db: DeskDB | None, family: str) -> int:
    """Resolve the active compaction cadence (leases before `compact_required`) for `family`."""
    fam = normalize_model_family(family)
    per_fam = getattr(config, "compact_cadence_by_family", None) or {}
    fallback = int(getattr(config, "max_leases_per_session", 4))
    if fallback <= 0:
        return 0
    base = int(per_fam.get(fam, fallback))
    # If caller explicitly lowered max_leases_per_session below default 4, respect the tighter ceiling
    if fallback < 4:
        return min(base, fallback)
    return base


def learn_compaction_cadence(
    config: ProjectConfig,
    db: DeskDB,
    *,
    apply: bool = False,
    min_samples: int = 4,
) -> dict[str, Any]:
    """Harness² Reflect: learn optimal per-family compaction cadence & max context-token budget from live outcomes."""
    conn = db._connect()
    try:
        leases = [
            dict(r)
            for r in conn.execute(
                "SELECT run_id, session_id, model_family, status, created_at FROM leases ORDER BY created_at ASC"
            ).fetchall()
        ]
        compactions = [
            dict(r)
            for r in conn.execute(
                "SELECT session_id, created_at FROM session_compactions ORDER BY created_at ASC"
            ).fetchall()
        ]
        run_tokens: dict[str, int] = {
            r["run_id"]: int(r["toks"] or 0)
            for r in conn.execute(
                "SELECT run_id, SUM(tokens_in + tokens_out) AS toks FROM quota_ledger WHERE run_id != '' GROUP BY run_id"
            ).fetchall()
        }
    finally:
        conn.close()

    comp_by_sess: dict[str, list[str]] = {}
    for c in compactions:
        comp_by_sess.setdefault(c["session_id"], []).append(c["created_at"])

    # Context-token buckets: (bucket_floor, label)
    ctx_edges = (0, 40_000, 80_000, 120_000, 160_000)

    def _ctx_bucket(tokens: int) -> int:
        chosen = 0
        for edge in ctx_edges:
            if tokens >= edge:
                chosen = edge
        return chosen

    # Compute depth & cumulative context tokens since last compaction per family
    depth_stats: dict[str, dict[int, dict[str, int]]] = {}
    ctx_stats: dict[str, dict[int, dict[str, int]]] = {}
    sess_counters: dict[tuple[str, str], int] = {}
    sess_ctx_accum: dict[tuple[str, str], int] = {}
    sess_comp_idx: dict[str, int] = {}

    for l in leases:
        sid = l.get("session_id") or ""
        fam = l.get("model_family") or "unknown"
        ts = l.get("created_at") or ""
        st = l.get("status") or ""
        if st not in ("submitted", "expired", "escalated", "released"):
            continue
        c_list = comp_by_sess.get(sid, [])
        ci = sess_comp_idx.get(sid, 0)
        reset = False
        while ci < len(c_list) and c_list[ci] <= ts:
            ci += 1
            reset = True
        sess_comp_idx[sid] = ci
        key = (fam, sid)
        depth = 1 if reset else (sess_counters.get(key, 0) + 1)
        sess_counters[key] = depth

        toks = run_tokens.get(l.get("run_id") or "", 0)
        cum_toks = toks if reset else (sess_ctx_accum.get(key, 0) + toks)
        sess_ctx_accum[key] = cum_toks

        bucket = depth_stats.setdefault(fam, {}).setdefault(
            depth, {"total": 0, "submitted": 0, "expired": 0, "escalated": 0}
        )
        bucket["total"] += 1
        if st == "submitted":
            bucket["submitted"] += 1
        elif st == "expired":
            bucket["expired"] += 1
        elif st == "escalated":
            bucket["escalated"] += 1

        if toks > 0:
            bfloor = _ctx_bucket(cum_toks)
            cb = ctx_stats.setdefault(fam, {}).setdefault(
                bfloor, {"total": 0, "submitted": 0, "expired": 0, "escalated": 0}
            )
            cb["total"] += 1
            if st == "submitted":
                cb["submitted"] += 1
            elif st == "expired":
                cb["expired"] += 1
            elif st == "escalated":
                cb["escalated"] += 1

    families = list(dict.fromkeys([*(config.models or []), *depth_stats.keys(), "claude", "gemini", "gpt"]))
    current: dict[str, int] = {}
    recommended: dict[str, int] = {}
    reasons: dict[str, str] = {}
    cur_ctx_map = dict(getattr(config, "max_context_tokens_by_family", None) or {"claude": 120_000, "gemini": 90_000, "gpt": 80_000})
    current_ctx: dict[str, int] = {}
    recommended_ctx: dict[str, int] = {}
    ctx_reasons: dict[str, str] = {}

    for fam in families:
        cur = get_compact_cadence(config, db, fam)
        current[fam] = cur
        rec = cur
        reason = "insufficient_samples"
        fstats = depth_stats.get(fam, {})
        degraded_at = None
        for k in sorted(fstats):
            if k < 2:
                continue
            b = fstats[k]
            if b["total"] >= min_samples and (b["expired"] + b["escalated"]) / b["total"] >= 0.35:
                degraded_at = k
                break
        if degraded_at is not None:
            rec = max(2, degraded_at - 1)
            reason = f"degradation_at_depth_{degraded_at}"
        elif cur in fstats and fstats[cur]["total"] >= min_samples:
            b = fstats[cur]
            if b["submitted"] / b["total"] >= 0.85:
                rec = min(8, cur + 1)
                reason = f"high_submit_rate_at_depth_{cur}"
            else:
                reason = "stable"
        recommended[fam] = rec
        reasons[fam] = reason

        # Context-size bucket learning
        cur_c = int(cur_ctx_map.get(fam, 90_000))
        current_ctx[fam] = cur_c
        rec_c = cur_c
        c_reason = "insufficient_samples"
        fc = ctx_stats.get(fam, {})
        ctx_degraded = None
        for edge in sorted(fc):
            if edge < 40_000:
                continue
            b = fc[edge]
            if b["total"] >= min_samples and (b["expired"] + b["escalated"]) / b["total"] >= 0.35:
                ctx_degraded = edge
                break
        if ctx_degraded is not None:
            rec_c = max(40_000, ctx_degraded)
            c_reason = f"context_degradation_at_{ctx_degraded}"
        else:
            cur_bucket = _ctx_bucket(cur_c)
            if cur_bucket in fc and fc[cur_bucket]["total"] >= min_samples:
                b = fc[cur_bucket]
                if b["submitted"] / b["total"] >= 0.85:
                    rec_c = min(240_000, cur_c + 20_000)
                    c_reason = f"high_submit_rate_at_{cur_bucket}"
                else:
                    c_reason = "stable"
        recommended_ctx[fam] = rec_c
        ctx_reasons[fam] = c_reason

    if apply and (recommended != current or recommended_ctx != current_ctx):
        config.compact_cadence_by_family = dict(recommended)
        config.max_context_tokens_by_family = dict(recommended_ctx)
        try:
            config.save()
        except OSError:
            pass

    return {
        "total_compactions": len(compactions),
        "current_cadence": current,
        "recommended_cadence": recommended,
        "reasons": reasons,
        "current_max_context_tokens": current_ctx,
        "recommended_max_context_tokens": recommended_ctx,
        "context_reasons": ctx_reasons,
        "depth_stats": {fam: {str(k): v for k, v in sorted(d.items())} for fam, d in depth_stats.items()},
        "context_bucket_stats": {fam: {str(k): v for k, v in sorted(d.items())} for fam, d in ctx_stats.items()},
    }

