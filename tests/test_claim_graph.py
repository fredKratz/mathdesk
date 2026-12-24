"""Claim graph: links read from compiled Lean files. Fixtures use core Lean only, no Mathlib."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from mathdesk.graph import ClaimSource, build_graph, read_lean, render_report

# A toolchain's own binary: elan's `lean` needs a default toolchain, which may not be set.
_INSTALLED = sorted((Path.home() / ".elan/toolchains").glob("*v4.33*/bin/lean"))
LEAN = str(_INSTALLED[-1]) if _INSTALLED else ""
pytestmark = pytest.mark.skipif(not LEAN, reason="Lean 4.33 is not installed")

FILES = {
    "Setup": """
def Good (n : Nat) : Prop := 0 < n
""",
    # The original of a proof that B copies.
    "A": """
import Setup
namespace A
def twice (n : Nat) : Nat := n + n
theorem helper (n : Nat) : twice n = n + n := rfl
theorem main (n : Nat) (h : Good n) : 0 < twice n := by
  rw [helper]; exact Nat.add_pos_left h n
end A
""",
    # Copies A under a new namespace, and assumes Rem.
    "B": """
import Setup
namespace B.Copy
def twice (n : Nat) : Nat := n + n
theorem helper (n : Nat) : twice n = n + n := rfl
theorem main (n : Nat) (h : Good n) : 0 < twice n := by
  rw [helper]; exact Nat.add_pos_left h n
end B.Copy
namespace B
def Rem : Prop := ∀ n : Nat, n ≤ n * n
theorem main_of (R : Rem) (n : Nat) (h : Good n) (_small : n ≤ 9) : 0 < Copy.twice n ∧ n ≤ n * n :=
  ⟨Copy.main n h, R n⟩
theorem step (R : Rem) : 3 ≤ 3 * 3 := R 3
theorem unlisted_of (R : Rem) : 3 ≤ 3 * 3 := step R
end B
""",
    # Imports B and proves what B assumed.
    "C": """
import B
namespace C
theorem rem : B.Rem := fun n => by
  cases n with
  | zero => exact Nat.le_refl 0
  | succ k => exact Nat.le_mul_of_pos_left (k+1) (Nat.succ_pos k)
theorem main (n : Nat) (h : Good n) (s : n ≤ 9) : 0 < B.Copy.twice n ∧ n ≤ n * n := B.main_of rem n h s
end C
""",
    # Assumes an unnamed statement that depends on its own variable.
    "D": """
import Setup
namespace D
theorem main (n : Nat) (h : Good n) (bound : ∀ k : Nat, k ≤ k * n) : 5 ≤ 5 * n := bound 5
end D
""",
    # Proves D's assumption, but only given something still open.
    "E": """
import Setup
namespace E
def Big (n : Nat) : Prop := ∀ k : Nat, 6 ≤ k → k ≤ k * n
theorem bound_of (n : Nat) (h : Good n) (_hB : Big n) : ∀ k : Nat, k ≤ k * n :=
  fun k => Nat.le_mul_of_pos_right k h
structure Data (n : Nat) where
  value : Nat
  fits : value ≤ n
theorem from_data (n : Nat) (d : Data n) : d.value ≤ n := d.fits
end E
""",
    "F": """
import Setup
namespace F
theorem cheat : B.Rem := sorry
end F
""".replace("import Setup", "import B"),
}
HEADLINES = {
    "A": ["A.main"],
    "B": ["B.main_of"],
    "C": ["C.rem", "C.main"],
    "D": ["D.main"],
    "E": ["E.bound_of", "E.from_data"],
}


@pytest.fixture(scope="module")
def compiled(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("lean")
    for name, text in FILES.items():
        (root / f"{name}.lean").write_text(text.lstrip(), encoding="utf-8")
        res = subprocess.run(
            [LEAN, "-R", str(root), "-o", str(root / f"{name}.olean"), str(root / f"{name}.lean")],
            cwd=root, env={"LEAN_PATH": str(root), "PATH": "/usr/bin:/bin", "HOME": str(Path.home())},
            capture_output=True, text=True, check=False,
        )
        assert res.returncode == 0, res.stdout + res.stderr
    return root


def _sources(ids="ABCDE"):
    return [ClaimSource(i, i, HEADLINES.get(i, [])) for i in ids]


@pytest.fixture(scope="module")
def data(compiled):
    return read_lean(_sources(), lean=LEAN, lean_path=[compiled], settings=["Good"])


@pytest.fixture(scope="module")
def graph(data):
    return build_graph(_sources(), data, declared={"B": [], "C": ["B"], "D": ["A"]})


def _links(graph, kind):
    return {(x["source"], x["target"]) for x in graph["links"] if x["kind"] == kind}


def _hyp(graph, claim, name):
    return next(h for h in graph["hypotheses"] if h["claim"] == claim and h["name"] == name)


def test_uses_finds_imported_and_copied_proofs(graph):
    uses = {(x["source"], x["target"]): x for x in graph["links"] if x["kind"] == "uses"}
    assert set(uses) == {("C", "B"), ("B", "A"), ("C", "A")}
    assert uses["C", "B"]["copied"] is False
    assert uses["B", "A"]["copied"] is True
    assert "A.main" in uses["B", "A"]["decls"]


def test_declared_links_are_compared_with_what_lean_shows(graph):
    assert graph["undeclared_uses"] == [("B", "A"), ("C", "A")]
    assert graph["unconfirmed_declared"] == [("D", "A")]


def test_setting_hypotheses_are_not_assumptions_and_the_rest_are(graph):
    assert _hyp(graph, "B", "h")["class"] == "setting"
    assert _hyp(graph, "B", "R")["class"] == "assumption"
    assert _hyp(graph, "B", "_small")["class"] == "assumption"  # nobody has classified it as a case


def test_a_hypothesis_becomes_a_case_only_when_classified(data):
    graph = build_graph(_sources(), data, cases={"B.main_of": ["_small"]})
    assert _hyp(graph, "B", "_small")["class"] == "case"


def test_an_assumption_is_discharged_only_by_a_theorem_lean_accepts(graph):
    rem = _hyp(graph, "B", "R")
    assert rem["state"] == "discharged"
    assert rem["by"][0]["theorem"] == "C.rem"
    assert "C" not in graph["conditional"] or all(h["name"] == "s" for h in graph["conditional"]["C"])


def test_a_partial_discharge_reports_what_is_still_missing(graph):
    bound = _hyp(graph, "D", "bound")
    assert bound["state"] == "partial"
    assert bound["by"][0]["theorem"] == "E.bound_of"
    assert "Big" in bound["by"][0]["remaining"][0]
    assert "D" in graph["conditional"]


def test_a_sorry_proof_discharges_nothing(compiled):
    ids = "BF"
    data = read_lean(_sources(ids), lean=LEAN, lean_path=[compiled], settings=["Good"])
    assert _hyp(build_graph(_sources(ids), data), "B", "R")["state"] == "open"


def test_facts_bundled_in_data_count_as_hypotheses(graph):
    assert _hyp(graph, "E", "d")["class"] == "assumption"
    assert _hyp(graph, "E", "d")["bundled"] is True


def test_conditional_theorems_missing_from_the_headlines_are_listed(graph):
    # B.step is only a step towards B.unlisted_of, so listing it would be noise.
    assert graph["unlisted_conditional"] == {"B": ["B.unlisted_of"]}


def test_simple_side_conditions_are_told_apart_from_unproved_statements(graph):
    assert _hyp(graph, "B", "_small")["simple"] is True
    assert _hyp(graph, "B", "R")["simple"] is False
    assert _hyp(graph, "D", "bound")["simple"] is False


def test_a_missing_headline_is_an_error_not_a_clean_result(compiled):
    with pytest.raises(ValueError, match="B.nope"):
        read_lean([ClaimSource("B", "B", ["B.nope"])], lean=LEAN, lean_path=[compiled])


def test_report_names_the_open_items(graph):
    text = render_report(graph)
    assert "B" in text and "C.rem" in text and "Big" in text
