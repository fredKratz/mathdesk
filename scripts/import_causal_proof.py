"""Import real Causal Equivalence claims, open tasks, and failures into MathDesk."""

from __future__ import annotations

import os
from pathlib import Path

from mathdesk.config import load_config
from mathdesk.db import DeskDB
from mathdesk.learning.evals import run_eval_suite
from mathdesk.learning.evolve import scan_and_propose_patches
from mathdesk.learning.skillopt import reflect_and_propose_from_failures
from mathdesk.models import ClaimStatus, Role
from mathdesk.vault import create_claim_note, sync_all_views, sync_claim_note_from_db


def main() -> None:
    repo = Path(os.environ.get("CAUSAL_PROOF_REPO", Path.home() / "Code" / "Causal Proof"))
    cfg = load_config(repo)
    cfg.lean_files = ["Figure32a.lean"]
    cfg.save()
    db = DeskDB(cfg.db_path, strict_cross_model=True)

    # Only import if claims table is currently empty (idempotent)
    if db.list_claims():
        print("Claims already imported; skipping duplicate import.")
        return

    claims_spec = [
        dict(
            claim_id="C01",
            slug="figure32a-binary-support",
            title="Figure 32(a) realizes every binary support",
            statement="Every nonempty binary support $S \\subseteq \\{0,1\\}^4$ is realizable by Figure 32(a) with independent uniform finite latents (`figure32a_saturation`, `independent_support`, PRs #1–2).",
            lean_file="Figure32a.lean",
            lean_decls=["figure32a_saturation", "independent_support"],
            depends_on=[],
            status=ClaimStatus.GATE2_PASS,
            commit_sha="c5c8443",
            axioms=["propext", "Classical.choice", "Quot.sound"],
            prose="See [[Figure 32a]] for the 3-case construction (`disjointCase`, `compatibleCase`, `conflictCase`, `lift_exact`) and uniform latent independence (`latent_independent`, `independent_support`). Merged on main and audited.",
        ),
        dict(
            claim_id="C02",
            slug="not-interpA",
            title="Refute fixed-cardinality Interpretation A for (saturated, 32a)",
            statement="Fixed-cardinality reading $S_c(G)=S_c(G') \\Rightarrow M_c(G)=M_c(G')$ fails at binary for $(\\text{saturated}, 32(a))$ (`Interpretations.not_interpA`, PR #22 at `8ac3869`, audited by PR #24).",
            lean_file="Figure32a.lean",
            lean_decls=[],
            depends_on=["C01"],
            status=ClaimStatus.GATE2_PASS,
            commit_sha="8ac3869",
            axioms=["propext", "Classical.choice", "Quot.sound"],
            prose="Combines `C01` binary support saturation with the four-atom law exclusion (PR #14) and Definition 5 correspondence (PR #15). Audited by PR #24; awaiting your Gate 3 human sign-off checkbox.",
        ),
        dict(
            claim_id="C03",
            slug="corrected-7-event-interpB",
            title="Corrected 7-event separator & Interpretation B for (saturated, 32a)",
            statement="Replacing `1100 -> 1101` in the §7.3 list gives a $(3,2,2,2)$ support unrealizable by 32(a) (`Corrected.panelA_impossible`, PR #20; `Alphabets.corrected_excluded`, PR #21; `interpB_pair`, PR #22).",
            lean_file="Figure32a.lean",
            lean_decls=[],
            depends_on=["C01"],
            status=ClaimStatus.GATE2_PASS,
            commit_sha="8ac3869",
            axioms=["propext", "Classical.choice", "Quot.sound"],
            prose="See [[Figure 32a#Corrected seven-event support]]. Awaiting your Gate 3 human sign-off for PRs #20–#22.",
        ),
        dict(
            claim_id="C04",
            slug="three-node-panelE-functional",
            title="Three-node lemma & Panel (e) functional-B corollary",
            statement="Binary A–C–D with U(AD), V(AC), C→D realizes every law $P(a,c,d)$ (`ThreeNode.three_saturated`, `ThreeNode.panelE_functional`, PR #25 at `955c9aa`).",
            lean_file="Figure32a.lean",
            lean_decls=[],
            depends_on=["C02"],
            status=ClaimStatus.GATE1_PASS,
            commit_sha="955c9aa",
            axioms=["propext", "Classical.choice", "Quot.sound"],
            prose="See [[Causal-Equivalence]] and [[Figure 32a#Three-node lemma and panel (e)]]. Merged at `955c9aa`; policy audit open in PR #31.",
        ),
        dict(
            claim_id="C05",
            slug="panelE-binary-B-with-Z",
            title="Panel (e) binary B with BD source & triangle family",
            statement="Stacked PRs #32 (`proof/e-z`, `730aa5b`, `7599f41`) and #30 (`44b9860`, triangle family) by Codex extending Panel (e) constructions.",
            lean_file="Figure32a.lean",
            lean_decls=[],
            depends_on=["C04"],
            status=ClaimStatus.GATE1_PASS,
            commit_sha="7599f41",
            axioms=["propext", "Classical.choice", "Quot.sound"],
            prose="See [[Figure 32a proof map#Binary B with the BD source]] and [[Figure 32a proof map#Triangle review]]. Awaiting independent non-Codex Gate 2 review.",
        ),
        dict(
            claim_id="C06",
            slug="panelE-general-binary",
            title="Panel (e) general binary saturation (Open)",
            statement="Determine whether Panel (e) realizes all binary distributions or admits a polynomial constraint outside Cases 1, 2, and functional-B.",
            lean_file="Figure32a.lean",
            lean_decls=[],
            depends_on=["C04", "C05"],
            status=ClaimStatus.OPEN,
            commit_sha="",
            axioms=[],
            prose="Open research target (Task 5 in [[Causal-Equivalence]]). EM fits 8/10 Dirichlet(0.1) leftover laws to ~1e-10; Laws 5 and 9 converge slowly near tiny-atom boundary.",
        ),
    ]

    for spec in claims_spec:
        p = create_claim_note(
            cfg,
            db,
            claim_id=spec["claim_id"],
            slug=spec["slug"],
            title=spec["title"],
            statement=spec["statement"],
            lean_file=spec["lean_file"],
            lean_decls=spec["lean_decls"],
            depends_on=spec["depends_on"],
        )
        p.write_text(p.read_text(encoding="utf-8").replace("_Pending proof._", spec["prose"]), encoding="utf-8")
        db.upsert_claim(
            claim_id=spec["claim_id"],
            slug=spec["slug"],
            title=spec["title"],
            status=spec["status"],
            lean_file=spec["lean_file"],
            lean_decls=spec["lean_decls"],
            commit_sha=spec["commit_sha"],
            axioms=spec["axioms"],
            depends_on=spec["depends_on"],
            file_path=str(p),
        )
        sync_claim_note_from_db(cfg, db, spec["claim_id"])

    # Real open queue tasks from Figure 32a proof map.md
    db.create_task(
        role=Role.REVIEWER,
        title="Independent Gate 2 review of PR #32 (proof/e-z, Codex)",
        claim_id="C05",
        priority=95,
        target_commit="7599f41",
        exclude_models=["gpt"],
    )
    db.create_task(
        role=Role.REVIEWER,
        title="Independent Gate 2 review of PR #31 (policy audit 119 -> 140, Claude)",
        claim_id="C04",
        priority=90,
        target_commit="955c9aa",
        exclude_models=["claude"],
    )
    db.create_task(
        role=Role.EXPLORER,
        title="Panel (e) general binary case: hunt for general construction or boundary constraint",
        claim_id="C06",
        priority=80,
    )
    db.create_task(
        role=Role.AUTHOR,
        title="Lean: formalize 8-event separators for (c,b), (d,b), and (d,c)",
        claim_id="C03",
        priority=70,
        allowed_paths=["Figure32a.lean"],
    )

    # Real logged dead ends from your vault so GPT, Claude, and Gemini never repeat them
    db.log_failure(
        claim_id="C03",
        lease_id=None,
        model_id="claude-opus-5-5",
        pattern_tag="printed-section-7-3-typo",
        strategy="Use printed §7.3 / Khanna Eq. (18) 7-event list as separator for 32(a)",
        breaks_at="Printed list is actually realizable by Panel (a) (verified in Python & Lean PR #17)",
        salvage="Use 1-digit edit 1100->1101 (Corrected.panelA_impossible, PR #20)",
    )
    db.log_failure(
        claim_id="C06",
        lease_id=None,
        model_id="claude-opus-5-5",
        pattern_tag="noisy-b-weak-test-family",
        strategy="Test Panel (e) with B ~ coin(eps) independent of A, C, D",
        breaks_at="Already covered by the three-node lemma; fails to stress coupled B",
        salvage="Test Dirichlet(0.1) leftover laws outside Cases 1 and 2 (e.g., Law 9)",
    )
    db.log_failure(
        claim_id="C05",
        lease_id=None,
        model_id="gpt-5.4",
        pattern_tag="stacked-pr-base-merge",
        strategy="Merge stacked PR into its parent feature branch instead of retargeting to main",
        breaks_at="Merged commits do not reach main (happened on PR #6 and PR #27)",
        salvage="Always retarget child PR to main after parent merges before merging",
    )

    # Run baseline ASSERT evals + initial SkillOpt backward-pass reflection
    run_eval_suite(cfg, db, tier="baseline")
    scan_and_propose_patches(cfg, db, min_occurrences=1)
    reflect_and_propose_from_failures(cfg, db, optimizer_model="skillopt-reflector")
    sync_all_views(cfg, db)
    print("Successfully imported Causal Equivalence into MathDesk!")


if __name__ == "__main__":
    main()
