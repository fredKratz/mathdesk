# Typed claim graph and one learning loop

Status: superseded by `2026-12-24-ontology-design.md`. The claim graph was built. The harness learning loop was dropped for shared lessons.

## Summary

MathDesk should record what each proof depends on and what it still assumes, reading as much of that as possible from Lean. It should then use that graph to decide which past failures and lessons an agent sees.

Two changes, linked:

1. **Claim graph.** Replace the single `depends_on` link with five typed links.
2. **Learning loop.** Replace the two overlapping harness systems with one store of lessons, each tied to the graph.

The graph comes first, because the learning loop needs it to tell which failures are related. We trial it on a copy of the Metric-TSP desk and stop if it shows us nothing new.

## Why

**The current graph hides open assumptions.** Two examples from Metric-TSP:

- L22's title says it makes L16's 3/2 bound unconditional. Its proof covers vertex sets of size up to 4. For 6 or more it assumes `TJoinLarge` or `CutPackingDual`. The axiom report can't show this, because a theorem's hypotheses are not axioms.
- L23 is titled "Support n+6 complete", but its main theorem assumes `Rem5` and `Rem6`. L26 and L27 prove them later. The desk records only that L26 and L27 depend on L23.

**Declared links are incomplete.** L23 contains copied proofs from L3 and L7, and `depends_on` lists neither.

**Lessons don't build up.** Every failure on the Metric-TSP desk has a different free-text tag. Promotion to `best_skill.md` needs the same tag on two claims, so it has never happened there.

**The evals don't test lessons.** A learned eval checks that a file exists. A distilled one checks that a tag appears in a file.

**Harness² is unused.** Neither live desk has a recorded edit, yet `bootstrap` sends its files alongside the other skill files, with no rule for conflicts.

## Goals

- Show which results are still conditional, and on what.
- Show which cases are settled and which are open.
- Show which claims need another look when a lemma changes.
- Give an agent the few past failures that matter for its task.
- Keep one store of lessons, and be honest about which were tested.

Not goals: RDF, a general mathematics ontology, predicted links, or changes to Gate 1 or Gate 2 verdicts. The graph never makes a claim pass.

## Part 1: the claim graph

### Links

| Link | Meaning | Source |
|---|---|---|
| `uses` | The proof relies on another claim's theorem | Read from Lean |
| `assumes` | The theorem has an unproved hypothesis | Read from Lean, classified by a person or agent |
| `covers` | The cases the theorem settles | Declared, confirmed in review |
| `refutes` | A counterexample to a claim or method | Declared, confirmed in review |
| `motivated_by` | Scouting or a borrowed method, with no logical weight | Declared |

Each link stores its source, the declaration that supports it and that declaration's hash. If the hash changes, the link is marked out of date.

### Reading `uses`

After a claim passes Gate 1, a script lists every declaration its main theorems rely on and matches them to other claims. Copied proofs live under a new namespace, so they are matched by statement and proof content with the namespace removed. These links are marked `copied`, because a fix to the original does not reach the copy.

### Reading `assumes`

The script lists every hypothesis of a main theorem that is a proposition. Each one is then classified:

- **Setting:** part of the problem, such as `IsMetric c` or `Feasible x`. Each project lists these once.
- **Case:** limits the scope, such as `supp x ≤ n + 6`. This becomes a `covers` link.
- **Assumption:** something still to be proved, such as `Rem6`.

**Anything unclassified counts as an assumption.** The author classifies, and the Gate 2 reviewer confirms.

An assumption is discharged only when Lean accepts another claim's theorem as a proof of it. For example, `L27.rem6` discharges `Rem6`. A person can't mark one discharged by hand.

A claim with an open assumption is shown as **conditional** beside its status, whatever its title says. The status itself does not change.

### Reading `covers`

Each project defines a few case dimensions. For Metric-TSP these might be the number of vertices, support size minus number of vertices, and structure (such as triangle points). A claim states a range in one or more dimensions. The desk lists the gaps and doesn't try to prove that the ranges are exhaustive.

### Example

```mermaid
flowchart LR
    L23["L23<br/>support up to n+6"] -->|assumes| R5["Rem5"]
    L23 -->|assumes| R6["Rem6"]
    L26["L26"] -->|discharges| R5
    L27["L27"] -->|discharges| R6
    L23 -->|"uses (copied)"| L7["L7"]
    L16["L16<br/>3/2 bound"] -->|assumes| TJ["T-join bound"]
    L22["L22"] -->|"covers sets up to 4"| TJ
```

L23's assumptions are both discharged. L16's is only partly covered, so it stays conditional.

## Part 2: one learning loop

### What changes

| Today | After |
|---|---|
| Failure tags in free text | Failure linked to a claim, a method and a case |
| `skills/*.md`, domain playbooks, `best_skill.md` and Harness² files | One `lessons` table |
| Harness²'s eight components | Kept as the kinds of lesson, and as generated files |
| Agent reports its own probe result | Lesson says how it was tested, with evidence |
| Two sets of instructions in `bootstrap` | One short set, chosen using the graph |

### Failures

`mathdesk fail` gains a method and a case. Methods come from a short project list that agents can add to, such as "normal-cone triangulation" or "patching". The free-text tag stays as a note.

Two failures are related if they share a method, or if their claims are linked by `uses` or `assumes`.

### Lessons

A lesson is one instruction with a component, a scope (task, project or global), the failures it came from and a state:

- **Tested:** it has a check that fails on the original mistake and passes with the fix. This suits mechanical lessons, such as "the gate must reject `sorry`".
- **Advice:** it is useful guidance with no such check. Most proof-strategy lessons will be this.
- **Retired:** no longer shown, but kept on record.

Advice is never presented as tested. The desk records when it was shown and whether a related failure happened again. With so few failures this is a hint, not a measurement, so it only prompts a review.

A replay is optional for important advice: rerun a past task from the same starting commit, with and without the lesson. It costs agent and Lean time, so a person approves each one.

### Rules

- A narrower scope wins over a wider one, except for guardrails. A guardrail can be tightened at a narrower scope, never loosened.
- A person approves guardrail changes and promotion to global.
- Checks run before a lesson is saved. A failed check means nothing is written.
- Lessons can't change the gates, CI or sign-off rules.

### What an agent receives

`bootstrap` returns one package, in this order, up to a size limit (I suggest 6,000 characters):

1. Guardrails, always in full
2. The claim's open assumptions and remaining cases
3. Failures on this claim
4. Failures on linked claims or with the same method
5. Lessons for the task, then the project, then global

Anything left out is listed by ID so the agent can look it up.

## Approaches considered

| Approach | Trade-off |
|---|---|
| Keep both harness systems and add a rule for conflicts | Least work, but keeps duplicate stores and checks that test nothing |
| **One loop on a small typed graph (chosen)** | Needs a migration and a Lean script, but fixes the cause |
| Full RDF ontology, as in `DESIGN.md` §10 | More expressive, but heavy for about 40 claims and easy to let go stale |

The RDF idea stays possible later as an export.

## Steps

Each step is a separate PR, and each can be the last.

1. **Graph trial.** Build the Lean script and run it on a scratch copy of the Metric-TSP desk. Read only.
2. **Graph on the desk.** Add typed links, the conditional label and out-of-date marking. `depends_on` stays as it is, and existing entries are imported as unclassified.
3. **Related failures.** Add method and case to failures, and use the graph in `bootstrap`.
4. **One lesson store.** Import existing skills and playbooks as advice. The old tables and files stay readable but are no longer written.

**The trial passes if** it finds the L22, L23 and copied-proof examples above without being told, and finds at least one more gap or hidden assumption that we agree matters. Otherwise we stop after step 1.

## Risks

- **Matching copied proofs may miss edited copies.** Missed matches are shown as "no known source", not ignored.
- **Reading dependencies loads Mathlib.** Run it with the gate's existing compile where possible, not as an extra one.
- **Classifying hypotheses adds work.** If a typical claim needs more than a few, the project's setting list is wrong.

## Left to the builder

Table layouts, command names, how the dashboard draws the links, and the exact matching method for copied proofs.

## Decisions for you

1. Should a conditional claim be **labelled only** (my suggestion), or also **blocked from human sign-off** until its assumptions are discharged?
2. Is one new finding a high enough bar for the trial?
