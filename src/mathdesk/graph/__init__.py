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
    cwd: Path | str | None = None,
) -> dict[str, Any]:
    """Run the Lean reader over compiled claims. Loads them without running any of their code."""
    modules: dict[str, list[str]] = {}
    count: dict[str, int] = defaultdict(int)
    for c in claims:
        count[c.module] += 1
        modules.setdefault(c.module, []).extend(h for h in c.headlines if h not in modules.get(c.module, []))
    args = [
        f"settings={','.join(settings)}",
        f"shared={','.join(m for m, n in count.items() if n > 1)}",
        *(f"{m}={','.join(hs)}" for m, hs in modules.items()),
    ]
    env = {**os.environ, "LEAN_PATH": os.pathsep.join(str(p) for p in lean_path)}
    res = subprocess.run(
        [lean, "--run", str(READER), *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout, check=False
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


def _namespace(name: str) -> str:
    return name.rpartition(".")[0]


def _owners(claims: list[ClaimSource], decls: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Which claim each declaration belongs to. In a shared file, the claim with the closest namespace."""
    by_module: dict[str, list[ClaimSource]] = defaultdict(list)
    for c in claims:
        by_module[c.module].append(c)
    out: dict[str, str] = {}
    for n, d in decls.items():
        here = by_module[d["module"]]
        if len(here) == 1:
            out[n] = here[0].claim_id
            continue
        named = [c for c in here if n in c.headlines]
        best, size = "", 0
        for c in named or here:
            for ns in {_namespace(h) for h in c.headlines}:
                if ns and (n == ns or n.startswith(ns + ".")) and len(ns) > size:
                    best, size = c.claim_id, len(ns)
        if best or named:
            out[n] = best or named[0].claim_id
    return out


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
    full = {(h["module"], h["asked"]): h["name"] for h in data["headlines"]}
    missing = [
        {"claim": c.claim_id, "theorem": h} for c in claims for h in c.headlines if not full.get((c.module, h))
    ]
    claims = [
        ClaimSource(c.claim_id, c.module, [full[c.module, h] for h in c.headlines if full.get((c.module, h))])
        for c in claims
    ]
    order = {c.claim_id: i for i, c in enumerate(claims)}
    decls = {d["name"]: d for d in data["decls"]}
    deps = {n: d["deps"] for n, d in decls.items()}
    owner = _owners(claims, decls)

    by_fp: dict[str, list[str]] = defaultdict(list)
    for n, d in decls.items():
        if d["theorem"] and not d["auto"] and n in owner:
            by_fp[d["fp"]].append(n)

    links: list[dict[str, Any]] = []
    for c in claims:
        found: dict[tuple[str, bool], set[str]] = defaultdict(set)
        for n in _reachable(c.headlines, deps):
            d = decls.get(n)
            if not d or not d["theorem"] or d["auto"] or n not in owner:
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
        claim = owner.get(h["headline"])
        if claim is None:
            continue
        by = sorted(
            (b for b in h["by"] if owner.get(b["theorem"], claim) != claim),
            key=lambda b: (len(b["remaining"]), b["theorem"]),
        )
        state = ""
        if cls == "assumption":
            state = "open" if not by else "discharged" if not by[0]["remaining"] else "partial"
        hyps.append(
            {
                "claim": claim, "headline": h["headline"], "name": h["name"], "type": h["type"],
                "class": cls, "simple": h["simple"], "bundled": h["bundled"], "state": state,
                # Something still to prove, as opposed to a limit or a fact about the theorem's own inputs.
                "gap": cls == "assumption" and not (h["simple"] or h["bundled"] or h["input"]),
                "by": [{**b, "claim": owner[b["theorem"]]} for b in by],
            }
        )  # fmt: skip
        for b in by if state in ("discharged", "partial") else []:
            if state == "discharged" and b["remaining"]:
                continue
            links.append(
                {"kind": "discharges" if state == "discharged" else "partly_discharges",
                 "source": owner[b["theorem"]], "target": claim, "copied": False,
                 "decls": [b["theorem"]], "hypothesis": h["name"]}
            )  # fmt: skip

    conditional: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for h in hyps:
        if h["class"] == "assumption" and h["state"] != "discharged":
            conditional[h["claim"]].append(h)

    listed = {n for c in claims for n in c.headlines}
    unlisted: dict[str, list[str]] = defaultdict(list)
    # Only end results: a theorem another theorem of the same claim uses is just a step.
    steps = {x for n, ds in deps.items() if decls[n]["theorem"] for x in ds if owner.get(x) == owner.get(n)}
    for t in data["conditional_theorems"]:
        if t["name"] in owner and t["name"] not in listed and t["name"] not in steps:
            unlisted[owner[t["name"]]].append(t["name"])

    uses = [(x["source"], x["target"]) for x in links if x["kind"] == "uses"]
    said = {(s, t) for s, ts in (declared or {}).items() for t in ts}
    known = set(order)
    return {
        "missing": missing,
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
    out = ["# Claim graph", ""]
    if graph["missing"]:
        out += ["## Theorems not found", "", *(f"- {m['claim']}: `{m['theorem']}`" for m in graph["missing"]), ""]
    out += ["## Conditional claims", ""]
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
