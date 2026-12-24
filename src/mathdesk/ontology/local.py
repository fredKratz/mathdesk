"""The local ontology: one problem's claims, what they still assume, how they connect, and their dead ends."""

from __future__ import annotations

import csv
import glob
import json
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any

from mathdesk.config import ProjectConfig
from mathdesk.db import DeskDB, iso
from mathdesk.graph import ClaimSource, build_graph, read_lean
from mathdesk.ontology.notation import readable
from mathdesk.vault import atomic_write

PASSED = ("gate1_pass", "gate2_pass", "signed_off")
LABELS = ("gap", "input")


def _scan_file(cfg: ProjectConfig) -> Path:
    return cfg.mathdesk_dir / "ontology" / "lean.json"


def load_scan(cfg: ProjectConfig) -> dict[str, Any] | None:
    try:
        return json.loads(_scan_file(cfg).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def _claims_in_order(db: DeskDB) -> list[dict[str, Any]]:
    """Claims in the order they were created, so that a copied proof is credited to the first claim."""
    conn = db._connect()
    try:
        ids = [r[0] for r in conn.execute("SELECT id FROM claims ORDER BY rowid")]
    finally:
        conn.close()
    claims = {c["id"]: c for c in db.list_claims()}
    return [claims[i] for i in ids if i in claims]


def _headline_table(cfg: ProjectConfig) -> dict[str, list[str]]:
    out: dict[str, list[str]] = defaultdict(list)
    if cfg.ontology_headlines:
        text = (cfg.repo_path / cfg.ontology_headlines).read_text(encoding="utf-8")
        for row in csv.reader((x for x in text.splitlines() if x.strip() and x[0] != "#"), delimiter="\t"):
            if len(row) >= 3 and row[2]:
                out[row[0]].append(row[2])
    return out


def scan(cfg: ProjectConfig, db: DeskDB, *, timeout: int = 1800) -> dict[str, Any]:
    """Read every compiled claim and save what the Lean shows. Reading runs none of the claims' code."""
    if cfg.ontology_build:
        res = subprocess.run(
            cfg.ontology_build, shell=True, cwd=cfg.repo_path, capture_output=True, text=True, timeout=timeout, check=False
        )
        if res.returncode != 0:
            raise ValueError(f"ontology_build failed: {(res.stderr or res.stdout).strip()[-2000:]}")
    path: list[str] = []
    for p in cfg.ontology_lean_path:
        full = Path(p).expanduser()
        path += sorted(glob.glob(str(full if full.is_absolute() else cfg.repo_path / full)))
    table = _headline_table(cfg)
    sources, skipped, commits, declared = [], [], {}, {}
    for c in _claims_in_order(db):
        lean_file = c["lean_file"]
        if cfg.ontology_module:
            module = cfg.ontology_module.replace("{claim}", c["id"])
        else:
            module = lean_file.removesuffix(".lean").replace("/", ".") if lean_file.endswith(".lean") else ""
        theorems = c["lean_decls"] or table.get(c["id"], [])
        if not module or not theorems:
            if lean_file.endswith(".lean"):
                skipped.append({"claim": c["id"], "reason": "names no theorems"})
            continue
        if not any((Path(p) / (module.replace(".", "/") + ".olean")).is_file() for p in path):
            skipped.append({"claim": c["id"], "reason": f"{module} is not compiled"})
            continue
        sources.append(ClaimSource(c["id"], module, list(theorems)))
        commits[c["id"]] = c["commit_sha"]
        declared[c["id"]] = c["depends_on"]
    if not sources:
        why = "; ".join(sorted({s["reason"] for s in skipped})) or "no claim has a Lean file"
        raise ValueError(f"nothing to read ({why}). Check ontology_lean_path and ontology_module in config.toml.")
    data = read_lean(
        sources, lean_path=path, settings=cfg.ontology_settings, timeout=timeout, cwd=cfg.repo_path
    )
    graph = build_graph(sources, data, declared=declared)
    out = {"scanned_at": iso(), "commits": commits, "skipped": skipped, "graph": graph}
    _scan_file(cfg).parent.mkdir(parents=True, exist_ok=True)
    atomic_write(_scan_file(cfg), json.dumps(out, ensure_ascii=False) + "\n")
    return out


def label_hypothesis(
    cfg: ProjectConfig, db: DeskDB, *, theorem: str, hypothesis: str, label: str, reason: str, by: str
) -> dict[str, Any]:
    """Correct whether a hypothesis is something to prove (`gap`) or just describes the inputs (`input`)."""
    if label not in LABELS:
        raise ValueError(f"label must be one of {', '.join(LABELS)}")
    if not (reason.strip() and by.strip()):
        raise ValueError("give a reason, and say who is setting the label")
    found = load_scan(cfg)
    if not found or not any(
        h["headline"] == theorem and h["name"] == hypothesis for h in found["graph"]["hypotheses"]
    ):
        raise ValueError(f"the last scan has no hypothesis {hypothesis} on {theorem}")
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO ontology_labels (theorem, hypothesis, label, reason, set_by, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (theorem, hypothesis, label, reason, by, iso()),
        )
    return {"theorem": theorem, "hypothesis": hypothesis, "label": label, "set_by": by}


def _labels(db: DeskDB) -> dict[tuple[str, str], str]:
    conn = db._connect()
    try:
        rows = conn.execute("SELECT theorem, hypothesis, label FROM ontology_labels ORDER BY id").fetchall()
        return {(r[0], r[1]): r[2] for r in rows}
    finally:
        conn.close()


def _dead_end(f: dict[str, Any]) -> dict[str, Any]:
    return {k: f[k] for k in ("id", "claim_id", "pattern_tag", "strategy", "breaks_at", "salvage", "created_at")}


def build_local(cfg: ProjectConfig, db: DeskDB) -> dict[str, Any]:
    """The problem as a tree: goal, branches (tracks), claims. Desk facts are live, Lean facts from the last scan."""
    rows = _claims_in_order(db)
    status = {c["id"]: c["status"] for c in rows}
    found = load_scan(cfg)
    graph = found["graph"] if found else {"links": [], "hypotheses": [], "undeclared_uses": []}
    labels = _labels(db)
    not_found: dict[str, list[str]] = defaultdict(list)
    for m in graph.get("missing", []):
        not_found[m["claim"]].append(m["theorem"])
    nodes: dict[str, dict[str, Any]] = {}
    for c in rows:
        read = bool(found) and c["id"] in found["commits"]
        nodes[c["id"]] = {
            "id": c["id"], "title": c["title"], "status": c["status"], "branch": c["track"] or "Main",
            "lean": "unread" if not read else "current" if found["commits"][c["id"]] == c["commit_sha"] else "changed",
            "not_found": not_found[c["id"]], "gaps": [], "limits": [], "closes": [], "uses": [], "used_by": [],
            "depends_on": [d for d in c["depends_on"] if d in status], "dead_ends": [], "working": [],
        }  # fmt: skip

    for h in graph["hypotheses"]:
        node = nodes.get(h["claim"])
        if not node or h["class"] != "assumption":
            continue
        label = labels.get((h["headline"], h["name"]))
        text = readable(h["type"])
        if label == "input" or not (h["gap"] or label == "gap"):
            if h["simple"] and label != "input":
                node["limits"].append({"theorem": h["headline"], "statement": text})
            continue
        by = [
            {"claim": b["claim"], "theorem": b["theorem"], "needs": [readable(x) for x in b["remaining"]],
             "passed": status.get(b["claim"]) in PASSED}
            for b in h["by"] if b["claim"] in status
        ]  # fmt: skip
        full = [b for b in by if not b["needs"]]
        same = next((g for g in node["gaps"] if (g["name"], g["statement"]) == (h["name"], text)), None)
        if same:
            same["theorems"].append(h["headline"])
            continue
        # A proof in a claim that has not passed a gate does not close anything yet.
        state = "closed" if any(b["passed"] for b in full) else "unchecked" if full else "partial" if by else "open"
        node["gaps"].append(
            {"name": h["name"], "statement": text, "theorems": [h["headline"]], "state": state,
             "closed_by": full, "partly_by": [] if full else by}
        )  # fmt: skip
        for b in full or by:
            closes = nodes[b["claim"]]["closes"]
            item = {"claim": h["claim"], "name": h["name"], "fully": not b["needs"]}
            if item not in closes:
                closes.append(item)

    unsaid = {tuple(x) for x in graph["undeclared_uses"]}
    for x in graph["links"]:
        if x["kind"] == "uses" and x["source"] in nodes and x["target"] in nodes:
            how = {"copied": x["copied"], "theorems": len(x["decls"]), "recorded": (x["source"], x["target"]) not in unsaid}
            nodes[x["source"]]["uses"].append({"claim": x["target"], **how})
            nodes[x["target"]]["used_by"].append({"claim": x["source"], **how})

    loose = []
    for f in db.list_failures():
        (nodes[f["claim_id"]]["dead_ends"] if f["claim_id"] in nodes else loose).append(_dead_end(f))
    for i in db.list_active_intents():
        if i["claim_id"] in nodes:
            nodes[i["claim_id"]]["working"].append({"session": i["session_id"], "summary": i["summary"]})

    branches: dict[str, list[str]] = defaultdict(list)
    for n in nodes.values():
        states = {g["state"] for g in n["gaps"]}
        n["reads"] = (
            "unread" if n["lean"] == "unread"
            else "conditional" if states - {"closed"}
            else "unread" if n["not_found"]  # what those theorems assume is unknown
            else "gaps closed" if states
            else "no gaps"
        )  # fmt: skip
        branches[n["branch"]].append(n["id"])
    return {
        "goal": cfg.project_name,
        "project": cfg.project_slug,
        "scanned_at": found["scanned_at"] if found else "",
        "skipped": found["skipped"] if found else [],
        "branches": [{"name": b, "claims": ids} for b, ids in branches.items()],
        "claims": nodes,
        "other_dead_ends": loose,
    }


def neighbours(local: dict[str, Any], claim_id: str) -> list[str]:
    """Claims linked to this one, closest first: gaps, then uses, then recorded dependencies."""
    n = local["claims"][claim_id]
    near = [b["claim"] for g in n["gaps"] for b in g["closed_by"] + g["partly_by"]]
    near += [c["claim"] for c in n["closes"]]
    near += n["depends_on"] + [i for i, m in local["claims"].items() if claim_id in m["depends_on"]]
    near += [u["claim"] for u in sorted(n["uses"] + n["used_by"], key=lambda u: -u["theorems"])]
    return [i for i in dict.fromkeys(near) if i != claim_id]
