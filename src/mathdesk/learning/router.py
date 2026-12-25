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

