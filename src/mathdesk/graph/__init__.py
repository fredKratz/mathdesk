"""Typed links between claims, read from compiled Lean files rather than typed by hand."""

from __future__ import annotations

import json
import os
import subprocess
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

READER = Path(__file__).with_name("ClaimGraph.lean")


@dataclass
class ClaimSource:
    """A claim, the Lean module that proves it, and its main theorems."""

    claim_id: str
    module: str
    headlines: list[str] = field(default_factory=list)


def read_lean(
    claims: Iterable[ClaimSource],
    *,
    lean: str = "lean",
    lean_path: Iterable[Path | str] = (),
    settings: Iterable[str] = (),
    timeout: int = 1800,
) -> dict[str, Any]:
    """Run the Lean reader over compiled claims. Loads them without running any of their code."""
    args = [f"settings={','.join(settings)}", *(f"{c.module}={','.join(c.headlines)}" for c in claims)]
    env = {**os.environ, "LEAN_PATH": os.pathsep.join(str(p) for p in lean_path)}
    res = subprocess.run(
        [lean, "--run", str(READER), *args], env=env, capture_output=True, text=True, timeout=timeout, check=False
    )
    if res.returncode != 0:
        raise ValueError(f"the Lean reader failed: {(res.stderr or res.stdout).strip()[-2000:]}")
    return json.loads(res.stdout.strip().splitlines()[-1])


def _reachable(start: Iterable[str], deps: dict[str, list[str]]) -> set[str]:
    seen: set[str] = set()
    todo = list(start)
    while todo:
        n = todo.pop()
        if n not in seen:
            seen.add(n)
            todo.extend(deps.get(n, ()))
    return seen


def build_graph(
    claims: list[ClaimSource],
    data: dict[str, Any],
    *,
    declared: dict[str, list[str]] | None = None,
    cases: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Turn the reader's output into links. `claims` must be in the order they were created.

    `cases` maps a headline to hypotheses someone has confirmed only limit its scope. Any other
    hypothesis that is not a project setting counts as an assumption.
    """
    claim_of = {c.module: c.claim_id for c in claims}
    order = {c.claim_id: i for i, c in enumerate(claims)}
    decls = {d["name"]: d for d in data["decls"]}
    deps = {n: d["deps"] for n, d in decls.items()}
    owner = {n: claim_of[d["module"]] for n, d in decls.items()}

    by_fp: dict[str, list[str]] = defaultdict(list)
    for n, d in decls.items():
        if d["theorem"] and not d["auto"]:
            by_fp[d["fp"]].append(n)

    links: list[dict[str, Any]] = []
    for c in claims:
        found: dict[tuple[str, bool], set[str]] = defaultdict(set)
        for n in _reachable(c.headlines, deps):
            d = decls.get(n)
            if not d or not d["theorem"] or d["auto"]:
                continue
            here = owner[n]
            if here != c.claim_id:
                found[here, False].add(n)
            # The same proof in an earlier claim: the earliest one is taken as the original.
            first = min(by_fp[d["fp"]], key=lambda m: order[owner[m]])
            if order[owner[first]] < order[here] and owner[first] != c.claim_id:
                found[owner[first], True].add(first)
        direct = {t for t, copied in found if not copied}
        for (target, copied), names in sorted(found.items(), key=lambda kv: (order[kv[0][0]], kv[0][1])):
            if copied and target in direct:
                continue
            links.append(
                {"kind": "uses", "source": c.claim_id, "target": target, "copied": copied, "decls": sorted(names)}
            )

    hyps: list[dict[str, Any]] = []
    for h in data["hypotheses"]:
        if h["setting"]:
            cls = "setting"
        elif h["name"] in (cases or {}).get(h["headline"], []):
            cls = "case"
        else:
            cls = "assumption"
        by = sorted(h["by"], key=lambda b: (len(b["remaining"]), b["theorem"]))
        state = ""
        if cls == "assumption":
            state = "open" if not by else "discharged" if not by[0]["remaining"] else "partial"
        claim = claim_of[h["module"]]
        hyps.append(
            {
                "claim": claim, "headline": h["headline"], "name": h["name"], "type": h["type"],
                "class": cls, "simple": h["simple"], "bundled": h["bundled"], "state": state,
                "by": [{**b, "claim": claim_of[b["module"]]} for b in by],
            }
        )  # fmt: skip
        for b in by if state in ("discharged", "partial") else []:
            if state == "discharged" and b["remaining"]:
                continue
            links.append(
                {"kind": "discharges" if state == "discharged" else "partly_discharges",
                 "source": claim_of[b["module"]], "target": claim, "copied": False,
                 "decls": [b["theorem"]], "hypothesis": h["name"]}
            )  # fmt: skip

    conditional: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for h in hyps:
        if h["class"] == "assumption" and h["state"] != "discharged":
            conditional[h["claim"]].append(h)

    listed = {n for c in claims for n in c.headlines}
    unlisted: dict[str, list[str]] = defaultdict(list)
    # Only end results: a theorem another theorem of the same claim uses is just a step.
    steps = {x for n, ds in deps.items() if decls[n]["theorem"] for x in ds if owner.get(x) == owner[n]}
    for t in data["conditional_theorems"]:
        if t["name"] not in listed and t["name"] not in steps:
            unlisted[claim_of[t["module"]]].append(t["name"])

    uses = [(x["source"], x["target"]) for x in links if x["kind"] == "uses"]
    said = {(s, t) for s, ts in (declared or {}).items() for t in ts}
    known = set(order)
    return {
        "links": links,
        "hypotheses": hyps,
        "conditional": dict(conditional),
        "unlisted_conditional": dict(unlisted),
        "undeclared_uses": [u for u in dict.fromkeys(uses) if u not in said] if declared is not None else [],
        "unconfirmed_declared": sorted(
            (x for x in said if set(x) <= known and x not in uses), key=lambda x: (order[x[0]], order[x[1]])
        ),
    }


def _short(text: str, limit: int = 160) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def render_report(graph: dict[str, Any]) -> str:
    """Plain Markdown summary of what the graph found."""
    out = ["# Claim graph", "", "## Conditional claims", ""]
    if not graph["conditional"]:
        out.append("None.")
    simple = [h for hs in graph["conditional"].values() for h in hs if h["simple"] and not h["bundled"]]
    for claim, all_hs in graph["conditional"].items():
        hs = [h for h in all_hs if h not in simple]
        if not hs:
            continue
        out.append(f"### {claim}")
        for h in hs:
            kind = "facts bundled in data" if h["bundled"] else h["state"]
            out.append(f"- `{h['headline']}` needs `{h['name']}` ({kind}): `{_short(h['type'])}`")
            for b in h["by"][:3]:
                out.append(f"  - partly proved by `{b['theorem']}`, still needs: `{_short('; '.join(b['remaining']))}`")
        out.append("")
    out += ["## Side conditions to classify as cases or assumptions", ""]
    out += [f"- `{h['headline']}`: `{_short(h['type'])}`" for h in simple] or ["None."]
    out += ["", "## Discharged assumptions", ""]
    for h in graph["hypotheses"]:
        if h["state"] == "discharged":
            out.append(f"- `{h['headline']}`: `{h['name']}` is proved by `{h['by'][0]['theorem']}`")
    out += ["", "## Conditional theorems not listed as headlines", ""]
    for claim, names in graph["unlisted_conditional"].items():
        out.append(f"- {claim}: {', '.join(f'`{n}`' for n in names)}")
    out += ["", "## Uses", "", "| Claim | Uses | How | Theorems |", "| --- | --- | --- | --- |"]
    for x in graph["links"]:
        if x["kind"] == "uses":
            how = "copied" if x["copied"] else "imported"
            out.append(f"| {x['source']} | {x['target']} | {how} | {len(x['decls'])} |")
    for title, key in (("Used but not declared", "undeclared_uses"), ("Declared but not seen in Lean", "unconfirmed_declared")):
        out += ["", f"## {title}", ""]
        out += [f"- {s} → {t}" for s, t in graph[key]] or ["None."]
    return "\n".join(out) + "\n"
