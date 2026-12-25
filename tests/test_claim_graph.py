"""Claim graph: links read from compiled Lean files. Fixtures use core Lean only, no Mathlib."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from mathdesk.graph import ClaimSource, build_graph, read_changes, read_lean, render_report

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


def test_a_missing_headline_is_named_in_the_report(compiled):
    src = [ClaimSource("A", "A", ["A.nope"])]
    graph = build_graph(src, read_lean(src, lean=LEAN, lean_path=[compiled], settings=["Good"]))
    assert graph["missing"] == [{"claim": "A", "theorem": "A.nope"}]
    assert "A.nope" in render_report(graph)


def test_report_names_the_open_items(graph):
    text = render_report(graph)
    assert "B" in text and "C.rem" in text and "Big" in text


SHARED = """
def Good (n : Nat) : Prop := 0 < n
namespace One
def Big : Prop := ∀ n : Nat, n ≤ n * n
theorem main (B : Big) (n k : Nat) (h : Good n) (own : ∀ i, i < k → i ≤ n) (all : ∀ i, i ≤ n → 0 < n + 1) :
    n ≤ n * n := B n
end One
namespace Two
theorem big : One.Big := fun n => by
  cases n with
  | zero => exact Nat.le_refl 0
  | succ k => exact Nat.le_mul_of_pos_left (k+1) (Nat.succ_pos k)
theorem again (n : Nat) (h : Good n) : n ≤ n * n := One.main big n 0 h (fun _ h => absurd h (Nat.not_lt_zero _)) (fun _ _ => Nat.succ_pos n)
end Two
"""


@pytest.fixture(scope="module")
def shared(tmp_path_factory):
    d = tmp_path_factory.mktemp("shared")
    (d / "All.lean").write_text(SHARED)
    subprocess.run([LEAN, "-o", "All.olean", "All.lean"], cwd=d, check=True, capture_output=True)
    # `main` is a short name, and `gone` is not in the file.
    src = [ClaimSource("C1", "All", ["main", "gone"]), ClaimSource("C2", "All", ["Two.big", "Two.again"])]
    data = read_lean(src, lean=LEAN, lean_path=[d], settings=["Good"])
    return build_graph(src, data)


def test_claims_sharing_one_file_are_told_apart_by_namespace(shared):
    assert ("C2", "C1") in _links(shared, "uses")
    assert ("C2", "C1") in _links(shared, "discharges")
    assert shared["missing"] == [{"claim": "C1", "theorem": "gone"}]


def test_a_statement_about_the_theorems_own_inputs_is_not_a_gap(shared):
    kinds = {h["name"]: h["gap"] for h in shared["hypotheses"] if h["claim"] == "C1"}
    # `own` mentions k, which no setting mentions. `all` only mentions n, so it could be proved once and for all.
    assert kinds == {"B": True, "h": False, "own": False, "all": True}


def test_a_plain_condition_is_a_limit_not_a_gap(graph):
    small = _hyp(graph, "B", "_small")
    assert small["gap"] is False and small["simple"] is True


# --- reading only what changed ---

CLAIMS = [ClaimSource(m, m, [f"{m}.{t}"]) for m, t in (("A", "main"), ("B", "main_of"), ("C", "main"), ("D", "main"), ("E", "bound_of"))]


@pytest.fixture
def project(tmp_path):
    """Its own copy of the compiled files, and a way to change one."""

    def write(name: str, text: str):
        (tmp_path / f"{name}.lean").write_text(text)
        env = {**os.environ, "LEAN_PATH": str(tmp_path)}
        subprocess.run([LEAN, "-o", f"{name}.olean", f"{name}.lean"], cwd=tmp_path, env=env, check=True, capture_output=True)

    for name in ("Setup", "A", "B", "C", "D", "E"):
        write(name, FILES[name])
    return tmp_path, write


def _scan(tmp_path, before=None, claims=CLAIMS):
    """Read what changed, and check that the result is what reading everything gives."""
    how = {"lean": LEAN, "lean_path": [tmp_path], "settings": ["Good"]}
    record, read = read_changes(claims, before, **how)
    assert build_graph(claims, record["data"], declared={}) == build_graph(claims, read_lean(claims, **how), declared={})
    return record, read


def test_an_unchanged_project_is_not_read_again(project):
    tmp_path, write = project
    first, read = _scan(tmp_path)
    assert read == ["A", "B", "C", "D", "E"]
    write("A", FILES["A"])  # compiled again, with the same content
    assert _scan(tmp_path, first)[1] == []


def test_a_change_is_read_along_with_the_claims_that_import_it(project):
    tmp_path, write = project
    first, _ = _scan(tmp_path)
    write("B", FILES["B"].replace("theorem step", "theorem extra : 1 = 1 := rfl\ntheorem step"))
    write("C", FILES["C"])
    assert _scan(tmp_path, first)[1] == ["B", "C"]


def test_a_changed_claim_can_open_and_close_gaps_in_claims_that_did_not_change(project):
    tmp_path, write = project
    first, _ = _scan(tmp_path)
    gap = lambda r: next(h for h in build_graph(CLAIMS, r["data"])["hypotheses"] if h["name"] == "bound")  # noqa: E731
    assert gap(first)["state"] == "partial"
    write("E", "import Setup\nnamespace E\ntheorem bound_of : 1 = 1 := rfl\nend E\n")
    second, read = _scan(tmp_path, first)
    assert (read, gap(second)["state"]) == (["E"], "open")
    write("E", FILES["E"])
    assert gap(_scan(tmp_path, second)[0])["state"] == "partial"


def test_claims_can_be_added_removed_and_given_other_theorems(project):
    tmp_path, _ = project
    first, _ = _scan(tmp_path, claims=CLAIMS[:4])
    second, read = _scan(tmp_path, first)
    assert read == ["E"]
    other = [CLAIMS[0], ClaimSource("B", "B", ["B.step"]), *CLAIMS[2:]]
    third, read = _scan(tmp_path, second, other)
    assert read == ["B", "C"]
    assert _scan(tmp_path, third, CLAIMS[:4])[1] == ["A", "B", "C", "D"]  # fewer claims: read them all


def test_a_changed_dependency_outside_the_claims_means_reading_everything(project):
    tmp_path, write = project
    first, _ = _scan(tmp_path)
    write("Setup", FILES["Setup"].replace("0 < n", "1 ≤ n"))
    for name in ("A", "B", "C", "D", "E"):
        write(name, FILES[name])
    assert len(_scan(tmp_path, first)[1]) == 5


def test_an_assumption_proved_in_the_same_file_is_closed(project):
    tmp_path, write = project
    write("F", """
namespace F
def Rem : Prop := ∀ n : Nat, n ≤ n + 1
def Hard : Prop := ∀ n : Nat, n ≤ n * n
theorem main_of (R : Rem) (H : Hard) : 3 ≤ 3 + 1 ∧ 3 ≤ 3 * 3 := ⟨R 3, H 3⟩
theorem rem : Rem := fun n => Nat.le_succ n
theorem hard_of (h : ∀ n : Nat, 0 < n → n ≤ n * n) (z : 0 ≤ 0 * 0) : Hard := fun n => by
  cases n with
  | zero => exact z
  | succ k => exact h (k + 1) (Nat.succ_pos k)
end F
""")
    record, _ = _scan(tmp_path, claims=[ClaimSource("F", "F", ["F.main_of"])])
    graph = build_graph([ClaimSource("F", "F", ["F.main_of"])], record["data"])
    # Only a complete proof counts: `hard_of` still needs something, so it shows nothing new.
    assert {h["name"]: (h["state"], [b["theorem"] for b in h["by"]]) for h in graph["hypotheses"]} == {
        "R": ("discharged", ["F.rem"]), "H": ("open", []),
    }  # fmt: skip
    assert graph["links"] == []
