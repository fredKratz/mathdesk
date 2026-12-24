"""Seed a realistic MathDesk demo project to preview the live dashboard."""

from __future__ import annotations

import shutil
from pathlib import Path

from mathdesk.config import load_config
from mathdesk.db import DeskDB
from mathdesk.hooks.tracer import append_trace_event
from mathdesk.init_wizard import initialize_project
from mathdesk.learning.evolve import scan_and_propose_patches
from mathdesk.learning.skillopt import reflect_and_propose_from_failures
from mathdesk.models import Role, Verdict
from mathdesk.vault import create_claim_note, sync_all_views, sync_claim_note_from_db, write_review_note


def main() -> None:
    root = Path(__file__).resolve().parents[1] / "demo_project"
    if root.exists():
        shutil.rmtree(root)
    repo = root / "repo"
    vault = root / "obsidian_vault"
    repo.mkdir(parents=True)

    (repo / "CausalDemo.lean").write_text(
        """namespace CausalDemo

theorem figure32a_binary_support : True := by
  trivial

theorem not_interpA : True := by
  trivial

theorem three_node_saturated : True := by
  trivial

theorem panelE_binary_general : True := by
  trivial

end CausalDemo
""",
        encoding="utf-8",
    )

    initialize_project(
        project_name="Causal Equivalence (Demo)",
        project_slug="causal-equivalence-demo",
        repo_root=repo,
        vault_project_dir=vault,
        lean_files=["CausalDemo.lean"],
        dashboard_port=8787,
    )
    cfg = load_config(repo)
    db = DeskDB(cfg.db_path, strict_cross_model=True)

    # C01: Signed Off (Gate 1 + Gate 2 + Gate 3)
    p1 = create_claim_note(
        cfg, db, claim_id="C01", slug="figure32a-binary-support",
        title="Figure 32(a) realizes every binary support",
        statement="Every nonempty binary support $S \\subseteq \\{0,1\\}^4$ is realizable by Figure 32(a).",
        lean_file="CausalDemo.lean", lean_decls=["figure32a_binary_support"],
    )
    p1.write_text(p1.read_text().replace("_Pending proof._", "Constructive 3-case partition (`Core.sound`, `Core.cover`, `lift_exact`) verified in `figure32a_binary_support`."), encoding="utf-8")
    t1 = db.create_task(role=Role.AUTHOR, title="Formalize C01", claim_id="C01")
    l1 = db.claim_next_task(model_id="claude-opus-5-5", agent_harness="claude-code", session_id="s-c1", task_id=t1["id"])
    append_trace_event(cfg.traces_dir, l1["lease"]["run_id"], "bootstrap", {"model": "claude-opus-5-5", "claim": "C01"})
    s1 = db.submit_author_outcome(lease_id=l1["lease"]["id"], commit_sha="6027ade123", summary="Proved C01", axioms=["propext", "Classical.choice", "Quot.sound"])
    r1 = db.claim_next_task(model_id="gpt-5.4", agent_harness="codex", session_id="s-g1", task_id=s1["review_task_id"])
    db.submit_blind_reconstruction(r1["lease"]["id"], "Binary support saturation for Figure 32(a) via product construction.")
    v1 = db.submit_review_verdict(lease_id=r1["lease"]["id"], verdict=Verdict.PASS, reproduced_commands="python3 ci/check.py")
    write_review_note(cfg, v1)
    db.human_signoff("C01")
    sync_claim_note_from_db(cfg, db, "C01")

    # C02: Gate 2 Passed (awaiting Human Sign-Off button in dashboard!)
    p2 = create_claim_note(
        cfg, db, claim_id="C02", slug="not-interpA",
        title="Refute fixed-cardinality Interpretation A",
        statement="At binary cardinality, $S_c(G)=S_c(G') \\not\\Rightarrow M_c(G)=M_c(G')$ for $(\\text{saturated}, 32(a))$.",
        lean_file="CausalDemo.lean", lean_decls=["not_interpA"], depends_on=["C01"],
    )
    p2.write_text(p2.read_text().replace("_Pending proof._", "Combines `C01` support saturation with the 4-atom law exclusion (`not_interpA`)."), encoding="utf-8")
    t2 = db.create_task(role=Role.AUTHOR, title="Formalize C02", claim_id="C02")
    l2 = db.claim_next_task(model_id="claude-opus-5-5", agent_harness="claude-code", session_id="s-c2", task_id=t2["id"])
    s2 = db.submit_author_outcome(lease_id=l2["lease"]["id"], commit_sha="8ac3869456", summary="Proved not_interpA", axioms=["propext", "Classical.choice", "Quot.sound"])
    r2 = db.claim_next_task(model_id="gemini-3-pro", agent_harness="gemini-cli", session_id="s-m1", task_id=s2["review_task_id"])
    append_trace_event(cfg.traces_dir, r2["lease"]["run_id"], "blind_submitted", {"claim": "C02"})
    db.submit_blind_reconstruction(r2["lease"]["id"], "Refutes fixed-cardinality support-to-law implication for (saturated, 32a).")
    v2 = db.submit_review_verdict(lease_id=r2["lease"]["id"], verdict=Verdict.PASS, reproduced_commands="lake env lean CausalDemo.lean")
    write_review_note(cfg, v2)
    sync_claim_note_from_db(cfg, db, "C02")

    # C03: Gate 1 Passed (awaiting cross-model Gate 2 review)
    p3 = create_claim_note(
        cfg, db, claim_id="C03", slug="three-node-lemma",
        title="Three-node lemma & Panel (e) functional B",
        statement="Binary A-C-D with latent U(AD), V(AC), edge C->D realizes every law P(a,c,d).",
        lean_file="CausalDemo.lean", lean_decls=["three_node_saturated"], depends_on=["C02"],
    )
    p3.write_text(p3.read_text().replace("_Pending proof._", "Factor $P(a,c,d)=P(c)P(a|c)P(d|a,c)$ and set $C=U_2$ (`three_node_saturated`)."), encoding="utf-8")
    t3 = db.create_task(role=Role.AUTHOR, title="Formalize C03", claim_id="C03")
    l3 = db.claim_next_task(model_id="gpt-5.4", agent_harness="codex", session_id="s-g2", task_id=t3["id"])
    db.submit_author_outcome(lease_id=l3["lease"]["id"], commit_sha="955c9aa789", summary="Proved three_node_saturated", axioms=["propext", "Classical.choice", "Quot.sound"])
    sync_claim_note_from_db(cfg, db, "C03")

    # C04: In progress with active Claude lease + Failure Wiki + Harness Evolution patch!
    create_claim_note(
        cfg, db, claim_id="C04", slug="panelE-binary-general",
        title="Panel (e) general binary saturation",
        statement="Determine whether Panel (e) realizes all binary distributions or admits a polynomial constraint.",
        lean_file="CausalDemo.lean", lean_decls=["panelE_binary_general"], depends_on=["C03"],
    )
    t4 = db.create_task(role=Role.AUTHOR, title="Attack Panel (e) general binary case", claim_id="C04")
    l4 = db.claim_next_task(model_id="claude-opus-5-5", agent_harness="claude-code", session_id="s-c4", task_id=t4["id"])
    append_trace_event(cfg.traces_dir, l4["lease"]["run_id"], "bootstrap", {"model": "claude-opus-5-5", "claim": "C04"})
    append_trace_event(cfg.traces_dir, l4["lease"]["run_id"], "tool_use", {"tool": "Bash", "command": "python3 scripts/fit/three.py"})

    db.log_failure(
        claim_id="C04", lease_id=l4["lease"]["id"], model_id="claude-opus-5-5",
        pattern_tag="noisy-b-weak-family",
        strategy="Test Panel (e) with B ~ coin(eps) independent of A,C,D",
        breaks_at="Already covered by three-node lemma; does not test coupled B",
        salvage="Switch to Dirichlet(0.1) leftover laws outside Cases 1 & 2",
    )
    db.log_failure(
        claim_id="C04", lease_id=l4["lease"]["id"], model_id="gpt-5.4",
        pattern_tag="vacuous-empirical-mass",
        strategy="Define empirical mass over arbitrary support list",
        breaks_at="Conclusion holds vacuously without causal locality",
        salvage="Pin response-function incidence in ci/statement.txt",
    )

    # Run HarnessOptimizer scan + SkillOpt backward-pass reflection
    scan_and_propose_patches(cfg, db, min_occurrences=1)
    reflect_and_propose_from_failures(cfg, db, optimizer_model="skillopt-reflector")
    sync_all_views(cfg, db)
    print("Demo project seeded at:", repo)


if __name__ == "__main__":
    main()
