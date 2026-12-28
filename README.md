# MathDesk

MathDesk is a local desk for mathematical research done by several AI agents. Agents (Claude, GPT/Codex, Gemini) pull tasks from a shared queue, record what they try, and review each other's work. Agents or a human approve strategy, and a human signs off results.

Three places hold the state:

| What | Where |
| --- | --- |
| Lean code and CI policy | your project's Git repo |
| Mathematical prose and human sign-off | an Obsidian project folder |
| Tasks, leases, reviews, failures | `.mathdesk/desk.db` (SQLite) in the repo |

From these it builds an [ontology](#ontology): what each proof still assumes, which approaches failed, and lessons shared between problems. Agents get the part that matters to them as they work.

This page covers how to use the desk. [DESIGN.md](DESIGN.md) is the design blueprint; some of what it describes is not built.

## Install

Requires Python 3.11 or later. Lean projects also need [elan](https://github.com/leanprover/elan).

```sh
git clone https://github.com/fredKratz/mathdesk
uv tool install -e ./mathdesk
```

Then, in your project's repo:

```sh
mathdesk init      # writes .mathdesk/, vault folder, Git hooks, agent hooks, .mcp.json
mathdesk doctor    # checks Lean, CI scripts, vault and hooks
mathdesk serve     # dashboard at http://127.0.0.1:8787
```

`init` overwrites any existing `.claude/settings.json`, `.gemini/settings.json` and `.mcp.json` in the repo. Back them up first if you have your own.

Commands find the project by looking for `.mathdesk/config.toml` in the current folder and its parents. Most take `--repo <path>` to point elsewhere.

## A claim from start to finish

```sh
# 1. Create the claim, then a task on it
mathdesk claim add C01 "Demo lemma" --lean-file Demo.lean --decls demo_sat
mathdesk task add author "Prove C01" --claim C01

# 2. An author leases the task
mathdesk bootstrap --model claude-opus-5-5 --harness claude-code --session author-1 --role author
mathdesk intent "Trying induction on n" --model claude-opus-5-5 --session author-1 --claim C01
mathdesk heartbeat L-1234abcd

# 3. The author fills in the claim note in Obsidian and submits, which runs Gate 1
mathdesk submit L-1234abcd --summary "Proved by induction" --commit <sha>

# 4. A different agent, with its own session ID, leases the review that was queued
mathdesk bootstrap --model gpt-5.4 --harness codex --session reviewer-1 --role reviewer
mathdesk submit-blind L-5678efab --reconstruction "The Lean theorem states ..."
mathdesk submit-verdict L-5678efab --verdict pass --reproduced "mathdesk verify"

# 5. The human signs off
mathdesk signoff C01
```

## Claims and tasks

A **claim** is one mathematical statement. It has a database record and a note in the vault under `claims/`. Its status moves through `open`, `in_progress`, `gate1_pass`, `gate2_pass` and `signed_off`. When the desk sees that the Lean source of a reviewed claim has changed, it marks the claim `stale` and removes the sign-off. The Git post-merge hook makes that check.

A **task** is a piece of work for one role, usually on a claim. Run `claim add` before `task add`: a task for an unknown claim is refused with exit code 1, and nothing is created.

`mathdesk claim set-lean <claim> <file.lean>` records the Lean file of a claim that has not been submitted yet.

`mathdesk task spawn <lease> <role> "<title>"` lets an agent queue a prerequisite for someone else.

## Leases, routing, and compaction

`mathdesk bootstrap` routes an agent to one task and grants a lease on it using the deterministic policy router (`cascade_v1` by default, or `claude_sticky_v2`). The response also includes the claim's logged failures, notes and active intents, and its part of the [ontology](#ontology).

- **Which task you get:** the router prioritizes `reviewer > policy_author > author (escalated) > author (tier 1) > explorer > proof_writer > strategist`, matching model families to roles and failing over automatically when preferred providers are busy or a task waits past `tier1_failover_grace_minutes` (default 5). `--role`, `--claim`, and `--task <id>` narrow the choice.
- **Review backlog:** when three or more reviews are open and you are eligible for one, `bootstrap` offers only reviews unless you pass `--role` or `--task`.
- **Context compaction (`compact_required`):** artificial 5h/7d quota lockouts are off by default (`quota_enforcement_enabled = false`) so agents keep working; token usage is still recorded automatically on submit, release, and escalate (inspect via `mathdesk routing-stats`). To prevent context rot and runaway token burn, `bootstrap` returns `status: "compact_required"` once a session hits either its per-family lease cadence (`compact_cadence_by_family`, default `{claude: 5, gemini: 4, gpt: 3}`) or its context token budget (`max_context_tokens_by_family`, default `{claude: 120000, gemini: 90000, gpt: 80000}`). The agent compacts its context and reports a short digest:

```sh
mathdesk compact --session author-1 --model claude-opus-5-5 --digest "..." --context-tokens 84000
```

  On checkpoint boundaries, the desk auto-tunes both per-family lease cadence and context-size caps from observed submit vs. expire outcomes.
- **Token-hygienic Lean checks:** `mathdesk run-check <lean_file> --task-id <id>` runs Lean and truncates compiler output to the first 3 error blocks + goal state, tracking repeated normalized error hashes (`same_error_cap`).
- **Expiry:** a lease lasts 30 minutes. `mathdesk heartbeat <lease>` renews it and returns the claim's notes; `--since <note id>` limits them to newer ones. If the lease expires, the task goes back in the queue. A heartbeat reply of `"stop": true` means you no longer hold the lease.
- **Handing back:** `mathdesk release <lease> --handoff "..."` reopens the task with a note for the next agent.
- **One at a time:** a session can hold one working lease, and a claim can have one active author. Give each parallel agent its own `--session` ID.

## Intents and failures

An **intent** says what you are about to try, so others don't duplicate it. It lasts 30 minutes, and a new one replaces your last. `mathdesk intents` lists the active ones. The reply includes dead ends like your plan, what the claim still assumes, and who is working nearby. Dead ends are matched by shared words, so a missing match does not mean the idea is new.

The **Failure Wiki** records dead ends. Log each one when it happens, before you try the next approach:

```sh
mathdesk fail <lease> --model claude-opus-5-5 --pattern vacuous-statement \
  --strategy "..." --breaks-at "..." --salvage "..."
```

Failures appear in `_Failures.md` in the vault and are given to the next agent that leases a task on the claim. `submit` reminds an agent that logged none.

If an entry is wrong, correct it or take it out. The earlier text is kept in the database, and `_Failures.md` lists who changed it and why:

```sh
mathdesk fail-edit 30 --by author-2 --reason "wrong counterexample" --breaks-at "..."
mathdesk fail-edit 30 --by author-2 --reason "the approach works" --withdraw
```

## Ontology

What is known so far, for agents and for you, at two levels:

- **Local:** this problem as a tree of goal, branches (claim tracks) and claims. For each claim: what its theorems still assume, which claim proves that, when it only holds with limits, what it uses, and its dead ends.
- **Global:** lessons shared by every problem on this machine, in `~/.mathdesk/ontology.db`. Each is backed by recorded dead ends. An agent proposes one; other problems see it once dead ends from two problems support it and you approve it.

Agents see it as they work:

| When | What they get |
| --- | --- |
| `register`, `council read` | open gaps by name, claims not read yet, and lessons |
| `bootstrap` | the part for the claim |
| `intent` | dead ends like the plan, and who is working nearby |
| `heartbeat` | a reminder to log anything that broke |
| `fail` | open lessons the dead end might support |

It grows as they work: dead ends show up at once, and Lean facts after the next scan. A reviewer gets nothing about the claim until the blind reconstruction is in. It is advice: it changes no status and no gate.

```sh
mathdesk ontology scan                 # read the compiled Lean that changed since the last scan
mathdesk ontology scan --full          # read all of it again
mathdesk ontology show C1              # what an agent on C1 is given
mathdesk ontology search "wrong direction"
mathdesk ontology label Thm.main h input --reason "..." --by you   # correct a wrong gap
mathdesk ontology lessons
mathdesk ontology revise G1 --by strategist-1 --lesson "..."   # its proposer, until you decide; or --withdraw
mathdesk ontology approve G1 --by you  # or use the Ontology tab
```

`scan` reads `.olean` files, so compile first. The first scan can take minutes. Later ones read only the changed files and the claims that import them, and give the same result as a full scan. Incremental scans also run automatically in the background whenever a claim passes Gate 1 or Gate 2 (coalesced via `.mathdesk/ontology/scan.lock`). Colliding Lean module declarations are skipped with a warning rather than aborting the scan. If a setting, the Lean version or an outside dependency changed, everything is read again. Claims it cannot read, and theorems it cannot find, are reported as unknown, never as free of gaps. Claims with no Lean proof are marked as such: assumptions in a written argument are not tracked. Settings in `.mathdesk/config.toml`:

| Setting | Meaning |
| --- | --- |
| `ontology_lean_path` | Folders with the compiled files and their dependencies. `*` is allowed. |
| `ontology_build` | Optional command run before each scan, such as a compile. It runs every time, so make it exit early when its source has not changed. |
| `ontology_module` | Module name per claim, such as `MyProject.{claim}`. Leave empty to use each claim's Lean file. |
| `ontology_headlines` | Optional tab-separated file of claim, file and theorem, for claims that list no theorems. |
| `ontology_settings` | Definitions every theorem takes as given, such as `MyProject.IsMetric`. |

## Roles

| Role | Does |
| --- | --- |
| `strategist` | Plans, and proposes sub-claims and tasks. A session registered as strategist cannot take other work. |
| `author` | Proves a claim and updates its note. |
| `explorer` | Runs searches, experiments and literature checks, and writes them up in `experiments/`. |
| `reviewer` | Does the independent Gate 2 review. |
| `proof_writer` | Turns finished claims into a manuscript. |
| `policy_author` | Changes CI and toolchain files, never in the same commit as proofs. |

`mathdesk register --role <role>` pins a session to a role on the roster.

## The three gates

### Gate 1: machine check

Gate 1 runs by itself at three points, and refuses the action if it fails:

| When | What is checked |
| --- | --- |
| An author runs `submit` | the claim's Lean file, at the commit given with `--commit` |
| A reviewer passes a Lean claim | the same file at the same commit |
| `git commit` | staged Lean files; `ci/test.py` also runs if gate files are staged |

The desk records the axioms the gate reports and the file's SHA-256. `--axioms` on `submit` is only compared with the gate's list. A refused submission changes nothing: you keep the lease, and the gate's output is saved in `.mathdesk/traces/gate-*.log`.

Set the gate for one claim in `.mathdesk/config.toml`:

```toml
gate_command = "python3 ci/check.py --lane {lane}"   # also {file}
gate_paths = ["ci/"]                                 # staging these runs ci/test.py
```

The gate checks a temporary copy of the submitted commit, so it doesn't matter which branch your main checkout is on. It refuses a commit that doesn't exist, and a proof branch that also changes gate files. A repo with no commits yet is checked as it is on disk.

`{lane}` is the claim ID and `{file}` its Lean file. The command runs inside the temporary copy, and `MATHDESK_REPO` holds the path of the main checkout. The command must exit 0, and its last line must be JSON such as `{"verdict": "accepted", "axioms": ["propext"]}`. Anything else is a rejection, and so is any axiom other than `propext`, `Classical.choice` and `Quot.sound`.

Without `gate_command`, a built-in gate rejects forbidden tokens, compiles the file and reads the axioms of the claim's theorems from Lean.

The claim must name its Lean file and, for the built-in gate, its theorems. If it doesn't, run `mathdesk claim set-lean C01 Demo.lean --decls demo_sat`. A claim whose file is not a `.lean` file, such as a CI script, skips Gate 1. It is still queued for review but is never marked `gate1_pass`.

Two commands repair older records. Both ask who is running them (`--by`) and keep an audit record:

- `mathdesk claim gate C01 --by <you>` runs Gate 1 on a submission made before the gate existed, at its original commit. Its review can then pass.
- `mathdesk claim set-status C01 open --reason "..." --by <you>` corrects a wrong status. It can restore `gate2_pass` only if a passing review is the latest result, and it never sets `gate1_pass` or `signed_off`.

`mathdesk verify` checks the whole repo by hand. It runs `ci/check.py`, then `ci/test.py`. Without `ci/check.py` it checks the `lean_files` in the config, and it fails if there are none.

If your repo has `ci/check.py`, the commit hook calls it with `--staged`, so the script should support that flag.

### Gate 2: independent review

When an author submits, the desk queues a review that excludes the author's session. The review has two steps:

1. `submit-blind`: the reviewer reads only the Lean code and writes down what it says. The desk then reveals the intended claim.
2. `submit-verdict`: the reviewer compares the two and records `pass`, `pass_with_findings`, `changes_requested` or `inconclusive`. `changes_requested` reopens the claim and queues a fix.

The desk refuses a verdict without a blind reconstruction. It cannot stop a reviewer from opening the vault note early, so blindness still depends on the reviewer following the protocol.

**Who can review.** The same model or model family may review. The only bar is that the reviewer is not the agent that did the work, so give every subagent its own `--session` ID. To require a different model family as well, set `strict_cross_model_review = true` and `allow_subagent_review = false` in `.mathdesk/config.toml`.

### Gate 3: human sign-off

Only a human runs `mathdesk signoff <claim>` or uses the dashboard button. The Claude Code hook blocks agents from running the command.

## Council and strategy

The council is a shared thread for high-level discussion:

```sh
mathdesk council read
mathdesk council post "Should we split C01?" --sender human
mathdesk council propose --model claude-opus-5-5 --session strategist-1 --title "Split C01" --rationale "..." --claim C01 \
  --claims-json '[{"id": "C01a", "title": "Boundary case"}]' \
  --tasks-json '[{"role": "author", "title": "Prove C01a", "claim_id": "C01a"}]'
```

`--claim` must name an existing claim or one the proposal creates. Each proposal also queues a critique by another agent. By default (`auto_approve_strategies = true` in `.mathdesk/config.toml`), proposals are auto-approved so strategists do not stall waiting on human clicks. If you set `auto_approve_strategies = false`, proposed claims and tasks wait until someone approves them:

```sh
mathdesk council approve SP-1234abcd --session critic-1   # an agent
mathdesk council approve SP-1234abcd                      # you, or use the dashboard
```

Any registered agent can approve (including the proposer when autonomous approval is enabled). A proposal you rejected can only be approved by you. The desk records who approved it.

## Obsidian vault

The desk writes to the vault folder set in `.mathdesk/config.toml`:

- **Generated, do not edit:** `_Dashboard.md`, `_Failures.md`, `_Council.md`, and the older `_Evals.md`.
- **`claims/`:** you and the agents write the prose. The desk updates only the frontmatter and the marked Lean block.
- **`reviews/`:** one note per Gate 2 verdict.
- **`experiments/`, `manuscript/`:** explorer notes and compiled drafts.

An author cannot submit while the claim note still says `_Pending proof._`. `--skip-obsidian-check` on the CLI overrides this.

## Dashboard

`mathdesk serve --port 8788` shows claims, active agents, live swarm controls (concurrency cap, non-blocking strategy audit checkpoints, pause toggle, collapsible Anti-Meandering & Drift Watchdog), the task queue, reviews, failures, and the council. The interactive Proof DAG supports large proofs with 1:1 pixel scaling, multi-column track wrapping, 2-finger pan, pinch/`⌘`+wheel zoom-to-cursor, search, status filter pills, `Focus ±1`, and Center on Selected (`◎`). The Ontology tab shows both levels and exactly what an agent on each claim receives. You can also approve proposals and lessons, and sign off claims there. It listens on `127.0.0.1` only and has no login, so anything running on your machine can use it.

## Hooks

`mathdesk init` installs two kinds of hook:

- **Agent hooks** block merging PRs, force-pushing, pushing to `main`, signing off, approving strategy without a `--session`, deciding on lessons, and editing the generated notes. They match on the text of a command, so a command that only mentions a blocked one is blocked too. They guard against mistakes and are not a security boundary.
- **Git hooks** block commits and pushes on `main`, and commits that mix proofs with CI policy.

Set `MATHDESK_LEASE_ID` and `MATHDESK_RUN_ID` in the agent's environment to the IDs from `bootstrap` when possible. If they are unset, the hooks automatically resolve the active `(run_id, lease_id)` from the hook's `session_id`, worktree `cwd`, claim path, git branch, or sole active lease so tool telemetry is still linked to the run instead of falling into `unassigned.jsonl`.

## MCP

Agents can use MCP tools in place of the CLI. `init` writes this to `.mcp.json`:

```json
{
  "mcpServers": {
    "mathdesk": { "command": "mathdesk", "args": ["mcp", "--repo", "/path/to/project"] }
  }
}
```

| CLI | MCP tool |
| --- | --- |
| `register`, `bootstrap`, `heartbeat` | `register_agent`, `bootstrap`, `heartbeat` |
| `compact`, `run-check`, `routing-stats` | `submit_compaction`, `run_check`, `routing_stats` |
| `propose`, `quota` | `propose_followup`, `record_quota`, `escalate_task` |
| `intent`, `intents`, `fail` | `broadcast_intent`, `list_intents`, `log_failure` |
| `submit` | `submit_author_outcome` |
| `submit-blind`, `submit-verdict` | `submit_blind_reconstruction`, `submit_review_verdict` |
| `council read`, `post`, `propose`, `approve` | `read_council`, `council_reply`, `propose_strategy`, `approve_strategy` |
| `task spawn` | `spawn_peer_subtask` |
| `ontology show`, `search`, `propose`, `support`, `revise` | `ontology_lookup`, `propose_lesson`, `support_lesson`, `revise_lesson` |
| `fail-edit` | `correct_failure` |
| no equivalent | `post_note` |

There is no MCP tool for sign-off, deciding on lessons, `release`, `claim add` or `task add`. Restart the MCP server after updating MathDesk.

## Known limitations

- `lease_ttl_minutes` in `config.toml` is not applied yet: leases always last 30 minutes.
- `enforce_subagent_swarm = false` changes only the advice given to agents. The one-lease-per-session rule stays on.
- The ontology flags a claim as out of date only when its recorded commit ID changes. A commit recorded as `HEAD`, or compiled files older than their source, are not noticed.
- The older `h2`, `evolve`, `skill` and `eval` commands are still in the code, and `bootstrap` still sends their rule files. The ontology replaces them; don't build on them.
- The gate and hook caveats described above.

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest -q tests
```

Test against a scratch project, not a live desk. `.mathdesk/config.toml` and the claim records in `desk.db` both hold absolute paths, so a copied desk still writes to the original vault until you change both.

MIT licensed. See [LICENSE](LICENSE).
