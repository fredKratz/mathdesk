# MathDesk — A Local-First, Learnable Harness for AI-Driven Math Research

> **Status:** Design Blueprint (v0.3, adds the Harness² build in §6.4)  
> **Stack:** Python (`uv`, `typer`, `mcp` (2.x MCPServer), `fastapi`, `pydantic`, `sqlite3`, `pytest`)  
> **Mode:** Agent-pull (Claude, GPT/Codex, Gemini via MCP + CLI + `join.txt`)  
> **Scope:** Lives inside each research project (Obsidian project folder + linked Git/Lean repo + local live dashboard)

---

## 1. Core Philosophy

MathDesk mechanizes the disciplined research workflow already proven in `Causal Proof` and `~/Vaults/<vault>/Engineering/Projects/Causal Equivalence`, while combining the strongest ideas from:

- **LeftToSolve** — Lease/heartbeat/release desk, structured Failure Wiki, single-file `join.txt` agent protocol.
- **Expositions** — Lean declaration extraction (`declarations.json`), content-addressed node keys (`decl_hash`) for automatic staleness detection, decomposed exposition tasks, agent team notes.
- **Maff** — Obsidian Markdown as mathematical source of truth + database for operational state, claim-centric vault graph, server-computed reviewer independence, tool-first `bootstrap` / `submit_run_outcome` MCP contract.
- **Microsoft Research on Learnable Agent Harnesses** —
  - **Self-HPO / RHO (H-step):** Analyze execution traces and failures to propose concrete, diffable harness upgrades (hooks, skills, context builders, checklists) without retraining model weights.
  - **ActiveSaddler:** Cluster recurring failures into tracked `failure_patterns` so harness evolution targets real bottlenecks rather than guessing.
  - **AgentRx (avoiding the Outcome Fallacy):** Evaluate *process traces* structurally (not just whether Lean compiled) to catch procedural violations, blind-review leaks, or vacuous proofs.
  - **ASSERT:** Turn every discovered policy invariant and review finding into a permanent, runnable regression eval.
  - **Freehand (The Bitter Lesson for Harnesses):** Enforce hard invariants deterministically via **hooks and gates**, while keeping prompts/skills minimal and periodically **pruning** rules that frontier models no longer need.

### Non-Negotiable Invariants
1. **Obsidian owns the math & human sign-off.** Git owns Lean code & CI policy. `.mathdesk/desk.db` owns operational state (leases, runs, provenance, traces, failures, evals).
2. **Three separate gates:** Gate 1 (Machine CI + kernel replay + negative controls) → Gate 2 (Independent review, by an agent that did not do the work, with **sealed blind reconstruction**) → Gate 3 (Human sign-off checkbox — agents are mechanically blocked from ticking it).
3. **Never trust self-declared independence.** Independence is computed from append-only provenance `(model_family, harness, session_id, commit_sha)`.
4. **Every failure compounds.** No dead end, CI rejection, or Gate 2 review finding is lost; each feeds the Failure Wiki and can be promoted into a permanent eval and/or harness upgrade.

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
        DB[("desk.db (SQLite)<br/>tasks, leases, provenance,<br/>failures, patterns, metrics")]
        TR["traces/*.jsonl<br/>(AgentRx structured traces)"]
        HR["harness/ (versioned)<br/>skills, roles, hook-rules, join.txt"]
        EV["evals/ (growing pytest suite)<br/>policy, trace, & math replay evals"]
        CI["ci/ (Gate 1 verifier + Lean extractor)"]
    end

    subgraph Hooks["4-Layer Hook System"]
        HH["Agent CLI Hooks<br/>(Claude / Gemini / Codex)"]
        GH["Git Hooks<br/>(pre-commit / pre-push / post-merge)"]
        DH["Desk Lifecycle Hooks<br/>(bootstrap / lease / submit / merge)"]
        LH["Learning Hooks<br/>(on_failure / on_finding / on_reject)"]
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
    LH --> DB
    LH --> EV
    LH -->|"proposes patch"| HR
    EV -->|"gates promotion"| HR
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
   - Creates `.mathdesk/config.toml`, `.mathdesk/desk.db` (SQLite), `.mathdesk/traces/`, `.mathdesk/harness/`, `.mathdesk/evals/`.
   - Scaffolds generalized Gate 1 verifier (`ci/check.py`, `ci/test.py`, `ci/Audit.lean`, `ci/statement.txt`, plus optional Lean declaration extractor).
   - Generates `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, and `.mathdesk/harness/join.txt` pointing all models to the exact same `mathdesk` CLI / MCP contract.
3. **Obsidian Scaffolding**
   - Creates `_Problem.md`, `_Dashboard.md`, `_Failures.md`, `claims/`, `experiments/`, `reviews/`.
   - Optional importer (`mathdesk import-legacy`) to migrate an existing project like `Causal Equivalence` cleanly without losing history.
4. **Hook, MCP & Live Dashboard Wiring**
   - Installs Git hooks (`pre-commit`, `pre-push`, `post-merge`) into `.git/hooks/` (non-destructively chaining if hooks exist).
   - Writes Claude Code hooks into `.claude/settings.json` (`PreToolUse`, `PostToolUse`, `Stop`), Gemini CLI hooks into `.gemini/settings.json`, and registers the local `mathdesk mcp` server config.
   - Runs a self-check (`mathdesk doctor`) verifying Lean/elan, git, vault path, hooks, and baseline evals.
   - Optionally starts the **local live web dashboard** (`mathdesk serve`, e.g., `http://127.0.0.1:8787`) so you can watch agents, the Obsidian/Lean proof graph, and eval results in real time.

---

## 4. Obsidian Vault Layout & Claim Graph

Living inside `~/Vaults/<vault>/Engineering/Projects/<Project>/`:

```text
<Project>/
  _Problem.md                 # Goal, formal conjectures, paper links, scope
  _Dashboard.md               # Auto-rendered: "Only you tick these", PR stack, open queue, Mermaid DAG
  _Failures.md                # Auto-rendered Failure Wiki grouped by claim & failure pattern
  _Evals.md                   # Auto-rendered eval pass rates, per-model stats, harness version changelog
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

## 5. The 4-Layer Hook Architecture

Hooks turn soft prompt instructions into **hard deterministic guardrails** and **automatic telemetry**:

### Layer 1: Agent Harness Hooks (`.claude/settings.json`, `.gemini/settings.json`, Codex wrapper)
| Hook Event | Action |
|---|---|
| `PreToolUse` (file edit / write / shell) | **Guardrail & Atomicity:** Block edits outside the active lease's declared claim/file scope; block edits to `ci/statement.txt` or `ci/` on `proof/*` branches; block edits to `*.lean` on `policy/*` branches; block any write that sets `human_signoff: true` or ticks `Only you tick these`; block `gh pr merge` / `git merge main` / force-push; block reviewers from modifying repo files. |
| `PostToolUse` (shell / edit / MCP) | **Telemetry (AgentRx):** Append compact structured event `(ts, run_id, tool, target, exit_code)` to `.mathdesk/traces/<run_id>.jsonl`. |
| `Stop` / Session End | **Continuity:** Verify the active lease was either submitted (`submit_outcome`) or explicitly released with a handoff/failure record; warn or block silent abandonment. |

### Layer 2: Git Hooks (`.git/hooks/`)
| Hook | Action |
|---|---|
| `pre-commit` | Enforce branch naming (`proof/*`, `policy/*`, `harness/*`), single-claim/task commit atomicity, proof-vs-policy file separation, and fast Lean source-policy token scan. |
| `pre-push` | Block direct pushes to `main` and force-pushes; run Gate 1 (`ci/check.py`) in an isolated scratch copy; on pass, **auto-queue a Gate 2 cross-model review task** for that exact commit SHA with `exclude_models=[author_model]`. |
| `post-merge` | Re-extract `declarations.json`, detect `decl_hash` changes, auto-queue a `policy/audit` task for newly merged theorems, and detect stacked child branches/PRs that need retargeting to `main`. |

### Concurrency & Atomicity Guarantees
- **Single-writer lock:** Only one active `author` lease can target a given Lean file or claim at a time (parallel `explore` runs use isolated worktrees and write only to `experiments/`).
- **Transactional state:** All Desk mutations run inside SQLite `BEGIN IMMEDIATE` transactions, and all Obsidian generated views (`_Dashboard.md`, `_Failures.md`, `_Evals.md`) use atomic `temp → fsync → os.replace` writes so concurrent GPT, Claude, and Gemini sessions never corrupt state.

### Layer 3: Desk Lifecycle Hooks (inside `mathdesk` CLI / MCP)
| Event | Action |
|---|---|
| `on_bootstrap` | Resolve caller's `(model_family, harness, session_id)`, compute eligible tasks via provenance, inject only the **relevant** Failure Wiki entries + active harness skills (keeping context lean). |
| `on_lease` | Create an isolated `git worktree` + branch; if role is `reviewer`, generate a **sealed blind-review bundle** (pinned Lean source only, stripping vault claims/notes until `blind_reconstruction` is submitted). |
| `on_submit` | Validate structured outcome schema, run AgentRx trace audit on `.mathdesk/traces/<run_id>.jsonl`, update SQLite, and re-render `_Dashboard.md` / `_Failures.md`. |

### Layer 4: Learning Hooks (Fueling the Evolving Harness)
| Trigger | Action |
|---|---|
| `on_failure` (abandoned approach / Lean dead end) | Record in `failures` table, tag with a `failure_pattern`, and check if pattern frequency crosses threshold to queue a `HarnessOptimizer` task. |
| `on_ci_reject` / `on_trace_violation` | Auto-draft a **candidate regression eval** in `.mathdesk/evals/candidates/` capturing the exact triggering artifact/trace. |
| `on_review_finding` (severity `important` or `changes_requested`) | Link finding to the authoring model/harness version, classify its failure pattern (e.g., `vacuous-statement`, `prose-lean-mismatch`, `missing-locality-check`), and draft a candidate eval + skill/checklist refinement. |

---

## 6. The Learnable Harness & Growing Eval Loop

This is what turns MathDesk from a static workflow tool into a **growing, evolving learning harness**:

```mermaid
flowchart LR
    RUN["Agent Run<br/>(GPT / Claude / Gemini)"] --> TRACE["Structured Trace<br/>(.mathdesk/traces/*.jsonl)"]
    RUN --> OUT["Outcome / CI / Gate 2 Review"]
    TRACE --> RX["AgentRx Trace Auditor<br/>(catches Outcome Fallacy)"]
    OUT --> PAT["Failure Pattern Tracker<br/>(ActiveSaddler taxonomy)"]
    RX --> PAT
    PAT --> CAND["Candidate Eval +<br/>Harness Patch Proposal"]
    CAND --> OPT["HarnessOptimizer Run<br/>(Self-HPO H-step)"]
    OPT --> SUITE["Living Eval Suite<br/>(.mathdesk/evals/ via pytest)"]
    SUITE -->|"Pass (0 regressions)"| PROMO["Human Approve / Promote<br/>(versioned harness vN → vN+1)"]
    PROMO -->|"next bootstrap"| RUN
```

### 6.1 Modular, Versioned Harness Artifacts (`.mathdesk/harness/`)
Every piece of the harness is a small, human-readable, git-versioned file (never buried inside Python code):
- `roles/<role>.md` — compact role contracts (`author`, `reviewer`, `policy-author`, `explorer`, `expositor`, `harness-optimizer`).
- `skills/<topic>.md` — learned, narrowly scoped mathematical & Lean tactics/pitfalls (e.g., `lean4-std-finite-support.md`, `causal-locality-checklist.md`), tagged with `applies_to` so `bootstrap` only loads what's relevant.
- `policies/hooks.toml` — declarative hook rules (forbidden paths per branch type, protected frontmatter keys, required trace checks).
- `policies/routing.toml` — cross-model independence rules and per-task model affinity (updated from empirical pass rates!).
- `manifest.json` — current harness version (`v0.1.0`), changelog, and per-artifact usage/effectiveness stats.

### 6.2 Three Tiers of Growing Evals (`.mathdesk/evals/`)
Evals are **learned as you go**—every real failure or review catch becomes a permanent test:

1. **Tier 1 — Deterministic Policy & Negative-Control Evals (instant, zero LLM cost)**
   - Runs via `pytest` on every harness change and CI run.
   - Includes your `ci/test.py` Lean negative controls *plus* learned traps: e.g., "a PR touching both `Figure32a.lean` and `ci/Audit.lean` is blocked", "an edit setting `human_signoff: true` is rejected by `PreToolUse`", "a declaration edit invalidates `decl_hash`".
2. **Tier 2 — Trace / Process Evals (AgentRx-style, fast, zero LLM cost)**
   - Structural assertions over `.mathdesk/traces/<run_id>.jsonl` to defeat the **Outcome Fallacy**:
     - Did an `author` run check `failures` before editing Lean?
     - Did a `reviewer` run execute local reproduction commands (`check.py`, `#print axioms`) rather than trusting CI links?
     - Did a `reviewer` submit `blind_reconstruction` *before* accessing the vault's intended claim?
     - Did an `explorer` run log its Python/SAT script and exact rational/numeric bounds?
3. **Tier 3 — Math & Cross-Model Replay Evals (curated benchmark, opt-in LLM cost)**
   - Real historical traps from your projects (e.g., *Can a reviewer catch the printed §7.3 typo in blind reconstruction? Can an author avoid vacuous `EmpiricalMass` statements? Can a model prove a known lemma cleanly under harness vN+1 vs vN?*).
   - Tracks per-model (`claude`, `gpt`, `gemini`) and per-harness-version metrics in SQLite:
     - First-pass Gate 1 rate
     - Gate 2 approval rate (and `important` findings per PR)
     - Blind-reconstruction fidelity rate
     - Dead-end repeat rate (should trend toward 0)

### 6.3 Evolution & Freehand Pruning
- **Propose (`H-step`):** When a `failure_pattern` recurs (or you run `mathdesk evolve`), a `HarnessOptimizer` agent (any model) reads the clustered traces and findings, writes a small PR/patch to `.mathdesk/harness/` + a new Tier 1/2 eval in `.mathdesk/evals/`, and runs `mathdesk eval run`.
- **Gate:** A harness patch can only be promoted if **100% of existing evals pass** and the new eval fails on the old harness / passes on the new harness.
- **Prune (Freehand principle):** `mathdesk harness audit` flags skills or prompt rules that haven't triggered or improved outcomes over the last $N$ runs, letting you delete bloat as GPT, Claude, and Gemini get stronger.

### 6.4 Harness² (built)

Harness² (`learning/harness2.py`, after Google Research's Harness², arXiv:2610.14224) lets agents improve their own instructions while the model stays fixed. It works alongside the `harness/` directory in §6.1, which still holds `join.txt`, the learned skills and the `evolve` patches.

**Eight components.** Each is a plain file that agents can read and edit through the desk:

| Component | File | Holds |
|---|---|---|
| `system_prompt` | `system_prompt.md` | Research identity and protocol |
| `guardrails` | `guardrails.md` | Verification and scope rules |
| `memory` | `memory.md` | Facts worth keeping across tasks |
| `skills` | `skills.md` | Proof and Lean workflows |
| `tool_guidance` | `tool_guidance.md` | When and how to use Lean and the CLI |
| `scripts` | `scripts/` | Helper scripts |
| `subagents` | `subagents.md` | Role handoffs and delegation |
| `plugins` | `plugins.toml` | Hook and trace settings |

**Three layers.** `bootstrap` returns the task layer if the claim has one, otherwise the project layer.

| Layer | Location | Scope |
|---|---|---|
| L0 global | `~/.mathdesk/harness2/` (or `$MATHDESK_HUB_DIR`) | All projects |
| L1 project | `.mathdesk/harness2/` | One project |
| L2 task | `.mathdesk/problems/<claim>/harness2/` | One claim |

The task layer is copied from the project layer when it is first used. Later project changes do not reach it. The global layer is not merged into projects: agents see it on the dashboard, not in `bootstrap`.

**Two loops.** Every step is a row in the `harness2_steps` table.

```mermaid
flowchart LR
    PR["Propose<br/>one component edit"] --> PB{"Probe:<br/>did it help?"}
    PB -->|no| DI["Discarded"]
    PB -->|yes| CO["Compose<br/>into the task layer (L2)"]
    CO --> RE["Reflect<br/>into the project layer (L1)"]
    RE --> GL["Promote<br/>to the global layer (L0)"]
```

1. **Task loop:** `h2 propose`, `h2 probe`, `h2 compose`. Only edits whose probe passed are composed.
2. **Harness loop:** `h2 reflect` appends composed edits to the project layer, and `h2 promote-global` appends those to the global layer. Both then run the eval suite.

The first four steps are also MCP tools (`h2_propose`, `h2_probe`, `h2_compose`, `h2_reflect`), as is `h2_get_harness`. Promotion to the global layer is available only in the CLI and dashboard.

**Current limits**
- Probe results are reported by the agent. The desk does not run the probe.
- `reflect` and `promote-global` write their edits before the evals run. A failed eval is reported as `eval_passed: false`, but the edits stay.
- `reflect` appends a composed script to `scripts/README.md`, not to its own file.

---

## 7. Multi-Model Coordination Protocol (GPT + Claude + Gemini)

Every model uses the exact same **agent-pull** loop (via MCP tools or `mathdesk` CLI commands):

1. `mathdesk bootstrap --model <model> --harness <harness> [--role <role>] [--claim <id>]`
   - Returns: assigned `run_id`, `lease_id`, role contract, relevant learned skills, Failure Wiki entries for the target claim, worktree path, and writeback schema.
2. Work in the assigned worktree (guarded and traced by hooks).
   - `mathdesk heartbeat <lease_id>` — extends lease, returns any new team notes.
   - `mathdesk note <lease_id> --kind finding|status|problem "..."` — shares discoveries across models.
   - `mathdesk fail <lease_id> --pattern <tag> --strategy "..." --breaks-at "..." --salvage "..."` — logs a dead end before pivoting or releasing.
3. `mathdesk submit <lease_id> --summary "..." [--blind-reconstruction "..."]`
   - For Gate 2 reviews: two-phase submit (`submit-blind` → reveals vault intent → `submit-verdict`).
   - Runs AgentRx trace audit, updates SQLite, re-renders Obsidian `_Dashboard.md` / `_Failures.md`, and triggers learning hooks.

---

## 7.5 Local Live Web Dashboard (`mathdesk serve`) & Proof Writing Stage

### Local Web Dashboard (`http://127.0.0.1:8787`)
Launched via `mathdesk serve` (or directly at the end of `mathdesk init --serve`), backed by FastAPI + Server-Sent Events (SSE) watching `desk.db`, `.mathdesk/traces/`, and the Obsidian project folder:
- **Live Agent Activity & Collaboration Feed:** Active leases (GPT / Claude / Gemini), heartbeats, worktrees, shared team notes, and real-time AgentRx trace stream.
- **Interactive Obsidian + Lean Proof Graph:** Unified DAG combining Obsidian `claims/*.md` links with Lean's extracted `declarations.json` dependencies, color-coded by verification gate, with side-by-side rendered Obsidian proof prose, Lean source, and deep `obsidian://open?...` links.
- **3-Gate Review & Human Sign-Off Panel:** Inspect blind reconstructions vs. intended claims and click **Sign Off** (writes `human_signoff: true` as *you*, never as an agent).
- **Eval & Learning Telemetry:** Per-model pass rates, AgentRx violation logs, ActiveSaddler failure-pattern trends, living eval results, and pending `HarnessOptimizer` patch diffs with Approve/Reject controls.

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
    cli.py                       # Typer CLI: init, serve, doctor, bootstrap, lease, fail, note, submit, eval, evolve
    mcp_server.py                # MCP server (mcp 2.x MCPServer) exposing the exact same Desk tools
    web/
      server.py                  # FastAPI + SSE local live dashboard (graph, proof viewer, traces, evals, sign-off)
      static/                    # Lightweight local UI (interactive graph + live stream, zero external cloud deps)
    init_wizard.py               # Interactive project setup + hook/vault/CI scaffolder
    db.py                        # SQLite schema & transactional queries (BEGIN IMMEDIATE)
    vault.py                     # Obsidian Markdown parser/renderer (claims, _Dashboard.md, _Failures.md, _Evals.md)
    git_ops.py                   # Worktree lifecycle, branch checks, stacked-PR merge routing
    lean.py                      # Generalized Gate 1 runner + Lean 4 declaration extractor (decl_hash)
    hooks/
      installer.py               # Installs Claude/Gemini/Codex & Git hooks
      guard.py                   # PreToolUse / pre-commit deterministic policy & atomicity enforcement
      tracer.py                  # PostToolUse structured JSONL trace collector
    learning/
      auditor.py                 # AgentRx trace structural auditor
      evals.py                   # ASSERT-style eval runner & candidate promoter
      evolve.py                  # Self-HPO H-step patch verifier & Freehand pruner
      harness2.py                # Harness²: 8 components, 3 layers, propose/probe/compose/reflect
      hierarchy.py               # Problem -> domain -> global distillation of learnings
      router.py                  # Learned role routing and takeover of stalled work
      skillopt.py                # Bounded, versioned edits to best_skill.md
      strategist.py              # Research Council and strategy proposals
    bridges/
      lefttosolve.py             # LeftToSolve problems: pull, heartbeat, submit, escalate
    hub.py                       # Cross-project registry and L0 global harness (~/.mathdesk/)
    writing/
      compiler.py                # Topological proof-writing / exposition & LaTeX compiler
  templates/                     # Templates copied by `mathdesk init` (Obsidian notes, CI, hooks, join.txt, roles)
  tests/                         # Unit + integration tests for mathdesk itself
```

---

## 9. Implementation Roadmap

- **Milestone 1 (Core Skeleton + `init`):** `pyproject.toml`, SQLite DB, `mathdesk init` wizard, Obsidian claim/dashboard renderer, basic CLI + MCP `bootstrap`/`lease`/`fail`/`submit`.
- **Milestone 2 (Hooks + Trace Capture):** `.claude/settings.json`, `.gemini/settings.json`, Git hooks, `guard.py` (enforcing proof-vs-policy & human sign-off), and `tracer.py` (JSONL execution traces).
- **Milestone 3 (Lean Gate 1 + Sealed Blind Review):** Generalized `ci/check.py` + `decl_hash` extractor, worktree/stack manager, and two-phase sealed blind-reconstruction review.
- **Milestone 4 (Learnable Harness + Growing Evals):** AgentRx trace auditor, ActiveSaddler failure-pattern tracker, `mathdesk eval` promoter/runner, and `mathdesk evolve` (H-step harness patch verification + Freehand pruning).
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
  - Use SHACL shapes as an extra **Tier 1 semantic eval** (e.g., every `signed_off` claim must have a `gate2Review` triple from a distinct `modelFamily` and a non-stale `declHash`).
  - Run SPARQL queries across *multiple* projects in `~/Vaults/<vault>/Engineering/Projects/` to discover reusable lemmas, shared definitions, and cross-project proof patterns.
- **Export / Federation:**
  - Auto-export `.mathdesk/graph.ttl` and `.mathdesk/graph.jsonld` on every vault sync so both the live web dashboard and external semantic-web / SciLib tooling can consume and extend the proof graph.
- **Down-the-Road Predictive Layer (`learning/predictor.py` — Proof-Approach & Graph Link Prediction):**
  - Fuse extracted **Lean 4 declaration dependency graphs** (local repos + Mathlib + LeftToSolve) with **SciLib RDF triples** and **Failure Wiki** outcomes into a unified typed graph.
  - Run graph link prediction / embedding retrieval (GNN, structural similarity, or JEPA-style latent trajectory predictor) over open frontier claims to surface:
    1. **Predicted Proof Approaches:** Top-k analogous lemmas, reductions, and tactic neighborhoods injected into `mathdesk bootstrap` alongside `best_skill.md` and Failure Wiki.
    2. **Predicted Graphic Proof Connections:** Candidate bridge edges rendered as **dashed violet links** in the Layered Proof DAG (visually distinct from verified solid Lean edges) and fed into `Strategist` proposals.
  - **Closed-Loop Training Signal:** Every accepted proof (Gate 1/2 pass) or logged `FailureRecord` labels the predicted edge/approach as positive or negative, continuously sharpening future predictions across projects.


