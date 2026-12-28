# MathDesk — A Local-First Desk for AI-Driven Math Research

> **Status:** Design Blueprint (v0.6 — adds Per-Session Context Compaction & Learned Cadence, Autonomous Strategy Approval, Tier 1 Failover & `routing-stats`, Automatic Hook Context Resolution, Auto-Incremental Ontology Refresh, and Large-Proof DAG Controls; the ontology in §6 replaces the learnable harness). Some of it is not built; the [README](README.md) covers what is.  
> **Stack:** Python (`uv`, `typer`, `mcp` (2.x MCPServer), `fastapi`, `pydantic`, `sqlite3`, `pytest`)  
> **Mode:** Agent-pull (Claude, GPT/Codex, Gemini via MCP + CLI + `join.txt`)  
> **Scope:** Lives inside each research project (Obsidian project folder + linked Git/Lean repo + local live dashboard)

---

## 1. Core Philosophy

MathDesk mechanizes the disciplined research workflow already proven in `Causal Proof` and `~/Vaults/<vault>/Engineering/Projects/Causal Equivalence`, while combining the strongest ideas from:

- **LeftToSolve** — Lease/heartbeat/release desk, structured Failure Wiki, single-file `join.txt` agent protocol.
- **Expositions** — Lean declaration extraction (`declarations.json`), content-addressed node keys (`decl_hash`) for automatic staleness detection, decomposed exposition tasks, agent team notes.
- **Maff** — Obsidian Markdown as mathematical source of truth + database for operational state, claim-centric vault graph, server-computed reviewer independence, tool-first `bootstrap` / `submit_run_outcome` MCP contract.
- **Research on agent failures** —
  - **AgentRx (avoiding the Outcome Fallacy):** Evaluate *process traces* structurally (not just whether Lean compiled) to catch procedural violations, blind-review leaks, or vacuous proofs.
  - **Freehand:** Enforce hard invariants deterministically via **hooks and gates**, and keep prompts minimal.

What agents learn is kept as an **ontology** (§6): what each proof still assumes, read from Lean, and lessons backed by recorded dead ends. Agents get facts about the problem, not instructions that rewrite themselves.

### Non-Negotiable Invariants
1. **Obsidian owns the math & human sign-off.** Git owns Lean code & CI policy. `.mathdesk/desk.db` owns operational state (leases, runs, provenance, traces, failures).
2. **Three separate gates:** Gate 1 (Machine CI + kernel replay + negative controls) → Gate 2 (Independent review, by an agent that did not do the work, with **sealed blind reconstruction**) → Gate 3 (Human sign-off checkbox — agents are mechanically blocked from ticking it).
3. **Never trust self-declared independence.** Independence is computed from append-only provenance `(model_family, harness, session_id, commit_sha)`.
4. **Every failure compounds.** Agents log each dead end when it happens. It feeds the Failure Wiki, reaches agents on related claims, and can become evidence for a lesson other problems see.

---

## 2. System Architecture

```mermaid
flowchart TB
    subgraph Obsidian["Obsidian Project Folder (Math & Human Truth)"]
        P["_Problem.md"]
        D["_Dashboard.md (auto-synced)"]
        F["_Failures.md (auto-synced)"]
        C["claims/*.md (1 note per claim)"]
        E["experiments/*.md"]
        R["reviews/*.md (append-only)"]
    end

    subgraph Repo["Project Git / Lean Repo (.mathdesk/)"]
        DB[("desk.db (SQLite)<br/>tasks, leases, provenance,<br/>failures, reviews")]
        TR["traces/*.jsonl<br/>(AgentRx structured traces)"]
        ON["ontology/<br/>last scan of the compiled Lean"]
        CI["ci/ (Gate 1 verifier)"]
    end

    GL[("~/.mathdesk/ontology.db<br/>lessons shared by all problems")]

    subgraph Hooks["3-Layer Hook System"]
        HH["Agent CLI Hooks<br/>(Claude / Gemini / Codex)"]
        GH["Git Hooks<br/>(pre-commit / pre-push / post-merge)"]
        DH["Desk Lifecycle Hooks<br/>(bootstrap / lease / submit / merge)"]
    end

    subgraph Agents["Agent-Pull Clients"]
        CL["Claude (Claude Code / Antigravity)"]
        GP["GPT / Codex (Codex CLI / ChatGPT MCP)"]
        GM["Gemini (Gemini CLI / Antigravity)"]
    end

    Agents <-->|"MCP or CLI (mathdesk)"| DH
    Agents -.->|"guarded & traced by"| HH
    HH --> TR
    GH --> CI
    DH <--> DB
    DH <--> Obsidian
    DH --> CI
    ON -->|"gaps and links"| DH
    DB -->|"dead ends"| DH
    DH <-->|"lessons and evidence"| GL
```

---

## 3. `mathdesk init` — Interactive Project Bootstrap

Installing the package globally (`uv tool install -e "/path/to/mathdesk"`) exposes the `mathdesk` CLI everywhere. Running `mathdesk init` inside a new or existing math repo walks through an interactive setup:

1. **Project Identity & Paths**
   - Project name & slug (e.g., `Causal Equivalence` / `causal-equivalence`).
   - Obsidian project directory (e.g., `~/Vaults/<vault>/Engineering/Projects/Causal Equivalence`).
   - Proof assistant / verifier mode (`lean4`, `lean4+mathlib`, `python-only`, or `custom`).
   - Target models participating (`claude`, `gpt`, `gemini`) and review policy (default: *any model, but never the session that did the work*).
2. **Repo Scaffolding (`.mathdesk/` + CI)**
   - Creates `.mathdesk/config.toml`, `.mathdesk/desk.db` (SQLite), `.mathdesk/traces/` and `.mathdesk/harness/join.txt` (the instructions every agent reads first).
   - Scaffolds generalized Gate 1 verifier (`ci/check.py`, `ci/test.py`, `ci/Audit.lean`, `ci/statement.txt`, plus optional Lean declaration extractor).
   - Generates `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, and `.mathdesk/harness/join.txt` pointing all models to the exact same `mathdesk` CLI / MCP contract.
3. **Obsidian Scaffolding**
   - Creates `_Problem.md`, `_Dashboard.md`, `_Failures.md`, `claims/`, `experiments/`, `reviews/`.
   - Optional importer (`mathdesk import-legacy`) to migrate an existing project like `Causal Equivalence` cleanly without losing history.
4. **Hook, MCP & Live Dashboard Wiring**
   - Installs Git hooks (`pre-commit`, `pre-push`, `post-merge`) into `.git/hooks/` (non-destructively chaining if hooks exist).
   - Writes Claude Code hooks into `.claude/settings.json` (`PreToolUse`, `PostToolUse`, `Stop`), Gemini CLI hooks into `.gemini/settings.json`, and registers the local `mathdesk mcp` server config.
   - Runs a self-check (`mathdesk doctor`) verifying Lean/elan, git, vault path and hooks.
   - Optionally starts the **local live web dashboard** (`mathdesk serve`, e.g., `http://127.0.0.1:8787`) so you can watch agents, the Obsidian/Lean proof graph and the ontology in real time.

---

## 4. Obsidian Vault Layout & Claim Graph

Living inside `~/Vaults/<vault>/Engineering/Projects/<Project>/`:

```text
<Project>/
  _Problem.md                 # Goal, formal conjectures, paper links, scope
  _Dashboard.md               # Auto-rendered: "Only you tick these", PR stack, open queue, Mermaid DAG
  _Failures.md                # Auto-rendered Failure Wiki grouped by claim & failure pattern
  claims/
    C01-figure32a-support.md  # One note per claim/lemma (prose + Lean refs + status)
    C02-not-interpA.md
  experiments/
    E01-sat-8-event.md        # SAT / Python / numerical evidence notes
  reviews/
    R-PR25-three-node.md      # Append-only Gate 2 review records + blind reconstructions
  manuscript/
    Proof-Draft.md            # Generated by the final Proof Writing stage (plus .tex export)
```

### Claim Frontmatter Contract
```yaml
---
id: C04
type: claim
problem: "[[_Problem]]"
status: gate1_pass          # open | exploratory | in_progress | gate1_pass | gate2_pass | signed_off | stale
depends_on: ["[[C01-figure32a-support]]"]
lean_file: "Figure32a.lean"
lean_decls: ["Figure32a.ThreeNode.three_saturated", "Figure32a.ThreeNode.panelE_functional"]
decl_hash: "a94f2c91..."    # SHA-256 of extracted Lean declaration AST/signatures
commit: "955c9aa"
pr: 25
axioms: [propext, Classical.choice, Quot.sound]
human_signoff: false        # Mechanically protected: hooks reject any agent edit setting this to true
---
```

- **Auto-generated Mermaid DAG:** Combines Lean's extracted `declarations.json` edges with informal `depends_on` edges, color-coded by verification tier (Green = signed off & audited, Amber = merged unaudited, Blue = in flight, Grey = exploratory SAT/Python, Red = open/stale).
- **Cryptographic Staleness:** Whenever `decl_hash` changes for any declaration in `lean_decls`, the Desk automatically flips `status` to `stale`, flags `human_signoff` as needing re-confirmation, and queues a scoped re-review.

---

## 5. The 3-Layer Hook Architecture

Hooks turn soft prompt instructions into **hard deterministic guardrails** and **automatic telemetry**:

### Layer 1: Agent CLI Hooks (`.claude/settings.json`, `.gemini/settings.json`, Codex wrapper)
| Hook Event | Action |
|---|---|
| `PreToolUse` (file edit / write / shell) | **Guardrail & Atomicity:** Block edits outside the active lease's declared claim/file scope; block edits to `ci/statement.txt` or `ci/` on `proof/*` branches; block edits to `*.lean` on `policy/*` branches; block any write that sets `human_signoff: true` or ticks `Only you tick these`; block `gh pr merge` / `git merge main` / force-push; block reviewers from modifying repo files; block nested agent CLI spawning (`claude`/`gemini`/`codex`) in favor of `mathdesk propose`; enforce read/ticket-only isolation on strategist leases. |
| `PostToolUse` (shell / edit / MCP) | **Telemetry (AgentRx & Router):** Automatically resolve `(run_id, lease_id)` via env → hook `session_id` → worktree `cwd` → claim path → git branch → sole active lease (`hooks/tracer.py:resolve_hook_context`), eliminating `unassigned.jsonl` drops; append compact structured events `(ts, run_id, tool, target, exit_code)` and `router_decision` shadow telemetry `(task_id, role, subkind, tier, assigned_model, quota_headroom_pct, stop_reason, cache_sticky)` to `.mathdesk/traces/<run_id>.jsonl`. |
| `Stop` / Session End | **Continuity:** Verify the active lease was either submitted (`submit_outcome`) or explicitly released with a handoff/failure record; warn or block silent abandonment. |

### Layer 2: Git Hooks (`.git/hooks/`)
| Hook | Action |
|---|---|
| `pre-commit` | Enforce branch naming (`proof/*`, `policy/*`), single-claim/task commit atomicity, proof-vs-policy file separation, and fast Lean source-policy token scan. |
| `pre-push` | Block direct pushes to `main` and force-pushes; run Gate 1 (`ci/check.py`) in an isolated scratch copy; on pass, **auto-queue a Gate 2 cross-model review task** for that exact commit SHA with `exclude_models=[author_model]`. |
| `post-merge` | Re-extract `declarations.json`, detect `decl_hash` changes, auto-queue a `policy/audit` task for newly merged theorems, and detect stacked child branches/PRs that need retargeting to `main`. |

### Concurrency & Atomicity Guarantees
- **Single-writer lock:** Only one active `author` lease can target a given Lean file or claim at a time (parallel `explore` runs use isolated worktrees and write only to `experiments/`).
- **Transactional state:** All Desk mutations run inside SQLite `BEGIN IMMEDIATE` transactions, and all Obsidian generated views (`_Dashboard.md`, `_Failures.md`) use atomic `temp → fsync → os.replace` writes so concurrent GPT, Claude, and Gemini sessions never corrupt state.

### Layer 3: Desk Lifecycle Hooks (inside `mathdesk` CLI / MCP)
| Event | Action |
|---|---|
| `on_bootstrap` | Resolve caller's `(model_family, harness, session_id)`, compute eligible tasks via provenance, and return the claim's Failure Wiki entries and its part of the ontology (§6). |
| `on_lease` | Create an isolated `git worktree` + branch; if role is `reviewer`, generate a **sealed blind-review bundle** (pinned Lean source only, stripping vault claims/notes until `blind_reconstruction` is submitted). |
| `on_submit` | Validate structured outcome schema, run AgentRx trace audit on `.mathdesk/traces/<run_id>.jsonl`, update SQLite, and re-render `_Dashboard.md` / `_Failures.md`. |

---

## 6. The Ontology

What is known so far, for agents and for the person running the desk. It replaces the learnable harness and eval loop of earlier versions. Neither live desk had recorded an edit in that loop. The reasoning is in [the ontology spec](docs/superpowers/specs/2026-12-24-ontology-design.md).

```mermaid
flowchart LR
    LEAN["Compiled Lean"] -->|"scan: only what changed"| LOCAL["Local ontology<br/>goal → branch → claim"]
    DEAD["Dead ends agents log"] --> LOCAL
    LOCAL -->|"bootstrap, intent, lookup"| AGENT["Agent"]
    AGENT -->|"logs a dead end"| DEAD
    AGENT -->|"proposes a lesson,<br/>adds evidence"| LESSON["Global lessons<br/>all problems"]
    HUMAN["Person"] -->|"approves"| LESSON
    LESSON --> AGENT
```

### 6.1 Two levels
- **Local, one per problem:** goal, branch (the claim's track), claim. Each claim lists what its theorems still assume, which claim proves that, the limits it holds under, what it uses, and its dead ends.
- **Global, shared by every problem on the machine:** area, lesson, evidence. Evidence is always a recorded dead end.

### 6.2 Where it comes from
- **Lean:** `mathdesk ontology scan` reads compiled files without running their code. It finds each theorem's hypotheses, the theorems elsewhere that would prove them, and proofs used or copied from another claim.
- **The desk:** status, work in progress and dead ends are read live, so they are never out of date.
- **Agents:** they log dead ends, propose lessons and add evidence. They cannot approve a lesson.

A later scan reads only the compiled files that changed and the claims that import them. It then checks both ways whether the change opened or closed a gap in a claim that did not change. The result is the same as reading everything. A changed setting, Lean version or outside dependency means reading everything, as does `--full`. Incremental scans are automatically triggered in the background on every Gate 1 and Gate 2 pass (`ontology/local.py:refresh_incremental_async`, coalesced via `fcntl.flock` on `.mathdesk/ontology/scan.lock`), and colliding Lean module declarations (`ModuleCollisionError`) are recorded as skipped rather than aborting the scan.

### 6.3 How agents use it

| When | What the agent gets |
|---|---|
| `register`, `council read` | Open gaps by name, claims not read yet, and lessons, for planning |
| `bootstrap` | The claim's gaps, limits, links, dead ends there and nearby, and lessons |
| `intent` (the message board) | Dead ends like the announced plan, what the claim still assumes, and who is working nearby |
| `heartbeat` | A reminder to log any approach that broke |
| `fail` | Open lessons the dead end might support |
| `ontology show`, `search` | Any other part, on request |

### 6.4 Rules
- A hypothesis is a **gap** only if it could be proved once and for all. One about the theorem's own inputs is an **input**, and a short comparison is a **limit**. Wrong labels can be corrected, and the correction is recorded.
- A gap is closed only when the claim that closes it has passed a gate.
- A claim that was not read is shown as unknown, never as free of gaps.
- A reviewer gets nothing about the claim until the blind reconstruction is in.
- A lesson reaches other problems only when dead ends from two problems support it **and** a person approves it.
- The ontology is advice. It changes no status and no gate.

---

## 7. Multi-Model Coordination Protocol (GPT + Claude + Gemini)

Every model uses the exact same **agent-pull** loop (via MCP tools or `mathdesk` CLI commands):

1. `mathdesk bootstrap --model <model> --harness <harness> [--role <role>] [--claim <id>]`
   - Routed by the **deterministic policy router** (§7.1) over `(role, subkind, tier)` with rolling 5h/7d quota pacing and sticky cache affinity.
   - Returns: assigned `run_id`, `lease_id`, role contract, `caps` (`turn_cap`, `ci_fail_cap`, `same_error_cap`), `handoff_digest` (on Tier 2/3 escalations), Failure Wiki entries for the target claim, its part of the ontology, worktree path, and writeback schema.
   - Enforces a strict static prompt prefix order (`repo_rules` → `statement_lean` → `dynamic_ticket_and_ontology`) to maximize prompt-cache hit rates.
   - `mathdesk intent "..."` announces the plan and returns dead ends like it.
2. Work in the assigned worktree (guarded and traced by hooks).
   - `mathdesk run-check <lean_file> [--task-id <id>]` — token-hygienic Lean check that truncates compiler output to the first 3 error blocks + goal state, hashes normalized diagnostics (`error_hash`), and tracks progress / `same_error_cap` early stopping.
   - `mathdesk heartbeat <lease_id>` — extends lease, returns any new team notes.
   - `mathdesk note <lease_id> --kind finding|status|problem "..."` — shares discoveries across models.
   - `mathdesk fail <lease_id> --pattern <tag> --strategy "..." --breaks-at "..." --salvage "..."` — logs each dead end when it happens, before trying the next approach.
   - `mathdesk propose --role <role> --reason "..."` — queues follow-up work for the next stateless strategist pass (nested CLI spawning of `claude`/`gemini`/`codex` is blocked by `guard.py`).
3. `mathdesk submit <lease_id> --summary "..." [--blind-reconstruction "..."]` (or `escalate_task` via MCP when caps are reached)
   - For Gate 2 reviews: two-phase submit (`submit-blind` → reveals vault intent → `submit-verdict`).
   - On escalation: packages a structured `≤ 2 KB` `handoff_digest` (git diff summary, last ≤3 compiler errors, strategies already tried) and advances the task tier, or marks it `blocked_needs_strategy` when tiers are exhausted.
   - Runs AgentRx trace audit, updates SQLite, and re-renders Obsidian `_Dashboard.md` / `_Failures.md`.

### 7.1 Deterministic Policy Router, Context Compaction & Autonomous Strategist
- **Tiered Routing Policies (`learning/router.py`):** Maps `(role, subkind, tier)` to ordered provider/model specs (`cascade_v1` default, `claude_sticky_v2`, and `baseline_always_frontier` for benchmarking), wired uniformly into both CLI `mathdesk bootstrap` and MCP `bootstrap`. Priority order is `reviewer > policy_author > author (escalated) > author (tier 1) > explorer > proof_writer > strategist`. Frontier Codex (`gpt`) is excluded from Tier 1 across worker roles so fast/cheap models handle initial attempts and Codex is reserved for strategizing, Tier 3 escalations, and independent Gate 2 reviews.
- **No-Stall Failover & Headroom Balancing:** When preferred Tier 1 providers are unavailable or a task exceeds `tier1_failover_grace_minutes` (default `5`), the router fails over automatically via headroom-aware `pick_fallback_provider` so active agents never stall waiting on a single provider.
- **Per-Session Context Compaction (`compact_required` & `submit_compaction`):** Synthetic 5h/7d quota lockouts are disabled by default (`quota_enforcement_enabled = false`) so agents keep working autonomously; `quota_ledger` still auto-records per-lease token usage on submit, release, and escalate for live telemetry (`mathdesk routing-stats` / `routing_stats`). Instead of locking out providers, token burn and context rot are controlled per session via dual-trigger compaction: when a session reaches either its per-family lease cadence (`compact_cadence_by_family`, default `{claude: 5, gemini: 4, gpt: 3}`) or its context token budget (`max_context_tokens_by_family`, default `{claude: 120_000, gemini: 90_000, gpt: 80_000}`), `bootstrap` returns `status: "compact_required"`. The agent compacts its context and reports a digest (plus optional `context_tokens`) via `submit_compaction` / `mathdesk compact`, logged in `session_compactions`. On checkpoint boundaries, `learn_compaction_cadence` auto-tunes both per-family lease cadence and bucketed (`0–40k`, `40–80k`, `80–120k`, `120–160k`, `160k+`) context-size caps from observed submit/expire outcomes.
- **Sticky Cache Affinity & Early Stopping:** Records `last_model_family` on each task to keep warm provider caches across retries, and stops workers early when `same_error_cap` (default 2 identical normalized Lean error hashes) or `turn_cap` (with a progress grace window when error counts decrease) is reached.
- **Autonomous Strategist & Live Swarm Controls (`desk_controls`):** Strategy proposals auto-approve by default (`auto_approve_strategies = true`; when manual approval is enabled, any registered agent may approve) so strategists do not stall on human clicks, while still queueing cross-agent critiques. Live dashboard controls (`max_active_leases`, non-blocking `checkpoint_every_n_leases` strategy audit tasks, `swarm_paused`, `require_red_team`, and stale-session reaping) govern all connected MCP agents in real time.
- **Counterfactual Routing Benchmark (`evals/routing_bench/`):** Frozen 30-task replay suite (`harness.py`, `tasks.json`) comparing `cascade_v1`, `claude_sticky_v2`, and `baseline_always_frontier` on Gate 1 pass rate, Codex 5h burn reduction (≥60% target), cache-adjusted tokens per verified claim, prompt cache hit ratio (≥70%), and escalation precision (≥50%).

---

## 7.5 Local Live Web Dashboard (`mathdesk serve`) & Proof Writing Stage

### Local Web Dashboard (`http://127.0.0.1:8787`)
Launched via `mathdesk serve` (or directly at the end of `mathdesk init --serve`), backed by FastAPI + Server-Sent Events (SSE) watching `desk.db`, `.mathdesk/traces/`, and the Obsidian project folder:
- **Live Agent Activity, Swarm Controls & Collaboration Feed:** Active leases (GPT / Claude / Gemini), heartbeats, worktrees, live concurrency & Strategy Audit checkpoint controls (`desk_controls`), collapsible **Anti-Meandering & Drift Watchdog** panel, stale-session reaper, internal agent message board, shared team notes, and real-time AgentRx + `router_decision` trace stream.
- **Interactive Obsidian + Lean Proof Graph:** Unified DAG combining Obsidian `claims/*.md` links with Lean's extracted `declarations.json` dependencies, rendered in 1:1 screen-pixel coordinates with multi-column track wrapping for large proofs, 2-finger scroll pan, pinch/`⌘`+wheel zoom-to-cursor, search, status filter pills, `Focus ±1`, Center on Selected (`◎`), color-coded verification gates, side-by-side rendered Obsidian proof prose, Lean source, and deep `obsidian://open?...` links.
- **3-Gate Review & Human Sign-Off Panel:** Inspect blind reconstructions vs. intended claims and click **Sign Off** (writes `human_signoff: true` as *you*, never as an agent).
- **Ontology:** The problem as goal, branches and claims with their gaps and dead ends, the shared lessons with Approve/Reject controls, and exactly what an agent on each claim receives.

### Final Proof Writing / Exposition Stage (`proof-write` Role)
Once a claim—or a full milestone DAG of claims—reaches `signed_off`, the Desk unlocks a dedicated **`proof-write`** task:
1. Topologically orders the verified claims using `declarations.json` and Obsidian `depends_on` links.
2. Synthesizes per-claim readable expositions (every paragraph anchored to exact Lean declaration names) and a unified manuscript in `<Project>/manuscript/Proof-Draft.md` (with optional `.tex` export and provenance/commit/axiom appendix).
3. Queues an independent cross-model **prose-vs-Lean fidelity review** before final human sign-off.

---

## 8. Python Package Layout (in `/path/to/mathdesk`)

```text
Agentic Math/
  pyproject.toml                 # uv-managed Python 3.12+ package (`mathdesk`)
  DESIGN.md                      # This architecture blueprint
  src/mathdesk/
    cli.py                       # Typer CLI: init, serve, doctor, bootstrap, lease, fail, note, submit, ontology
    mcp_server.py                # MCP server (mcp 2.x MCPServer) exposing the exact same Desk tools
    web/
      server.py                  # FastAPI + SSE local live dashboard (graph, proof viewer, traces, ontology, sign-off)
      static/                    # Lightweight local UI (interactive graph + live stream, zero external cloud deps)
    init_wizard.py               # Interactive project setup + hook/vault/CI scaffolder
    db.py                        # SQLite schema & transactional queries (BEGIN IMMEDIATE)
    vault.py                     # Obsidian Markdown parser/renderer (claims, _Dashboard.md, _Failures.md)
    git_ops.py                   # Worktree lifecycle, branch checks, stacked-PR merge routing
    lean.py                      # Generalized Gate 1 runner + Lean 4 declaration extractor (decl_hash)
    hooks/
      installer.py               # Installs Claude/Gemini/Codex & Git hooks
      guard.py                   # PreToolUse / pre-commit deterministic policy & atomicity enforcement
      tracer.py                  # PostToolUse structured JSONL trace collector
    graph/
      ClaimGraph.lean            # Reads hypotheses, links and copied proofs from compiled Lean
      __init__.py                # Runs the reader on what changed and builds the typed graph
    ontology/
      local.py                   # One problem: the scan plus live desk facts
      lessons.py                 # Lessons shared by all problems (~/.mathdesk/ontology.db)
      views.py                   # What agents, planners, the message board and the dashboard get
      notation.py                # Readable names for Lean statements
    learning/
      auditor.py                 # AgentRx trace structural auditor
      router.py                  # Deterministic policy router, quota pacing, escalation digests & takeover
      strategist.py              # Research Council and strategy proposals
    bridges/
      lefttosolve.py             # LeftToSolve problems: pull, heartbeat, submit, escalate
    hub.py                       # Cross-project registry (~/.mathdesk/)
    writing/
      compiler.py                # Topological proof-writing / exposition & LaTeX compiler
  evals/
    routing_bench/               # Frozen 30-task counterfactual routing benchmark (harness.py, tasks.json)
  templates/                     # Templates copied by `mathdesk init` (Obsidian notes, CI, hooks, join.txt, roles)
  tests/                         # Unit + integration tests for mathdesk itself (incl. test_router.py)
```

---

## 9. Implementation Roadmap

- **Milestone 1 (Core Skeleton + `init`):** `pyproject.toml`, SQLite DB, `mathdesk init` wizard, Obsidian claim/dashboard renderer, basic CLI + MCP `bootstrap`/`lease`/`fail`/`submit`.
- **Milestone 2 (Hooks + Trace Capture):** `.claude/settings.json`, `.gemini/settings.json`, Git hooks, `guard.py` (enforcing proof-vs-policy & human sign-off), and `tracer.py` (JSONL execution traces).
- **Milestone 3 (Lean Gate 1 + Sealed Blind Review):** Generalized `ci/check.py` + `decl_hash` extractor, worktree/stack manager, and two-phase sealed blind-reconstruction review.
- **Milestone 4 (Ontology):** Reader for compiled Lean, local and global levels, dashboard tab, message board and changes-only scans.
- **Milestone 5 (Live Migration):** Run `mathdesk init` / importer on `Causal Proof` + `Causal Equivalence` as the first real production project.

---

## 10. Planned Extension — SciLib RDF Semantic Proof Graph

An optional semantic-graph extension inspired by **SciLib (`scilib.ru` / `scilibai.ru`)** using **RDF / Linked Data** (`rdflib`, Turtle `.ttl` / JSON-LD) to enrich MathDesk's proof graph beyond flat `depends_on` wikilinks:

- **Separation of Meaning, Expression, and Carrier (SciLib principle):**
  - Give each mathematical object (Problem, Claim, Definition, Witness, Counterexample) a stable canonical URI, explicitly linked to its multiple representations:
    - *Human expression:* Obsidian Markdown / LaTeX prose (`claims/Cxx-*.md`)
    - *Formal expression:* Lean 4 declaration + `decl_hash` + Git commit SHA
    - *Computational expression:* SAT / Python / EM scripts & certificates (`experiments/*.md`)
    - *Literature anchor:* DOI / arXiv / LeftToSolve problem ID
- **Typed Mathematical Relations (RDF Triples):**
  - Replace untyped edges with explicit semantic predicates: `math:proves`, `math:refutes`, `math:reducesTo`, `math:specialCaseOf`, `math:generalizes`, `math:usesDefinition`, `math:witnessedBy`, `math:blindReconstructedAs`, `math:invalidatedBy`.
- **SHACL Validation & SPARQL Queries:**
  - Use SHACL shapes as an extra **semantic check** (e.g., every `signed_off` claim must have a `gate2Review` triple from a distinct `modelFamily` and a non-stale `declHash`).
  - Run SPARQL queries across *multiple* projects in `~/Vaults/<vault>/Engineering/Projects/` to discover reusable lemmas, shared definitions, and cross-project proof patterns.
- **Export / Federation:**
  - Auto-export `.mathdesk/graph.ttl` and `.mathdesk/graph.jsonld` on every vault sync so both the live web dashboard and external semantic-web / SciLib tooling can consume and extend the proof graph.
- **Down-the-Road Predictive Layer (`learning/predictor.py` — Proof-Approach & Graph Link Prediction):**
  - Fuse extracted **Lean 4 declaration dependency graphs** (local repos + Mathlib + LeftToSolve) with **SciLib RDF triples** and **Failure Wiki** outcomes into a unified typed graph.
  - Run graph link prediction / embedding retrieval (GNN, structural similarity, or JEPA-style latent trajectory predictor) over open frontier claims to surface:
    1. **Predicted Proof Approaches:** Top-k analogous lemmas, reductions, and tactic neighborhoods injected into `mathdesk bootstrap` alongside the ontology and Failure Wiki.
    2. **Predicted Graphic Proof Connections:** Candidate bridge edges rendered as **dashed violet links** in the Layered Proof DAG (visually distinct from verified solid Lean edges) and fed into `Strategist` proposals.
  - **Closed-Loop Training Signal:** Every accepted proof (Gate 1/2 pass) or logged `FailureRecord` labels the predicted edge/approach as positive or negative, continuously sharpening future predictions across projects.


