# Ontology: local and global

Status: approved from a mock, 2026-12-24. Builds on `2026-12-24-claim-graph-and-learning-loop-design.md`.

## Why

Agents repeat dead ends and rely on results that still assume something. The harness 2.0 editing loop was
meant to help, but neither live desk has recorded a single step in it. This gives agents what is already
known about the problem instead.

## What

**Local**, one per problem: goal, branch (the claim's track), claim. For each claim: what it still assumes,
what closes that, its limits, what it uses, and the dead ends hit there. Assumptions and uses come from
compiled Lean (`mathdesk ontology scan`). Dead ends, status and work in progress come from the desk, live.

**Global**, shared by every problem on this machine: area, lesson, evidence. Evidence is always a recorded
dead end. A lesson reaches other problems only when dead ends from two problems support it **and** a person
approves it. Until then only the problems that supplied evidence see it, marked as not approved. The one
exception: when an agent logs a dead end it gets the names of open lessons, so a second problem can add evidence.

**For agents**: `bootstrap` returns the slice for the claim, `broadcast_intent` returns dead ends like the announced
plan and who is working nearby, `register_agent` and `read_council` return the open gaps by name, `ontology_lookup` reads any other part, and
`log_failure` returns the lessons a new dead end might support. Agents propose lessons and add evidence.
They cannot approve.

**Dashboard**: an Ontology tab replaces "Harness² & Evals" and the per-claim harness page. The hub lists the
global lessons in place of the global harness.

## Rules

- A hypothesis is a *gap* only if it speaks about nothing but the project's settings (or nothing at all), so it
  could be proved once and for all. One that mentions the theorem's own inputs is an *input*. Short
  comparisons are *limits*. A person or agent can correct a wrong label, and the correction is recorded.
- A gap counts as closed only if the claim that closes it has passed a gate.
- A claim that was not read, or whose theorems were not found, is shown as unknown, never as free of gaps.
- A reviewer gets no claim slice until the blind reconstruction is in. Lessons are not sealed.
- The ontology is advice. It changes no status and no gate.

## Scanning only what changed

The raw result of the last read is kept with a hash of each compiled file. A scan rereads the changed files and the
claims that import them, then compares changed theorems with the gaps of unchanged claims, and changed gaps with all
theorems. The tests check that the result equals a full scan. A change to the settings, the Lean version, the reader or
an outside dependency, or a claim removed, means a full scan.

## Measure

For each approved lesson: how many agents were shown it, and how many dead ends were linked to it afterwards.

## Approaches considered

1. Local first, then global. Faster to test. Not chosen.
2. Both levels with the tab. Chosen by the user.
3. Keep tuning harness 2.0. Rejected: it has had no use.

## Not in scope

Gates, reviews, sign-off, and the harness rule files, which `bootstrap` still sends. The old CLI commands
for evals and harness 2.0 stay.
