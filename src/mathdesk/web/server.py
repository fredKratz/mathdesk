"""FastAPI + SSE local live dashboard — Awwwards editorial scientific workbench."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel

from mathdesk.bridges.lefttosolve import (
    escalate_lts_problem,
    heartbeat_all_lts_leases,
    list_lts_leases,
    pull_next_problem,
)
from mathdesk.config import ProjectConfig, load_config
from mathdesk.db import DeskDB
from mathdesk.hooks.tracer import list_recent_traces
from mathdesk.hub import (
    find_registered_project_config,
    list_global_domains,
    list_registered_projects,
    load_last_project_slug,
    register_project,
    resolve_project_config,
    save_last_project_slug,
)
from mathdesk.learning.evals import promote_candidate_eval, run_eval_suite
from mathdesk.learning.evolve import (
    approve_harness_patch,
    list_harness_patches,
    reject_harness_patch,
    scan_and_propose_patches,
)
from mathdesk.learning.harness2 import (
    HARNESS2_COMPONENTS,
    get_global_harness_overview,
    get_harness2_overview,
    get_layered_component,
    get_task_harness_overview,
    load_effective_harness,
    promote_project_to_global_harness,
    reflect_to_persistent_harness,
)
from mathdesk.learning.hierarchy import distill_learnings, list_hierarchical_summary
from mathdesk.learning.router import (
    accept_takeover,
    compute_role_affinity,
    detect_meandering_alerts,
    detect_takeover_suggestions,
)
from mathdesk.learning.skillopt import (
    ensure_best_skill,
    list_skill_versions,
    promote_skill_version,
    reflect_and_propose_from_failures,
    rollback_skill_version,
)
from mathdesk.learning.strategist import (
    approve_strategy_proposal,
    list_council_messages,
    list_strategy_proposals,
    post_council_message,
    queue_red_team_critic,
    reject_strategy_proposal,
)
from mathdesk.vault import sync_all_views, sync_claim_note_from_db
from mathdesk.writing.compiler import compile_proof_manuscript


class CouncilPostBody(BaseModel):
    sender: str = "human"
    content: str
    target_models: str = "all"
    claim_id: str | None = None


DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>MathDesk · Live Research Workbench</title>
<link rel="preconnect" href="https://fonts.googleapis.com" />
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
<link href="https://fonts.googleapis.com/css2?family=Instrument+Serif:ital@0;1&family=Inter:wght@400;500;600&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet" />
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.css" />
<script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.js"></script>
<script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/contrib/auto-render.min.js"></script>
<style>
  :root {
    /* Palette anchored in Awwwards SOTD The Content Architecture (#232323 / #F1EEE7) */
    --bg: #141413;
    --surface: #1b1b19;
    --surface-2: #232320;
    --surface-3: #2b2b27;
    --ink: #f1eee7;
    --ink-dim: #b5b0a4;
    --ink-muted: #7d786d;
    --hairline: rgba(241, 238, 231, 0.10);
    --hairline-strong: rgba(241, 238, 231, 0.20);
    --emerald: #34d399;
    --emerald-bg: rgba(52, 211, 153, 0.12);
    --amber: #fbbf24;
    --amber-bg: rgba(251, 191, 36, 0.12);
    --cobalt: #60a5fa;
    --cobalt-bg: rgba(96, 165, 250, 0.13);
    --coral: #f87171;
    --coral-bg: rgba(248, 113, 113, 0.13);
    --violet: #c084fc;
    --radius: 12px;
    --font-serif: "Instrument Serif", Georgia, serif;
    --font-sans: "Inter", -apple-system, BlinkMacSystemFont, sans-serif;
    --font-mono: "JetBrains Mono", ui-monospace, SFMono-Regular, monospace;
  }

  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; background: var(--bg); color: var(--ink); font-family: var(--font-sans); -webkit-font-smoothing: antialiased; }
  body { min-height: 100vh; background-image: radial-gradient(circle at 12% 0%, rgba(241, 238, 231, 0.045), transparent 42%), radial-gradient(circle at 88% 10%, rgba(96, 165, 250, 0.04), transparent 36%); }

  /* Top Command Bar */
  .topbar {
    position: sticky; top: 0; z-index: 30;
    display: flex; align-items: center; justify-content: space-between; gap: 16px;
    padding: 14px 28px;
    background: rgba(20, 20, 19, 0.86);
    backdrop-filter: blur(14px);
    border-bottom: 1px solid var(--hairline);
  }
  .brand { display: flex; align-items: baseline; gap: 12px; }
  .brand-mark { font-family: var(--font-mono); font-size: 11px; letter-spacing: 0.14em; text-transform: uppercase; color: var(--ink-muted); padding: 3px 8px; border: 1px solid var(--hairline-strong); border-radius: 999px; }
  .brand h1 { font-family: var(--font-serif); font-size: 26px; font-weight: 400; margin: 0; letter-spacing: 0.01em; color: var(--ink); }
  .topbar-right { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .nav-tabs {
    display: flex; gap: 6px; padding: 10px 28px; border-bottom: 1px solid var(--hairline);
    background: #171715; overflow-x: auto;
  }
  .nav-tab {
    font-family: var(--font-mono); font-size: 11.5px; letter-spacing: 0.04em;
    padding: 7px 14px; border-radius: 8px; border: 1px solid transparent;
    background: transparent; color: var(--ink-muted); cursor: pointer; white-space: nowrap;
    display: inline-flex; align-items: center; gap: 7px;
  }
  .nav-tab:hover { color: var(--ink); background: var(--surface); }
  .nav-tab.active { background: var(--surface-2); border-color: var(--hairline-strong); color: var(--ink); font-weight: 600; }
  .tab-badge { font-size: 10px; padding: 1px 6px; border-radius: 999px; background: rgba(241,238,231,0.10); color: var(--ink-dim); }
  .view-section { display: none; flex-direction: column; gap: 18px; }
  .view-section.active { display: flex; }
  .agent-cards { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 16px; }
  .agent-card { background: var(--surface); border: 1px solid var(--hairline); border-radius: var(--radius); padding: 16px 18px; }
  .two-col { display: grid; grid-template-columns: minmax(0, 1.15fr) minmax(0, 1fr); gap: 18px; }
  .pill { font-family: var(--font-mono); font-size: 11px; padding: 5px 10px; border-radius: 999px; border: 1px solid var(--hairline); background: var(--surface); color: var(--ink-dim); display: inline-flex; align-items: center; gap: 6px; }
  .live-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--emerald); box-shadow: 0 0 10px var(--emerald); animation: pulse 2.2s infinite; }
  @keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.35; } }
  @media (prefers-reduced-motion: reduce) { .live-dot { animation: none; } * { transition: none !important; } }

  /* Main Container */
  .wrap { max-width: 1520px; margin: 0 auto; padding: 22px 28px 40px; display: flex; flex-direction: column; gap: 18px; }

  /* KPI Strip */
  .kpi-strip { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; }
  .kpi {
    background: var(--surface); border: 1px solid var(--hairline); border-radius: var(--radius);
    padding: 14px 18px; display: flex; justify-content: space-between; align-items: flex-end;
  }
  .kpi-label { font-family: var(--font-mono); font-size: 10px; letter-spacing: 0.12em; text-transform: uppercase; color: var(--ink-muted); margin-bottom: 6px; }
  .kpi-val { font-family: var(--font-serif); font-size: 34px; line-height: 1; color: var(--ink); }
  .kpi-sub { font-family: var(--font-mono); font-size: 11px; color: var(--ink-dim); }

  /* Primary Split Workbench */
  .workbench { display: grid; grid-template-columns: minmax(0, 1.15fr) minmax(0, 1fr); gap: 18px; align-items: start; }
  .panel {
    background: var(--surface); border: 1px solid var(--hairline); border-radius: var(--radius);
    overflow: hidden;
  }
  .panel-head {
    padding: 13px 18px; border-bottom: 1px solid var(--hairline);
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
    background: linear-gradient(180deg, rgba(241,238,231,0.025), transparent);
  }
  .panel-title { font-family: var(--font-mono); font-size: 11px; letter-spacing: 0.12em; text-transform: uppercase; color: var(--ink-dim); margin: 0; }
  .panel-body { padding: 16px 18px; }

  /* Proof Graph SVG */
  .graph-frame {
    background: #10100f; border: 1px solid var(--hairline); border-radius: 10px;
    padding: 12px; position: relative; overflow: hidden;
  }
  .graph-frame.expanded {
    position: fixed; inset: 20px; z-index: 55;
    box-shadow: 0 24px 80px rgba(0,0,0,0.8);
    display: flex; flex-direction: column;
  }
  .graph-frame.expanded .graph-viewport { flex: 1; height: auto; max-height: none; }
  .graph-viewport {
    width: 100%; height: 420px; overflow: hidden; cursor: grab; position: relative;
    border-radius: 8px; background: #0c0c0b;
  }
  .graph-viewport:active { cursor: grabbing; }
  .graph-viewport svg { width: 100%; height: 100%; display: block; user-select: none; }
  .graph-controls {
    position: absolute; top: 10px; right: 10px; z-index: 10;
    display: flex; gap: 4px; background: rgba(20, 20, 19, 0.88);
    backdrop-filter: blur(8px); padding: 4px; border-radius: 8px;
    border: 1px solid var(--hairline-strong);
  }
  .graph-controls button {
    font-family: var(--font-mono); font-size: 11px; padding: 4px 8px;
    border-radius: 5px; border: 1px solid transparent; background: transparent;
    color: var(--ink); cursor: pointer;
  }
  .graph-controls button:hover { background: var(--surface-3); border-color: var(--hairline-strong); }
  .council-grid { display: grid; grid-template-columns: minmax(0, 1.3fr) minmax(0, 1fr); gap: 18px; }
  .chat-stream { max-height: 310px; overflow: auto; display: flex; flex-direction: column; gap: 8px; margin-bottom: 12px; padding-right: 4px; }
  .chat-msg { padding: 10px 13px; border-radius: 9px; border: 1px solid var(--hairline); background: var(--surface-2); font-size: 13px; line-height: 1.5; }
  .chat-msg.fam-human { border-left: 3px solid var(--ink); background: #262522; }
  .chat-msg.fam-claude { border-left: 3px solid var(--amber); }
  .chat-msg.fam-gpt { border-left: 3px solid var(--emerald); }
  .chat-msg.fam-gemini { border-left: 3px solid var(--cobalt); }
  .chat-compose { display: flex; gap: 8px; align-items: stretch; flex-wrap: wrap; }
  .chat-compose select, .chat-compose input, .chat-compose textarea {
    background: #10100f; border: 1px solid var(--hairline-strong); border-radius: 7px;
    color: var(--ink); font-family: var(--font-sans); font-size: 13.5px; padding: 9px 12px;
  }
  .chat-compose input { flex: 1; min-width: 220px; }
  .chat-compose textarea { width: 100%; min-height: 96px; resize: vertical; line-height: 1.55; }
  .legend { display: flex; gap: 12px; flex-wrap: wrap; margin-top: 10px; font-family: var(--font-mono); font-size: 10px; color: var(--ink-muted); }
  .legend-item { display: inline-flex; align-items: center; gap: 5px; }
  .legend-swatch { width: 8px; height: 8px; border-radius: 50%; }

  /* Claim Rows */
  .claims-list { display: flex; flex-direction: column; gap: 8px; margin-top: 14px; }
  .claim-row {
    width: 100%; text-align: left; background: var(--surface-2); border: 1px solid var(--hairline);
    border-radius: 9px; padding: 11px 14px; color: var(--ink); cursor: pointer;
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
    transition: border-color .16s ease, background .16s ease, transform .16s ease;
  }
  .claim-row:hover, .claim-row:focus-visible { border-color: var(--hairline-strong); background: var(--surface-3); outline: none; }
  .claim-row.active { border-color: var(--ink); background: var(--surface-3); }
  .claim-id { font-family: var(--font-mono); font-size: 12px; font-weight: 600; color: var(--ink); margin-right: 8px; }
  .claim-title { font-size: 13.5px; font-weight: 500; color: var(--ink); }
  .claim-meta { font-family: var(--font-mono); font-size: 11px; color: var(--ink-muted); margin-top: 3px; }

  /* Status Badges */
  .badge {
    font-family: var(--font-mono); font-size: 10px; letter-spacing: 0.06em; text-transform: uppercase;
    padding: 4px 8px; border-radius: 6px; font-weight: 600; white-space: nowrap;
  }
  .st-signed_off { background: var(--emerald-bg); color: var(--emerald); border: 1px solid rgba(52,211,153,0.30); }
  .st-gate2_pass { background: rgba(52,211,153,0.18); color: #6ee7b7; border: 1px solid rgba(52,211,153,0.35); }
  .st-gate1_pass { background: var(--amber-bg); color: var(--amber); border: 1px solid rgba(251,191,36,0.30); }
  .st-in_progress { background: var(--cobalt-bg); color: var(--cobalt); border: 1px solid rgba(96,165,250,0.30); }
  .st-stale { background: var(--coral-bg); color: var(--coral); border: 1px solid rgba(248,113,113,0.35); }
  .st-open, .st-exploratory { background: rgba(241,238,231,0.06); color: var(--ink-dim); border: 1px solid var(--hairline); }

  /* Buttons */
  .btn {
    font-family: var(--font-mono); font-size: 11px; font-weight: 600; letter-spacing: 0.04em;
    padding: 7px 12px; border-radius: 7px; border: 1px solid var(--hairline-strong);
    background: var(--surface-2); color: var(--ink); cursor: pointer;
    transition: background .15s ease, border-color .15s ease;
  }
  .btn:hover, .btn:focus-visible { background: var(--surface-3); border-color: var(--ink); outline: none; }
  .btn-primary { background: var(--ink); color: #141413; border-color: var(--ink); }
  .btn-primary:hover { background: #fff; }
  .btn-emerald { background: var(--emerald); color: #052e16; border-color: var(--emerald); }
  .btn-emerald:hover { filter: brightness(1.06); }
  .btn-sm { padding: 4px 9px; font-size: 10.5px; }

  /* Dual Proof Inspector */
  .inspector-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; margin-bottom: 14px; }
  .inspector-title { font-family: var(--font-serif); font-size: 26px; font-weight: 400; margin: 0; line-height: 1.15; }
  .tabs { display: flex; gap: 6px; margin-bottom: 12px; border-bottom: 1px solid var(--hairline); padding-bottom: 10px; }
  .tab { font-family: var(--font-mono); font-size: 11px; padding: 5px 10px; border-radius: 6px; background: transparent; border: 1px solid transparent; color: var(--ink-muted); cursor: pointer; }
  .tab.active { background: var(--surface-2); border-color: var(--hairline-strong); color: var(--ink); }
  .prose-box {
    background: #10100f; border: 1px solid var(--hairline); border-radius: 10px;
    padding: 22px 26px; font-size: 15px; line-height: 1.78; color: var(--ink);
    max-height: 620px; overflow: auto;
  }
  .prose-box h3 { font-family: var(--font-mono); font-size: 10.5px; letter-spacing: 0.14em; text-transform: uppercase; color: var(--ink-muted); margin: 20px 0 8px; padding-bottom: 5px; border-bottom: 1px solid var(--hairline); }
  .prose-box h3:first-child { margin-top: 0; }
  .prose-box p { margin: 0 0 12px; }
  .prose-box p:last-child { margin-bottom: 0; }
  .prose-box ul, .prose-box ol { margin: 6px 0 14px 20px; padding: 0; }
  .prose-box li { margin-bottom: 6px; }
  .prose-box blockquote { margin: 10px 0 14px; padding: 10px 14px; border-left: 3px solid var(--hairline-strong); background: rgba(241,238,231,0.03); border-radius: 0 8px 8px 0; color: var(--ink-dim); }
  .prose-box code { font-family: var(--font-mono); font-size: 12.5px; background: rgba(241,238,231,0.08); padding: 2px 6px; border-radius: 5px; color: #f6e7c1; }
  .wikilink { font-family: var(--font-mono); font-size: 12px; color: var(--cobalt); background: var(--cobalt-bg); padding: 1px 6px; border-radius: 5px; text-decoration: none; cursor: pointer; }
  .wikilink:hover { text-decoration: underline; }
  .code-box {
    background: #0c0c0b; border: 1px solid var(--hairline); border-radius: 10px;
    padding: 14px 16px; font-family: var(--font-mono); font-size: 12px; line-height: 1.55;
    color: #e2dfd7; overflow: auto; max-height: 360px; white-space: pre-wrap; margin: 0;
  }

  /* Eval Scorecard Grid */
  .eval-grid { display: grid; grid-template-columns: minmax(0, 1.1fr) minmax(0, 1fr) minmax(0, 1fr); gap: 18px; }
  table.scorecard { width: 100%; border-collapse: collapse; font-size: 12px; }
  table.scorecard th { font-family: var(--font-mono); font-size: 10px; letter-spacing: 0.08em; text-transform: uppercase; color: var(--ink-muted); text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--hairline); }
  table.scorecard td { padding: 8px; border-bottom: 1px solid var(--hairline); font-family: var(--font-mono); font-size: 11.5px; }
  table.scorecard tr:last-child td { border-bottom: none; }

  /* Bottom 3-Column Instrument Deck */
  .deck { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 18px; }
  .feed-item {
    padding: 10px 12px; border: 1px solid var(--hairline); border-radius: 8px;
    background: var(--surface-2); margin-bottom: 8px; font-size: 12.5px; line-height: 1.45;
  }
  .feed-item:last-child { margin-bottom: 0; }
  .mono { font-family: var(--font-mono); }
  .muted { color: var(--ink-muted); font-size: 12px; }
  .row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .between { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
  .toast {
    position: fixed; bottom: 20px; right: 24px; z-index: 50;
    background: var(--ink); color: #141413; font-family: var(--font-mono); font-size: 12px;
    padding: 10px 14px; border-radius: 8px; display: none; box-shadow: 0 12px 30px rgba(0,0,0,0.45);
  }
  .clickable { cursor: pointer; transition: border-color .15s ease, background .15s ease; }
  .clickable:hover { border-color: var(--hairline-strong); background: var(--surface-3); }
  .modal-backdrop {
    position: fixed; inset: 0; z-index: 60; background: rgba(10, 10, 9, 0.72);
    backdrop-filter: blur(6px); display: none; align-items: center; justify-content: center; padding: 24px;
  }
  .modal-backdrop.open { display: flex; }
  .modal {
    width: min(780px, 100%); max-height: 86vh; overflow: auto;
    background: var(--surface); border: 1px solid var(--hairline-strong); border-radius: 14px;
    box-shadow: 0 24px 60px rgba(0,0,0,0.6);
  }
  .modal-head { padding: 16px 20px; border-bottom: 1px solid var(--hairline); display: flex; justify-content: space-between; align-items: center; gap: 12px; }
  .modal-title { font-family: var(--font-serif); font-size: 24px; margin: 0; font-weight: 400; }
  .modal-body { padding: 18px 20px; display: flex; flex-direction: column; gap: 12px; }
  .explain-box { background: var(--surface-2); border: 1px solid var(--hairline); border-radius: 9px; padding: 12px 14px; font-size: 13px; line-height: 1.55; color: var(--ink-dim); }
  .h2-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; }
  .h2-card {
    background: var(--surface-2); border: 1px solid var(--hairline); border-radius: 10px;
    padding: 11px 13px; cursor: pointer; transition: border-color .15s, background .15s;
    display: flex; flex-direction: column; gap: 5px; text-align: left;
  }
  .h2-card:hover { border-color: var(--hairline-strong); background: var(--surface-3); }
  .h2-card.override { border-color: rgba(251, 191, 36, 0.55); }
  .crumb-bar { display: inline-flex; align-items: center; gap: 6px; margin-left: 8px; flex-wrap: wrap; }
  .crumb-btn {
    font-family: var(--font-mono); font-size: 11px; padding: 4px 10px; border-radius: 999px;
    border: 1px solid var(--hairline); background: transparent; color: var(--ink-muted); cursor: pointer;
  }
  .crumb-btn:hover { color: var(--ink); border-color: var(--hairline-strong); }
  .crumb-btn.active { background: var(--surface-2); border-color: var(--hairline-strong); color: var(--ink); font-weight: 600; }
  .crumb-sep { color: var(--ink-muted); font-family: var(--font-mono); font-size: 11px; }
  .layer-box { background: var(--surface-2); border: 1px solid var(--hairline); border-radius: 10px; overflow: hidden; }
  .layer-head { padding: 9px 13px; border-bottom: 1px solid var(--hairline); display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
  [data-tip] { position: relative; }
  [data-tip]:hover::after {
    content: attr(data-tip);
    position: absolute; top: calc(100% + 8px); right: 0; z-index: 60;
    width: 260px; padding: 8px 10px; border-radius: 8px;
    background: #111110; border: 1px solid var(--hairline-strong);
    color: var(--ink); font-family: var(--font-sans); font-size: 11.5px; font-weight: 400;
    line-height: 1.45; white-space: normal; text-align: left; pointer-events: none;
    box-shadow: 0 10px 28px rgba(0,0,0,0.55);
  }

  @media (max-width: 1120px) {
    .workbench, .two-col, .agent-cards { grid-template-columns: 1fr; }
    .h2-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .council-grid { grid-template-columns: 1fr; }
    .eval-grid { grid-template-columns: 1fr; }
    .deck { grid-template-columns: 1fr; }
    .kpi-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  }
</style>
</head>
<body>
<header class="topbar">
  <div class="brand">
    <span class="brand-mark">MATHDESK</span>
    <h1 id="title">Live Research Workbench</h1>
    <nav class="crumb-bar" id="scope-breadcrumb" aria-label="Scope Hierarchy"></nav>
  </div>
  <div class="topbar-right">
    <button class="btn btn-sm" id="btn-zoom-hub" onclick="openGlobalHub()" data-tip="Zoom out to the L0 Global Hub to switch projects (Research / LeftToSolve) and inspect cross-project distilled Harness² rules.">↑ Global Hub (L0)</button>
    <span class="pill" id="mode-pill">mode: research</span>
    <span class="pill" id="harness">harness v0.1.0</span>
    <span class="pill"><span class="live-dot"></span> live SSE</span>
    <button class="btn btn-sm" id="btn-lts-pull" style="display:none" onclick="pullLtsProblem()" data-tip="Pull the next open problem lease from lefttosolve.com, import upstream failures, and queue translation + Lean proof tasks.">+ Pull LTS</button>
    <button class="btn btn-sm" onclick="distillHierarchy()" data-tip="Distill Learnings: Decomposes recurring problem-local dead ends upward into Domain Playbooks, global best_skill.md, and new ASSERT regression evals.">Distill Learnings</button>
    <button class="btn btn-sm" onclick="runEvals()" data-tip="Run Evals: Executes the living ASSERT pytest regression suite to verify all harness guardrails and learned invariants still pass.">Run Evals</button>
    <button class="btn btn-sm" onclick="scanEvolve()" data-tip="Scan Evolve: Scans the Failure Wiki for recurring dead-end patterns and proposes new reusable skill modules & eval-gated harness patches for your review.">Scan Evolve</button>
    <button class="btn btn-primary btn-sm" onclick="compileProof()" data-tip="Compile Proof: Topologically orders verified Obsidian claims and compiles manuscript/Proof-Draft.md and Proof-Draft.tex.">Compile Proof</button>
  </div>
</header>

<nav class="nav-tabs" id="project-nav-tabs" role="tablist">
  <button class="nav-tab active" id="nav-proof" onclick="switchView('proof')">Proof & DAG <span class="tab-badge" id="tb-claims">0</span></button>
  <button class="nav-tab" id="nav-roster" onclick="switchView('roster')">Roster & Queue <span class="tab-badge" id="tb-roster">0</span></button>
  <button class="nav-tab" id="nav-council" onclick="switchView('council')">Research Council <span class="tab-badge" id="tb-council">0</span></button>
  <button class="nav-tab" id="nav-agents" onclick="switchView('agents')">Learned Roles & Intents <span class="tab-badge" id="tb-takeovers">0</span></button>
  <button class="nav-tab" id="nav-evals" onclick="switchView('evals')">Harness² & Evals <span class="tab-badge" id="tb-evals">—</span></button>
  <button class="nav-tab" id="nav-trace" onclick="switchView('trace')">Trace & Analytics <span class="tab-badge" id="tb-trace">0</span></button>
</nav>

<main class="wrap">
  <section class="kpi-strip" id="kpis"></section>

  <!-- VIEW 0: L0 GLOBAL HUB -->
  <div class="view-section" id="view-hub">
    <section class="kpi-strip" id="hub-kpis"></section>

    <section class="panel">
      <div class="panel-head">
        <div class="row">
          <h2 class="panel-title">Registered Projects · Dive Into Any Workbench (L1)</h2>
          <span class="pill">~/.mathdesk/projects.json</span>
        </div>
        <span class="muted mono" id="hub-proj-count">0 projects</span>
      </div>
      <div class="panel-body">
        <div class="agent-cards" id="hub-projects-grid"></div>
      </div>
    </section>

    <section class="panel">
      <div class="panel-head">
        <div class="row">
          <h2 class="panel-title">L0 · Global Persistent Improvement Harness (Cross-Project)</h2>
          <span class="pill" id="hub-h2-pill">8 components</span>
        </div>
        <span class="muted mono">~/.mathdesk/harness2/</span>
      </div>
      <div class="panel-body">
        <div class="muted" style="margin-bottom:10px">Universal distilled behaviors, guardrails, skills, and helper scripts inherited across all Research and LeftToSolve projects. Click any component to inspect.</div>
        <div class="h2-grid" id="hub-h2-grid"></div>
      </div>
    </section>

    <section class="panel">
      <div class="panel-head">
        <h2 class="panel-title">Cross-Project Domain Playbooks</h2>
        <span class="muted mono">~/.mathdesk/domains/</span>
      </div>
      <div class="panel-body" id="hub-domains-list"></div>
    </section>
  </div>

  <!-- VIEW L2: TASK / CLAIM HARNESS² -->
  <div class="view-section" id="view-task-h2">
    <section class="panel">
      <div class="panel-head">
        <div class="row">
          <h2 class="panel-title" id="task-h2-title">L2 · Task Harness²</h2>
          <span class="pill" id="task-h2-pill">claim</span>
        </div>
        <div class="row">
          <button class="btn btn-sm btn-emerald" onclick="reflectCurrentTaskH2()">Reflect Task → Project (L2 → L1)</button>
          <button class="btn btn-sm" onclick="closeTaskH2()">↑ Back to Proof & DAG</button>
        </div>
      </div>
      <div class="panel-body">
        <div class="muted" style="margin-bottom:10px">Amber-bordered cards contain task-local edits probed on this claim. Click any card to inspect all 3 layers (<code>L0 Global → L1 Project → L2 Task</code>).</div>
        <div class="h2-grid" id="task-h2-grid" style="margin-bottom:14px"></div>
        <div class="muted mono" style="margin-bottom:8px;text-transform:uppercase;font-size:10px;letter-spacing:.1em">Task-Level Propose → Probe → Compose Recursion Log</div>
        <div id="task-h2-steps"></div>
      </div>
    </section>
  </div>

  <!-- VIEW 1: PROOF & DAG -->
  <div class="view-section active" id="view-proof">
    <section class="workbench">
      <div class="panel">
        <div class="panel-head">
          <h2 class="panel-title">Programme Proof Structure (Topological Layers)</h2>
          <div class="row">
            <button class="btn btn-sm" id="dag-mode-btn" onclick="toggleDagMode()">Mermaid View</button>
            <span class="muted mono" id="claim-count">0 claims</span>
          </div>
        </div>
        <div class="panel-body">
          <div class="row" id="track-filter-bar" style="margin-bottom:10px"></div>
          <div class="graph-frame" id="graph-svg-wrap">
            <div class="graph-viewport" id="graph-viewport">
              <div class="graph-controls">
                <button onclick="dagZoom(0.82)" title="Zoom out">−</button>
                <button id="dag-zoom-label" onclick="dagReset()" title="Reset zoom">100%</button>
                <button onclick="dagZoom(1.22)" title="Zoom in">+</button>
                <button onclick="dagReset()" title="Fit to view">Fit</button>
                <button id="dag-expand-btn" onclick="toggleDagExpand()" title="Expand fullscreen">⤢</button>
              </div>
              <svg id="graph" viewBox="0 0 780 420" preserveAspectRatio="xMidYMid meet"></svg>
            </div>
            <div class="legend">
              <span class="legend-item"><span class="legend-swatch" style="background:var(--emerald)"></span>Signed Off / Gate 2</span>
              <span class="legend-item"><span class="legend-swatch" style="background:var(--amber)"></span>Gate 1 (Needs Review)</span>
              <span class="legend-item"><span class="legend-swatch" style="background:var(--cobalt)"></span>In Progress</span>
              <span class="legend-item"><span class="legend-swatch" style="background:var(--coral)"></span>Stale</span>
              <span class="legend-item"><span class="legend-swatch" style="background:var(--ink-muted)"></span>Open Frontier</span>
            </div>
          </div>
          <pre class="code-box" id="graph-mermaid-wrap" style="display:none"></pre>
          <div class="claims-list" id="claims"></div>
        </div>
      </div>

      <div class="panel">
        <div class="panel-head">
          <h2 class="panel-title">Dual Proof Inspector · Obsidian + Lean 4</h2>
          <span class="muted mono" id="inspector-meta">select a claim</span>
        </div>
        <div class="panel-body" id="claim-detail">
          <div class="muted">Select any node in the proof graph or claims list to inspect its human-readable proof, auto-synced Lean 4 declaration, and Gate 3 sign-off status.</div>
        </div>
      </div>
    </section>
  </div>

  <!-- VIEW 1B: CONNECTED ROSTER -->
  <div class="view-section" id="view-roster">
    <section class="panel">
      <div class="panel-head">
        <div class="row">
          <h2 class="panel-title">Connected Agents by Role (Persisted in Desk SQLite)</h2>
          <span class="pill">Survives session restarts & MCP reconnects</span>
        </div>
        <button class="btn btn-sm" onclick="openRoleGuide()">? Role Guide</button>
      </div>
      <div class="panel-body">
        <div class="agent-cards" id="role-lanes"></div>
      </div>
    </section>

    <section class="panel">
      <div class="panel-head">
        <div class="row">
          <h2 class="panel-title">Task Queue & Active Assignments (Strategists, Reviews, Authors, Takeovers)</h2>
          <div class="row" id="task-filter-bar">
            <button class="tab active" id="tf-all" onclick="setTaskFilter('all')">All</button>
            <button class="tab" id="tf-open" onclick="setTaskFilter('open')">Open</button>
            <button class="tab" id="tf-leased" onclick="setTaskFilter('leased')">In Flight</button>
            <button class="tab" id="tf-strategist" onclick="setTaskFilter('strategist')">Strategists</button>
            <button class="tab" id="tf-reviewer" onclick="setTaskFilter('reviewer')">Reviews</button>
          </div>
        </div>
      </div>
      <div class="panel-body">
        <div class="chat-compose" style="margin-bottom:14px">
          <select id="new-task-role" aria-label="Task role">
            <option value="strategist">strategist</option>
            <option value="author">author</option>
            <option value="reviewer">reviewer</option>
            <option value="explorer">explorer</option>
            <option value="proof_writer">proof_writer</option>
          </select>
          <input id="new-task-claim" type="text" placeholder="Claim ID (e.g. C06)" style="max-width:130px;flex:0" />
          <input id="new-task-title" type="text" placeholder="Queue a new task or strategist assignment..." onkeydown="if(event.key==='Enter') createNewTask()" />
          <button class="btn btn-primary" onclick="createNewTask()">+ Queue Task</button>
        </div>
        <div id="task-queue-table"></div>
      </div>
    </section>

    <section class="panel">
      <div class="panel-head">
        <h2 class="panel-title">Connected Agent Sessions · Live Role Assignment</h2>
        <span class="muted mono">change pinned role live</span>
      </div>
      <div class="panel-body" id="roster-table"></div>
    </section>
  </div>

  <!-- VIEW 2: RESEARCH COUNCIL -->
  <div class="view-section" id="view-council">
    <section class="panel">
      <div class="panel-head">
        <div class="row">
          <h2 class="panel-title">High-Level Research Council & Strategy Direction</h2>
          <span class="pill">Chat across Claude · GPT · Gemini</span>
        </div>
        <div class="row">
          <button class="btn btn-primary btn-sm" onclick="queueStrategist()">+ Queue Strategist</button>
          <button class="btn btn-sm" onclick="copyCouncilPrompt()">Copy Pro-Agent Prompt</button>
        </div>
      </div>
      <div class="panel-body">
        <div class="council-grid">
          <div>
            <div class="muted mono" style="margin-bottom:8px;text-transform:uppercase;font-size:10px;letter-spacing:.1em">Broad Cross-Agent Thread (Synced to Obsidian _Council.md)</div>
            <div class="chat-stream" id="council-chat" style="max-height:440px"></div>
            <div class="chat-compose" style="flex-direction:column;gap:10px">
              <textarea id="council-input" rows="4" placeholder="Write a high-level strategic prompt, math question, or proof direction for your connected agents... (Cmd/Ctrl + Enter to send)" onkeydown="if((event.metaKey||event.ctrlKey)&&event.key==='Enter') sendCouncil()"></textarea>
              <div class="between">
                <select id="council-target" aria-label="Target models">
                  <option value="all">@all (Claude + GPT + Gemini)</option>
                  <option value="claude">@claude</option>
                  <option value="gpt">@gpt</option>
                  <option value="gemini">@gemini</option>
                </select>
                <button class="btn btn-primary" onclick="sendCouncil()">Send to Council</button>
              </div>
            </div>
          </div>
          <div>
            <div class="muted mono" style="margin-bottom:8px;text-transform:uppercase;font-size:10px;letter-spacing:.1em">Anti-Meandering & Drift Watchdog</div>
            <div id="meandering-alerts" style="margin-bottom:14px"></div>
            <div class="muted mono" style="margin-bottom:8px;text-transform:uppercase;font-size:10px;letter-spacing:.1em">Strategist Proposals (Decompositions & Pivots)</div>
            <div id="strategy-proposals"></div>
          </div>
        </div>
      </div>
    </section>
  </div>

  <!-- VIEW 3: AGENTS & LEARNED ROLES -->
  <div class="view-section" id="view-agents">
    <section class="agent-cards" id="agent-overview"></section>

    <section class="two-col">
      <div class="panel">
        <div class="panel-head">
          <h2 class="panel-title">Learned Model × Role Affinity (UCB1 Bandit)</h2>
          <div class="row">
            <button class="btn btn-sm" onclick="openRoleGuide()">? Role Guide</button>
            <span class="muted mono">auto-evolves from outcomes</span>
          </div>
        </div>
        <div class="panel-body" id="role-affinity-matrix"></div>
      </div>

      <div class="panel">
        <div class="panel-head">
          <h2 class="panel-title">Live Swarm Intent Broadcasts (Agensh 1.5)</h2>
          <span class="muted mono">anti-duplication</span>
        </div>
        <div class="panel-body" id="active-intents-panel"></div>
      </div>
    </section>

    <section class="two-col">
      <div class="panel">
        <div class="panel-head"><h2 class="panel-title">Active Leases & Cross-Model Gate 2 Scorecard</h2></div>
        <div class="panel-body">
          <div id="leases" style="margin-bottom:14px"></div>
          <div id="model-scorecard"></div>
        </div>
      </div>
      <div class="panel">
        <div class="panel-head"><h2 class="panel-title">Recent AgentRx Execution Traces</h2></div>
        <div class="panel-body"><div id="traces"></div></div>
      </div>
    </section>
  </div>

  <!-- VIEW 4: HARNESS² & EVALS -->
  <div class="view-section" id="view-evals">
    <section class="panel">
      <div class="panel-head">
        <div class="row">
          <h2 class="panel-title">Harness² · Persistent 8-Component Improvement Harness</h2>
          <span class="pill" id="h2-summary-pill">8 components · 0 steps</span>
        </div>
        <div class="row">
          <button class="btn btn-sm btn-emerald" onclick="reflectHarness2()" data-tip="Reflect Task → Project: Promotes probed & composed task-local Harness² edits (L2) into this project's persistent .mathdesk/harness2/ (L1), gated by ASSERT evals.">Reflect Task → Project</button>
          <button class="btn btn-sm" onclick="promoteHarness2Global()" data-tip="Distill Project → Global: Promotes persisted project Harness² edits (L1) up into ~/.mathdesk/harness2/ (L0) so every other project inherits them.">Distill Project → Global (L0)</button>
        </div>
      </div>
      <div class="panel-body">
        <div class="muted" style="margin-bottom:10px">Two-level recursive harnessing (Google Research): agents adapt task-local copies via <code>Propose → Probe → Compose</code> and promote proven edits into the persistent <code>.mathdesk/harness2/</code> via <code>Reflect</code> (gated by ASSERT evals). Click any component to inspect.</div>
        <div class="h2-grid" id="h2-components-grid" style="margin-bottom:14px"></div>
        <div class="muted mono" style="margin-bottom:8px;text-transform:uppercase;font-size:10px;letter-spacing:.1em">Task-Level Propose → Probe → Compose Recursion Log</div>
        <div id="h2-steps-list"></div>
      </div>
    </section>

    <section class="panel">
      <div class="panel-head">
        <div class="row">
          <h2 class="panel-title">Overall Living Evals (ASSERT Regression Suite)</h2>
          <span class="pill" id="eval-summary-pill">no runs yet</span>
        </div>
        <button class="btn btn-sm btn-primary" onclick="runEvals()">Run Eval Suite Now</button>
      </div>
      <div class="panel-body">
        <div class="two-col">
          <div>
            <div class="muted mono" style="margin-bottom:8px;text-transform:uppercase;font-size:10px;letter-spacing:.1em">Recent Eval Runs</div>
            <div id="eval-runs"></div>
          </div>
          <div>
            <div class="muted mono" style="margin-bottom:8px;text-transform:uppercase;font-size:10px;letter-spacing:.1em">Active & Candidate Evals (Click to Inspect)</div>
            <div id="eval-files"></div>
          </div>
        </div>
      </div>
    </section>

    <section class="two-col">
      <div class="panel">
        <div class="panel-head">
          <h2 class="panel-title">SkillOpt (best_skill.md) & Role Skills</h2>
          <button class="btn btn-sm" onclick="reflectSkill()">Reflect Skill</button>
        </div>
        <div class="panel-body">
          <div class="muted" style="margin-bottom:8px">Click any SkillOpt version or learned module patch to inspect its unified diff and full markdown before promoting.</div>
          <div id="skillopt-panel" style="margin-bottom:14px"></div>
          <div class="muted mono" style="margin:10px 0 8px;text-transform:uppercase;font-size:10px;letter-spacing:.1em">Learned Skill Modules</div>
          <div id="patches"></div>
        </div>
      </div>

      <div class="panel">
        <div class="panel-head"><h2 class="panel-title">Failure Wiki & 2-Tier Hierarchical Distillation</h2></div>
        <div class="panel-body">
          <div class="muted mono" style="margin-bottom:8px;text-transform:uppercase;font-size:10px;letter-spacing:.1em">Problem → Domain → Global Distilled Behaviors</div>
          <div id="hierarchy-panel" style="margin-bottom:14px"></div>
          <div id="patterns" class="row" style="margin-bottom:12px"></div>
          <div id="failures"></div>
        </div>
      </div>
    </section>
  </div>

  <!-- VIEW 5: TRACE & ANALYTICS -->
  <div class="view-section" id="view-trace">
    <section class="panel">
      <div class="panel-head">
        <div class="row">
          <h2 class="panel-title">Swarm Fan-Out / Fan-In Replay Timeline</h2>
          <span class="pill" id="timeline-span-pill">loading...</span>
          <div class="row" style="gap:4px">
            <button class="tab active" id="tl-mode-subagent" onclick="setTimelineMode('subagent')">By Subagent</button>
            <button class="tab" id="tl-mode-role" onclick="setTimelineMode('role')">By Role</button>
            <button class="tab" id="tl-mode-family" onclick="setTimelineMode('family')">3-Family</button>
            <button class="tab active" id="tl-scale-seq" onclick="setTimelineScale('seq')" title="Evenly space events so burst subagents never overlap">Spread</button>
            <button class="tab" id="tl-scale-time" onclick="setTimelineScale('time')" title="Position by wall-clock timestamp">Time</button>
            <button class="btn btn-sm" id="tl-expand-btn" onclick="toggleTimelineExpand()" title="Expand timeline fullscreen">⤢</button>
          </div>
        </div>
        <div class="legend" style="margin:0">
          <span class="legend-item"><span class="legend-swatch" style="background:var(--emerald)"></span>Author</span>
          <span class="legend-item"><span class="legend-swatch" style="background:var(--cobalt)"></span>Reviewer</span>
          <span class="legend-item"><span class="legend-swatch" style="background:var(--amber)"></span>Explorer</span>
          <span class="legend-item"><span class="legend-swatch" style="background:var(--violet)"></span>Strategist</span>
          <span class="legend-item"><span class="legend-swatch" style="background:var(--coral)"></span>Policy</span>
        </div>
      </div>
      <div class="panel-body">
        <div class="graph-frame" id="timeline-frame" style="padding:10px;max-height:540px;overflow:auto">
          <svg id="svg-timeline" viewBox="0 0 1120 220" preserveAspectRatio="xMinYMin meet" style="display:block"></svg>
        </div>
      </div>
    </section>

    <section class="two-col">
      <div class="panel">
        <div class="panel-head">
          <h2 class="panel-title">Cross-Model Review & Handoff Triad</h2>
          <span class="muted mono">author → Gate 2 reviewer</span>
        </div>
        <div class="panel-body">
          <svg id="svg-triad" viewBox="0 0 540 270" preserveAspectRatio="xMidYMid meet" style="width:100%;height:260px;background:#0c0c0b;border:1px solid var(--hairline);border-radius:9px;display:block"></svg>
        </div>
      </div>

      <div class="panel">
        <div class="panel-head">
          <h2 class="panel-title">Breakthroughs vs. Dead Ends Trajectory</h2>
          <span class="muted mono">cumulative Gate 2 passes vs failures</span>
        </div>
        <div class="panel-body">
          <svg id="svg-trajectory" viewBox="0 0 540 270" preserveAspectRatio="xMidYMid meet" style="width:100%;height:260px;background:#0c0c0b;border:1px solid var(--hairline);border-radius:9px;display:block"></svg>
        </div>
      </div>
    </section>

    <section class="panel">
      <div class="panel-head">
        <h2 class="panel-title">AgentRx Tool-Use & Guardrail Telemetry Breakdown</h2>
        <span class="muted mono" id="trace-events-total">0 events</span>
      </div>
      <div class="panel-body" id="tool-breakdown"></div>
    </section>
  </div>
</main>

<div class="toast" id="toast"></div>

<div class="modal-backdrop" id="modal-backdrop" onclick="if(event.target===this) closeModal()">
  <div class="modal" role="dialog" aria-modal="true">
    <div class="modal-head">
      <div>
        <div class="mono muted" id="modal-kicker" style="font-size:10px;text-transform:uppercase;letter-spacing:.12em">INSPECTOR</div>
        <h3 class="modal-title" id="modal-title">Details</h3>
      </div>
      <div class="row">
        <span id="modal-action"></span>
        <button class="btn btn-sm" onclick="closeModal()">Close ✕</button>
      </div>
    </div>
    <div class="modal-body" id="modal-body"></div>
  </div>
</div>

<script>
let selectedClaimId = null;
let inspectorTab = 'prose';
let latestClaimData = null;
let dagMode = 'svg';
let showDagCanvas = null; // null = auto (true for research, false for lefttosolve)
let ltsStatusFilter = 'ALL';
let activeView = 'proof';
let scopeLevel = 'project'; // 'hub' | 'project' | 'task'
let initialScopeApplied = false;
let activeTaskH2ClaimId = null;
let activeProjectName = 'Live Research Workbench';
let taskFilter = 'all';
let trackFilter = 'ALL';
let latestState = null;

// Persistent pan/zoom state across SSE refreshes
let dagScale = 1.0;
let dagPanX = 0;
let dagPanY = 0;
let dagDragging = false;
let dagMoved = false;
let dagStartX = 0, dagStartY = 0;

function applyDagTransform() {
  const g = document.getElementById('dag-camera');
  if (g) g.setAttribute('transform', `translate(${dagPanX.toFixed(1)}, ${dagPanY.toFixed(1)}) scale(${dagScale.toFixed(3)})`);
  const lbl = document.getElementById('dag-zoom-label');
  if (lbl) lbl.textContent = Math.round(dagScale * 100) + '%';
}

function dagZoom(factor) {
  dagScale = Math.max(0.4, Math.min(3.0, dagScale * factor));
  applyDagTransform();
}

function dagReset() {
  dagScale = 1.0; dagPanX = 0; dagPanY = 0;
  applyDagTransform();
}

function toggleDagExpand() {
  const wrap = document.getElementById('graph-svg-wrap');
  const exp = wrap.classList.toggle('expanded');
  document.getElementById('dag-expand-btn').textContent = exp ? '✕' : '⤢';
}

function setTrackFilter(t) {
  trackFilter = t;
  dagReset();
  if (latestState) renderProofView(latestState);
}

function setTaskFilter(f) {
  taskFilter = f;
  ['all', 'open', 'leased', 'strategist', 'reviewer'].forEach(k => {
    const el = document.getElementById('tf-' + k);
    if (el) el.classList.toggle('active', k === f);
  });
  if (latestState) renderTaskQueue(latestState);
}

function renderBreadcrumb() {
  const el = document.getElementById('scope-breadcrumb');
  if (!el) return;
  let html = `<button class="crumb-btn ${scopeLevel === 'hub' ? 'active' : ''}" onclick="openGlobalHub()">L0 · Global Hub</button>`;
  html += `<span class="crumb-sep">/</span>`;
  html += `<button class="crumb-btn ${scopeLevel === 'project' ? 'active' : ''}" onclick="returnToProject()">L1 · ${esc(activeProjectName)}</button>`;
  if (scopeLevel === 'task' && activeTaskH2ClaimId) {
    html += `<span class="crumb-sep">/</span>`;
    html += `<span class="crumb-btn active" style="border-color:rgba(251,191,36,0.55);color:var(--amber)">L2 · ${esc(activeTaskH2ClaimId)}</span>`;
  }
  el.innerHTML = html;
  const zoomBtn = document.getElementById('btn-zoom-hub');
  if (zoomBtn) zoomBtn.style.display = scopeLevel === 'hub' ? 'none' : 'inline-flex';
}

function setScopeLevel(lvl) {
  scopeLevel = lvl;
  const nav = document.getElementById('project-nav-tabs');
  const kpis = document.getElementById('kpis');
  const isProj = lvl === 'project';
  if (nav) nav.style.display = isProj ? 'flex' : 'none';
  if (kpis) kpis.style.display = isProj ? 'grid' : 'none';
  ['hub', 'task-h2', 'proof', 'roster', 'council', 'agents', 'evals', 'trace'].forEach(k => {
    const viewEl = document.getElementById('view-' + k);
    if (!viewEl) return;
    if (lvl === 'hub') viewEl.classList.toggle('active', k === 'hub');
    else if (lvl === 'task') viewEl.classList.toggle('active', k === 'task-h2');
    else viewEl.classList.toggle('active', k === activeView);
  });
  renderBreadcrumb();
}

async function openGlobalHub() {
  setScopeLevel('hub');
  const res = await fetch('/api/hub');
  if (!res.ok) return;
  const h = await res.json();
  const projs = h.projects || [];
  const gh = h.global_harness || { components: [] };
  const doms = h.domains || [];
  document.getElementById('hub-proj-count').textContent = `${projs.length} project(s)`;
  document.getElementById('hub-h2-pill').textContent = `${(gh.components || []).length} global components`;
  document.getElementById('hub-kpis').innerHTML = `
    <div class="kpi"><div><div class="kpi-label">Registered Projects</div><div class="kpi-val">${projs.length}</div></div><div class="kpi-sub">Research & LTS</div></div>
    <div class="kpi"><div><div class="kpi-label">L0 Global Harness²</div><div class="kpi-val">${(gh.components || []).length}</div></div><div class="kpi-sub">~/.mathdesk/harness2</div></div>
    <div class="kpi"><div><div class="kpi-label">Domain Playbooks</div><div class="kpi-val">${doms.length}</div></div><div class="kpi-sub">cross-project</div></div>
    <div class="kpi"><div><div class="kpi-label">Active Workspace</div><div class="kpi-val" style="font-size:20px">${esc(h.active_project_slug || '—')}</div></div><div class="kpi-sub">live SSE</div></div>
  `;
  document.getElementById('hub-projects-grid').innerHTML = projs.map(p => `
    <div class="agent-card" style="display:flex;flex-direction:column;justify-content:space-between;gap:12px">
      <div>
        <div class="between" style="margin-bottom:6px">
          <strong style="font-size:15px">${esc(p.name)}</strong>
          <span class="badge ${p.mode === 'lefttosolve' ? 'st-gate1_pass' : 'st-in_progress'}">${esc(p.mode)}</span>
        </div>
        <div class="muted mono" style="font-size:10.5px;margin-bottom:8px">${esc(p.repo_root)}</div>
        <div class="row" style="gap:6px">
          ${p.mode === 'lefttosolve' && p.lts_counts
            ? `<span class="pill" style="color:var(--emerald)">${p.lts_counts.submitted} submitted</span><span class="pill">${p.lts_counts.active + p.lts_counts.escalated} active</span><span class="pill">${p.lts_counts.released} released</span>`
            : `<span class="pill">${p.claims_verified}/${p.claims_total} verified</span><span class="pill">${p.open_tasks} open tasks</span><span class="pill">evals ${esc(p.latest_eval)}</span>`}
        </div>
      </div>
      <button class="btn btn-primary btn-sm" style="width:100%" onclick="selectHubProject('${esc(p.slug)}')">Open Project Workbench (L1) →</button>
    </div>
  `).join('') || '<div class="muted">No projects registered yet. Run <code>mathdesk init</code> to register a project.</div>';

  document.getElementById('hub-h2-grid').innerHTML = (gh.components || []).map(c => `
    <button class="h2-card" onclick="inspectH2Component('${esc(c.name)}', true)">
      <div class="between">
        <strong class="mono" style="font-size:12px;color:var(--ink)">${esc(c.name)}</strong>
        <span class="muted mono" style="font-size:10px">L0 · ${c.lines}L</span>
      </div>
      <div class="muted" style="font-size:11.5px;line-height:1.35">${esc(c.description)}</div>
    </button>
  `).join('');

  document.getElementById('hub-domains-list').innerHTML = doms.map(d => `
    <div class="feed-item">
      <div class="between"><strong class="mono">${esc(d.name)}</strong><span class="muted mono">${d.lines} lines</span></div>
      <div class="muted" style="margin-top:4px">${esc(d.preview || 'Cross-project domain playbook.')}</div>
    </div>
  `).join('') || '<div class="muted">No cross-project domain playbooks distilled yet in <code>~/.mathdesk/domains/</code>.</div>';
}

async function selectHubProject(slug) {
  const res = await fetch('/api/hub/select', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({slug})
  });
  if (res.ok) {
    selectedClaimId = null;
    latestClaimData = null;
    showDagCanvas = null;
    ltsStatusFilter = 'ALL';
    trackFilter = 'ALL';
    activeView = 'proof';
    document.getElementById('inspector-meta').textContent = 'select a claim';
    document.getElementById('claim-detail').innerHTML = '<div class="muted">Loading project claims...</div>';
    setScopeLevel('project');
    switchView('proof');
    await refresh();
    if (latestState && latestState.claims && latestState.claims.length) {
      await selectClaim(latestState.claims[0].id);
    } else {
      document.getElementById('claim-detail').innerHTML = '<div class="muted">No claims or problems in this project yet.</div>';
    }
    toast(`Switched workbench to ${slug}`);
  }
}

function returnToProject() {
  activeTaskH2ClaimId = null;
  setScopeLevel('project');
  switchView(activeView);
}

async function openTaskH2(claimId) {
  activeTaskH2ClaimId = claimId;
  setScopeLevel('task');
  const res = await fetch('/api/h2/task/' + encodeURIComponent(claimId));
  if (!res.ok) return;
  const d = await res.json();
  document.getElementById('task-h2-title').textContent = `L2 · Task Harness² (${d.claim_id})`;
  document.getElementById('task-h2-pill').textContent = d.initialized ? 'task-local active' : 'inheriting L1 project';
  document.getElementById('task-h2-grid').innerHTML = (d.components || []).map(c => `
    <button class="h2-card ${c.has_task_override ? 'override' : ''}" onclick="inspectH2Component('${esc(c.name)}', false, '${esc(d.claim_id)}')">
      <div class="between">
        <strong class="mono" style="font-size:12px;color:var(--ink)">${esc(c.name)}</strong>
        <span class="muted mono" style="font-size:10px">${c.has_task_override ? 'L2 override' : 'inherited'} · ${c.lines}L</span>
      </div>
      <div class="muted" style="font-size:11.5px;line-height:1.35">${esc(c.description)}</div>
    </button>
  `).join('');
  document.getElementById('task-h2-steps').innerHTML = (d.steps || []).map(st => `
    <div class="feed-item">
      <div class="between">
        <span class="mono" style="font-size:11.5px"><strong>${esc(st.id)}</strong> · <code>${esc(st.component)}</code> · ${esc(st.editor_model)}</span>
        <span class="badge st-${st.status === 'persisted' || st.status === 'composed' || st.status === 'global' ? 'signed_off' : (st.status === 'probed_discard' ? 'stale' : 'gate1_pass')}">${esc(st.status)}</span>
      </div>
      <div class="muted" style="margin-top:4px;font-size:12px">${esc(st.rationale)}</div>
      ${st.probe_result ? `<div class="muted mono" style="margin-top:3px;font-size:10.5px">probe: ${esc(st.probe_result)}</div>` : ''}
    </div>
  `).join('') || '<div class="muted">No task-level Propose → Probe → Compose steps recorded yet on this claim.</div>';
}

function closeTaskH2() {
  activeTaskH2ClaimId = null;
  setScopeLevel('project');
  switchView('proof');
}

async function reflectCurrentTaskH2() {
  if (!activeTaskH2ClaimId) return;
  const res = await fetch('/api/h2/reflect', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({claim_id: activeTaskH2ClaimId})
  });
  if (res.ok) {
    const d = await res.json();
    toast(`Reflected ${d.promoted_count} edit(s) from ${activeTaskH2ClaimId} → L1 Project (evals ${d.eval_summary})`);
    await openTaskH2(activeTaskH2ClaimId);
    await refresh();
  }
}

function switchView(v) {
  activeView = v;
  if (scopeLevel !== 'project') setScopeLevel('project');
  ['proof', 'roster', 'council', 'agents', 'evals', 'trace'].forEach(k => {
    document.getElementById('view-' + k).classList.toggle('active', k === v);
    document.getElementById('nav-' + k).classList.toggle('active', k === v);
  });
  if (v === 'trace') refreshAnalytics();
}

function toggleDagMode() {
  dagMode = dagMode === 'svg' ? 'mermaid' : 'svg';
  document.getElementById('graph-svg-wrap').style.display = dagMode === 'svg' ? 'block' : 'none';
  document.getElementById('graph-mermaid-wrap').style.display = dagMode === 'mermaid' ? 'block' : 'none';
  document.getElementById('dag-mode-btn').textContent = dagMode === 'svg' ? 'Mermaid View' : 'Layered SVG';
}

function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  setTimeout(() => { el.style.display = 'none'; }, 3000);
}

function esc(s) {
  return String(s || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}

function statusColor(s) {
  return {
    signed_off: '#34d399',
    gate2_pass: '#10b981',
    gate1_pass: '#fbbf24',
    in_progress: '#60a5fa',
    stale: '#f87171'
  }[s] || '#7d786d';
}

function computeTopoLayers(claims) {
  const byId = {};
  claims.forEach(c => { byId[c.id] = c; });
  const depth = {};
  function getDepth(id, seen = new Set()) {
    if (depth[id] !== undefined) return depth[id];
    if (seen.has(id) || !byId[id]) return 0;
    seen.add(id);
    const deps = (byId[id].depends_on || []).map(d => d.replace(/\\[\\[|\\]\\]/g,'').split('-')[0].trim()).filter(d => byId[d]);
    const dval = deps.length ? 1 + Math.max(...deps.map(d => getDepth(d, seen))) : 0;
    depth[id] = dval;
    return dval;
  }
  claims.forEach(c => getDepth(c.id));
  const layers = [];
  claims.forEach(c => {
    const l = depth[c.id] || 0;
    if (!layers[l]) layers[l] = [];
    layers[l].push(c);
  });
  return layers.filter(Boolean);
}

function renderGraph(claims, allClaims) {
  const svg = document.getElementById('graph');
  if (!claims.length) {
    svg.innerHTML = '<text x="24" y="110" fill="#7d786d" font-family="JetBrains Mono" font-size="13">No claims in this track.</text>';
    return;
  }

  // Group by track; put Baseline on top band if present alongside multiple tracks
  const trackOrder = [];
  const byTrack = {};
  claims.forEach(c => {
    const t = c.track || 'Main';
    if (!byTrack[t]) { byTrack[t] = []; trackOrder.push(t); }
    byTrack[t].push(c);
  });

  const hasBaseline = byTrack['Baseline'] && trackOrder.length > 1;
  const subTracks = hasBaseline ? trackOrder.filter(t => t !== 'Baseline') : trackOrder;
  const w = Math.max(780, subTracks.length * 255 + 40);
  const pos = {};
  let html = `
    <defs>
      <marker id="arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
        <path d="M 0 1 L 10 5 L 0 9 z" fill="rgba(241,238,231,0.42)" />
      </marker>
      <marker id="arrow-refute" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
        <path d="M 0 1 L 10 5 L 0 9 z" fill="#f87171" />
      </marker>
    </defs>
    <g id="dag-camera">
  `;

  const cardH = 66, rowGap = 28;
  let curY = 18;

  if (hasBaseline) {
    const baseClaims = byTrack['Baseline'];
    const bandH = cardH + 38;
    html += `<rect x="12" y="${curY}" width="${w - 24}" height="${bandH}" rx="10" fill="rgba(241,238,231,0.025)" stroke="rgba(241,238,231,0.10)" />`;
    html += `<text x="24" y="${curY + 18}" fill="#b5b0a4" font-family="JetBrains Mono" font-size="10" letter-spacing="1.2">BASELINE (SHARED FOUNDATIONS)</text>`;
    const bw = Math.min(260, (w - 60) / baseClaims.length);
    const startX = (w - (baseClaims.length * bw + (baseClaims.length - 1) * 18)) / 2;
    baseClaims.forEach((c, i) => {
      pos[c.id] = { x: startX + i * (bw + 18), y: curY + 28, w: bw, h: cardH };
    });
    curY += bandH + 22;
  }

  const colCount = Math.max(1, subTracks.length);
  const colGap = 14;
  const colW = (w - 24 - colGap * (colCount - 1)) / colCount;
  let maxColBottom = curY + 120;

  subTracks.forEach((tname, ci) => {
    const cx = 12 + ci * (colW + colGap);
    const tclaims = byTrack[tname];
    const colH = 38 + tclaims.length * cardH + Math.max(0, tclaims.length - 1) * rowGap + 14;
    const isRefutedTrack = tclaims.some(c => c.polarity === 'refutes');
    const borderCol = isRefutedTrack ? 'rgba(248,113,113,0.28)' : 'rgba(241,238,231,0.10)';
    html += `<rect x="${cx}" y="${curY}" width="${colW}" height="${colH}" rx="10" fill="rgba(241,238,231,0.02)" stroke="${borderCol}" />`;
    const shortHeader = tname.length > Math.floor(colW / 7.5) ? tname.slice(0, Math.floor(colW / 7.5) - 1) + '…' : tname;
    html += `<text x="${cx + 12}" y="${curY + 20}" fill="${isRefutedTrack ? '#f87171' : '#b5b0a4'}" font-family="JetBrains Mono" font-size="9.5" letter-spacing="0.9">${esc(shortHeader.toUpperCase())}</text>`;

    const innerW = colW - 20;
    tclaims.forEach((c, ri) => {
      pos[c.id] = { x: cx + 10, y: curY + 32 + ri * (cardH + rowGap), w: innerW, h: cardH };
    });
    maxColBottom = Math.max(maxColBottom, curY + colH + 16);
  });

  svg.setAttribute('viewBox', `0 0 ${w} ${Math.max(260, maxColBottom)}`);

  // Draw dependency arrows (including cross-track bridges!)
  claims.forEach(c => {
    (c.depends_on || []).forEach(dep => {
      const depId = dep.replace(/\\[\\[|\\]\\]/g,'').split('-')[0].trim();
      if (pos[depId] && pos[c.id]) {
        const a = pos[depId], b = pos[c.id];
        const x1 = a.x + a.w / 2, y1 = a.y + a.h;
        const x2 = b.x + b.w / 2, y2 = b.y - 3;
        const my = (y1 + y2) / 2;
        const isRef = c.polarity === 'refutes';
        html += `<path d="M ${x1} ${y1} C ${x1} ${my}, ${x2} ${my}, ${x2} ${y2}" fill="none" stroke="${isRef ? 'rgba(248,113,113,0.65)' : 'rgba(241,238,231,0.32)'}" stroke-width="1.6" ${isRef ? 'stroke-dasharray="4 3"' : ''} marker-end="url(#${isRef ? 'arrow-refute' : 'arrow'})" />`;
      }
    });
  });

  // Draw rectangular mathematical claim cards
  claims.forEach(c => {
    const p = pos[c.id];
    const col = c.polarity === 'refutes' ? '#f87171' : statusColor(c.status);
    const isSel = c.id === selectedClaimId;
    const maxChars = Math.max(16, Math.floor(p.w / 6.9));
    const line1 = c.title.length > maxChars ? c.title.slice(0, maxChars - 1) + '…' : c.title;
    const badgeTxt = c.polarity === 'refutes' ? 'REFUTED' : c.status.toUpperCase();
    html += `
      <g style="cursor:pointer" onclick="if(!dagMoved) selectClaim('${c.id}')">
        <rect x="${p.x}" y="${p.y}" width="${p.w}" height="${p.h}" rx="8" fill="#1b1b19" stroke="${isSel ? '#f1eee7' : 'rgba(241,238,231,0.16)'}" stroke-width="${isSel ? 2 : 1}" />
        <rect x="${p.x}" y="${p.y}" width="4" height="${p.h}" rx="2" fill="${col}" />
        <text x="${p.x + 12}" y="${p.y + 19}" fill="#f1eee7" font-family="JetBrains Mono" font-size="11" font-weight="600">${esc(c.id)}</text>
        <text x="${p.x + p.w - 10}" y="${p.y + 19}" text-anchor="end" fill="${col}" font-family="JetBrains Mono" font-size="9">${esc(badgeTxt)}</text>
        <text x="${p.x + 12}" y="${p.y + 39}" fill="#e2dfd7" font-family="Inter" font-size="11.5">${esc(line1)}</text>
        <text x="${p.x + 12}" y="${p.y + 55}" fill="#7d786d" font-family="JetBrains Mono" font-size="9">${esc(c.lean_file || 'open')} · ${esc((c.commit_sha||'').slice(0,7) || 'frontier')}</text>
      </g>
    `;
  });
  html += '</g>';
  svg.innerHTML = html;
  applyDagTransform();

  // Update Mermaid mirror with track subgraphs
  const mLines = ['flowchart TD'];
  trackOrder.forEach((tn, idx) => {
    mLines.push(`  subgraph T${idx}["${tn}"]`);
    byTrack[tn].forEach(c => mLines.push(`    ${c.id}["${c.id}: ${c.title.replace(/"/g, "'")} (${c.status})"]`));
    mLines.push('  end');
  });
  claims.forEach(c => (c.depends_on || []).forEach(dep => {
    const depId = dep.replace(/\\[\\[|\\]\\]/g,'').split('-')[0].trim();
    if (depId) mLines.push(`  ${depId} --> ${c.id}`);
  }));
  document.getElementById('graph-mermaid-wrap').textContent = mLines.join('\\n');
}

function setLtsStatusFilter(st) {
  ltsStatusFilter = st;
  if (latestState) renderProofView(latestState);
}

function toggleDagCanvas() {
  const isLts = latestState && latestState.mode === 'lefttosolve';
  const cur = showDagCanvas === null ? !isLts : showDagCanvas;
  showDagCanvas = !cur;
  if (latestState) renderProofView(latestState);
}

function renderProofView(s) {
  const allClaims = s.claims || [];
  const isLts = s.mode === 'lefttosolve';
  const ltsByClaim = Object.fromEntries((s.lts_leases || []).map(l => [l.claim_id, l]));
  const dagVisible = showDagCanvas === null ? !isLts : showDagCanvas;

  document.getElementById('graph-svg-wrap').style.display = (dagVisible && dagMode === 'svg') ? 'block' : 'none';
  document.getElementById('graph-mermaid-wrap').style.display = (dagVisible && dagMode === 'mermaid') ? 'block' : 'none';

  let filtered = allClaims;
  if (isLts) {
    const statuses = ['ALL', 'active', 'escalated', 'submitted', 'released'];
    document.getElementById('track-filter-bar').innerHTML =
      statuses.map(st => {
        const lbl = st === 'ALL' ? 'All Problems' : (st === 'active' ? 'Solo Active' : st.charAt(0).toUpperCase() + st.slice(1));
        return `<button class="tab ${ltsStatusFilter === st ? 'active' : ''}" onclick="setLtsStatusFilter('${st}')">${lbl}</button>`;
      }).join('') +
      `<button class="btn btn-sm" style="margin-left:auto" onclick="toggleDagCanvas()">${dagVisible ? 'Hide DAG' : 'Show DAG'}</button>`;
    if (ltsStatusFilter !== 'ALL') {
      filtered = allClaims.filter(c => {
        const l = ltsByClaim[c.id];
        const st = l ? l.status : 'none';
        if (ltsStatusFilter === 'released') return st === 'released' || st === 'solved_upstream' || st === 'expired';
        return st === ltsStatusFilter;
      });
    }
  } else {
    const tracks = ['ALL', ...Array.from(new Set(allClaims.map(c => c.track || 'Main')))];
    document.getElementById('track-filter-bar').innerHTML =
      tracks.map(t => `<button class="tab ${trackFilter === t ? 'active' : ''}" onclick="setTrackFilter('${esc(t)}')">${t === 'ALL' ? 'All Tracks' : esc(t)}</button>`).join('') +
      `<button class="btn btn-sm" style="margin-left:auto" onclick="toggleDagCanvas()">${dagVisible ? 'Board Only' : 'Show DAG'}</button>`;
    filtered = trackFilter === 'ALL' ? allClaims : allClaims.filter(c => (c.track || 'Main') === trackFilter);
  }

  document.getElementById('claim-count').textContent = `${filtered.length} / ${allClaims.length} ${isLts ? 'problems' : 'claims'}`;
  if (dagVisible) renderGraph(filtered, allClaims);

  document.getElementById('claims').innerHTML = filtered.map(c => {
    const lts = ltsByClaim[c.id];
    const ltsBadge = lts
      ? (lts.status === 'submitted'
          ? '<span class="badge st-signed_off">submitted</span>'
          : (lts.status === 'escalated'
              ? '<span class="badge st-stale">escalated</span>'
              : (lts.status === 'active'
                  ? '<span class="badge st-in_progress">solo</span>'
                  : `<span class="badge st-open">${esc(lts.status)}</span>`)))
      : '';
    return `
    <button class="claim-row ${c.id === selectedClaimId ? 'active' : ''}" onclick="selectClaim('${c.id}')">
      <div>
        <div><span class="claim-id">${esc(c.id)}</span><span class="claim-title">${esc(c.title)}</span></div>
        <div class="claim-meta">${esc(c.track || 'Main')} · ${esc(c.lean_file || 'no lean')} · ${esc((c.commit_sha || '').slice(0,7) || (lts ? 'beat ' + (lts.last_beat_at || '').slice(11,16) + 'Z' : 'open'))}</div>
      </div>
      <div class="row">
        ${ltsBadge}
        ${c.polarity === 'refutes' ? '<span class="badge st-stale">refuted</span>' : ''}
        <span class="badge st-${esc(c.status)}">${esc(c.status)}</span>
      </div>
    </button>
  `;
  }).join('') || `<div class="muted">No ${isLts ? 'problems' : 'claims'} match this filter.</div>`;
}

function parseClaimSections(md) {
  const noFm = md.replace(/^---[\\s\\S]*?---\\s*/, '');
  const parts = noFm.split('## Formal Proof (Lean)');
  const humanPart = (parts[0] || '').trim();
  const leanMatch = md.match(/```lean([\\s\\S]*?)```/);
  const leanCode = leanMatch
    ? leanMatch[1].split('\\n').map(l => l.replace(/^>\\s?/, '')).join('\\n').trim()
    : '-- Formal Lean declaration pending';
  return { humanPart, leanCode, raw: md };
}

function renderMarkdown(md) {
  if (!md) return '';
  // Preserve math blocks ($...$ and $$...$$) before escaping HTML
  const mathSlots = [];
  let src = String(md).replace(/\\$\\$[\\s\\S]+?\\$\\$|\\$[^\\$\\n]+?\\$/g, m => {
    const idx = mathSlots.length;
    mathSlots.push(m);
    return `@@MATH${idx}@@`;
  });
  src = esc(src);

  const lines = src.split('\\n');
  const out = [];
  let inList = false;
  for (let raw of lines) {
    const line = raw.trimEnd();
    if (/^\\s*[-*]\\s+/.test(line)) {
      if (!inList) { out.push('<ul>'); inList = true; }
      out.push('<li>' + inlineMd(line.replace(/^\\s*[-*]\\s+/, '')) + '</li>');
      continue;
    }
    if (inList) { out.push('</ul>'); inList = false; }
    if (!line.trim()) continue;
    if (/^&gt;\\s?/.test(line)) {
      out.push('<blockquote>' + inlineMd(line.replace(/^&gt;\\s?/, '')) + '</blockquote>');
    } else if (/^###\\s+/.test(line)) {
      out.push('<h4>' + inlineMd(line.replace(/^###\\s+/, '')) + '</h4>');
    } else {
      out.push('<p>' + inlineMd(line) + '</p>');
    }
  }
  if (inList) out.push('</ul>');

  let html = out.join('\\n');
  mathSlots.forEach((m, idx) => {
    html = html.replace(`@@MATH${idx}@@`, esc(m));
  });
  return html;
}

function inlineMd(s) {
  return s
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\\*\\*([^*]+)\\*\\*/g, '<strong>$1</strong>')
    .replace(/\\*([^*]+)\\*/g, '<em>$1</em>')
    .replace(/\\[\\[([^\\]|]+)(?:\\|([^\\]]+))?\\]\\]/g, (_, target, label) => {
      const disp = label || target;
      const cid = target.split('-')[0].trim();
      if (/^C\\d+/i.test(cid)) {
        return `<span class="wikilink" onclick="selectClaim('${cid}')">${disp}</span>`;
      }
      return `<span class="wikilink">${disp}</span>`;
    });
}

function typesetMath(el) {
  if (el && window.renderMathInElement) {
    try {
      window.renderMathInElement(el, {
        delimiters: [
          {left: '$$', right: '$$', display: true},
          {left: '$', right: '$', display: false}
        ],
        throwOnError: false
      });
    } catch {}
  }
}

function expandProofReader() {
  if (!latestClaimData) return;
  const { claim, markdown } = latestClaimData;
  const { humanPart, leanCode } = parseClaimSections(markdown || '');
  const stmtMatch = humanPart.match(/## Statement\\s*([\\s\\S]*?)(?=## Human-Readable Proof|$)/);
  const proofMatch = humanPart.match(/## Human-Readable Proof\\s*([\\s\\S]*?)$/);
  openModal(
    `FULL PROOF READER · ${claim.id} (${claim.status.toUpperCase()})`,
    claim.title,
    `<div class="prose-box" style="max-height:none">
      <h3>Statement</h3>
      ${renderMarkdown(stmtMatch ? stmtMatch[1].trim() : 'No statement yet.')}
      <h3>Human-Readable Proof</h3>
      ${renderMarkdown(proofMatch ? proofMatch[1].trim() : humanPart)}
    </div>
    <div class="muted mono" style="font-size:10.5px;text-transform:uppercase;letter-spacing:.1em">Formal Lean 4 (${esc(claim.lean_file || 'pending')})</div>
    <pre class="code-box">${esc(leanCode)}</pre>`
  );
  typesetMath(document.getElementById('modal-body'));
}

function renderInspector() {
  if (!latestClaimData) return;
  const { claim, markdown, obsidian_url } = latestClaimData;
  const { humanPart, leanCode, raw } = parseClaimSections(markdown || '');
  document.getElementById('inspector-meta').textContent =
    `${claim.lean_file || 'no lean'} · ${(claim.commit_sha || '').slice(0,7) || 'uncommitted'}`;

  const isLtsMode = latestState && latestState.mode === 'lefttosolve';
  const signBtn = isLtsMode
    ? (claim.status === 'gate2_pass' ? `<span class="badge st-signed_off">Gate 2 Ready · Submit LTS ✓</span>` : '')
    : ((claim.status === 'gate2_pass' && !claim.human_signoff)
        ? `<button class="btn btn-emerald" onclick="signOff('${claim.id}')">Human Sign-Off (Gate 3)</button>`
        : (claim.human_signoff ? `<span class="badge st-signed_off">Signed Off ✓</span>` : ''));

  const obsLink = obsidian_url
    ? `<button class="btn btn-sm" onclick="openInObsidian('${claim.id}')">Open in Obsidian ↗</button>` : '';

  let bodyHtml = '';
  if (inspectorTab === 'prose') {
    const stmtMatch = humanPart.match(/## Statement\\s*([\\s\\S]*?)(?=## Human-Readable Proof|$)/);
    const proofMatch = humanPart.match(/## Human-Readable Proof\\s*([\\s\\S]*?)$/);
    bodyHtml = `
      <div class="prose-box" id="prose-render-target">
        <h3>Statement</h3>
        ${renderMarkdown(stmtMatch ? stmtMatch[1].trim() : 'No statement yet.')}
        <h3>Human-Readable Proof</h3>
        ${renderMarkdown(proofMatch ? proofMatch[1].trim() : humanPart)}
      </div>
    `;
  } else if (inspectorTab === 'lean') {
    bodyHtml = `<pre class="code-box">${esc(leanCode)}</pre>`;
  } else {
    bodyHtml = `<pre class="code-box">${esc(raw)}</pre>`;
  }

  document.getElementById('claim-detail').innerHTML = `
    <div class="inspector-head">
      <div>
        <div class="row" style="margin-bottom:6px">
          <span class="mono" style="font-size:12px;color:var(--ink-muted)">${esc(claim.id)}</span>
          <span class="badge st-${esc(claim.status)}">${esc(claim.status)}</span>
        </div>
        <h3 class="inspector-title">${esc(claim.title)}</h3>
      </div>
      <div class="row">
        <button class="btn btn-sm" style="border-color:rgba(251,191,36,0.45);color:var(--amber)" onclick="openTaskH2('${claim.id}')">Task Harness² (L2) →</button>
        <button class="btn btn-sm" onclick="expandProofReader()">Expand ⤢</button>
        ${obsLink}${signBtn}
      </div>
    </div>
    <div class="row muted mono" style="margin-bottom:12px;font-size:11px">
      <span>decl_hash: ${esc(claim.decl_hash || '—')}</span>
      <span>·</span>
      <span>axioms: ${esc((claim.axioms || []).join(', ') || '—')}</span>
    </div>
    <div class="tabs">
      <button class="tab ${inspectorTab==='prose'?'active':''}" onclick="setTab('prose')">Human Proof</button>
      <button class="tab ${inspectorTab==='lean'?'active':''}" onclick="setTab('lean')">Formal Lean 4</button>
      <button class="tab ${inspectorTab==='raw'?'active':''}" onclick="setTab('raw')">Obsidian Raw</button>
    </div>
    ${bodyHtml}
  `;
  typesetMath(document.getElementById('prose-render-target'));
}

function setTab(t) { inspectorTab = t; renderInspector(); }

async function selectClaim(id) {
  selectedClaimId = id;
  const res = await fetch('/api/claims/' + encodeURIComponent(id));
  if (!res.ok) return;
  latestClaimData = await res.json();
  renderInspector();
  refresh();
}

async function signOff(id) {
  const res = await fetch('/api/claims/' + encodeURIComponent(id) + '/signoff', {method:'POST'});
  if (res.ok) { toast(`Gate 3 signed off for ${id}`); await selectClaim(id); }
}

async function openInObsidian(id) {
  const res = await fetch('/api/claims/' + encodeURIComponent(id) + '/open-obsidian', {method:'POST'});
  if (res.ok) { toast(`Opened ${id} in Obsidian`); }
  else { toast('Could not launch Obsidian'); }
}

async function approvePatch(id) {
  const res = await fetch('/api/patches/' + encodeURIComponent(id) + '/approve', {method:'POST'});
  if (res.ok) { const d = await res.json(); toast(`Promoted ${id} → ${d.harness_version}`); await refresh(); }
}

async function scanEvolve() {
  const res = await fetch('/api/evolve/scan', {method:'POST'});
  if (res.ok) { const d = await res.json(); toast(`Harness scan complete (${d.proposed.length} new)`); await refresh(); }
}

async function runEvals() {
  const res = await fetch('/api/evals/run', {method:'POST'});
  if (res.ok) { const d = await res.json(); toast(`Evals: ${d.passed}/${d.total} passed`); await refresh(); }
}

async function promoteEval(filename) {
  const res = await fetch('/api/evals/promote/' + encodeURIComponent(filename), {method:'POST'});
  if (res.ok) { toast(`Promoted ${filename} into permanent eval suite`); await runEvals(); }
}

async function reflectSkill() {
  const res = await fetch('/api/skillopt/reflect', {method:'POST'});
  if (res.ok) {
    const d = await res.json();
    toast(d.candidate ? `SkillOpt proposed v${d.candidate.version} (${d.candidate.delta_chars} chars)` : 'No new failure patterns to reflect');
    await refresh();
  }
}

async function promoteSkill(id) {
  const res = await fetch('/api/skillopt/' + encodeURIComponent(id) + '/promote', {method:'POST'});
  if (res.ok) { const d = await res.json(); toast(`Promoted best_skill.md → v${d.version}`); closeModal(); await refresh(); }
}

function openModal(kicker, title, bodyHtml, actionHtml = '') {
  document.getElementById('modal-kicker').textContent = kicker;
  document.getElementById('modal-title').textContent = title;
  document.getElementById('modal-body').innerHTML = bodyHtml;
  document.getElementById('modal-action').innerHTML = actionHtml;
  document.getElementById('modal-backdrop').classList.add('open');
}

function closeModal() {
  document.getElementById('modal-backdrop').classList.remove('open');
}

async function inspectEval(filename) {
  const res = await fetch('/api/evals/file/' + encodeURIComponent(filename));
  if (!res.ok) return;
  const d = await res.json();
  const action = d.kind === 'candidate'
    ? `<button class="btn btn-emerald btn-sm" onclick="promoteEval('${esc(d.filename)}'); closeModal();">Promote to Suite</button>`
    : `<span class="badge st-signed_off">Active Eval</span>`;
  openModal(
    `LIVING EVAL · ${d.kind.toUpperCase()}`,
    d.filename,
    `<div class="explain-box"><strong>What this eval verifies:</strong><br/>${esc(d.explanation)}</div>
     <div class="muted mono" style="font-size:10.5px;text-transform:uppercase;letter-spacing:.1em">Pytest Source (${esc(d.path)})</div>
     <pre class="code-box">${esc(d.content)}</pre>`,
    action
  );
}

async function inspectH2Component(compName, globalOnly = false, claimId = '') {
  const qs = claimId ? ('?claim_id=' + encodeURIComponent(claimId)) : '';
  const res = await fetch('/api/h2/layered/' + encodeURIComponent(compName) + qs);
  if (!res.ok) return;
  const d = await res.json();
  const layers = d.layers || {};
  const scriptsHtml = (d.scripts && d.scripts.length)
    ? `<div class="muted mono" style="font-size:10.5px;text-transform:uppercase;letter-spacing:.1em">Promoted Helper Scripts</div><div class="row">${d.scripts.map(s => `<span class="pill">${esc(s)}</span>`).join('')}</div>`
    : '';
  const renderLayer = (tag, color, path, content) => `
    <div class="layer-box">
      <div class="layer-head">
        <span class="mono" style="font-size:11px;font-weight:600;color:${color}">${tag}</span>
        <span class="muted mono" style="font-size:10px">${esc(path || '—')}</span>
      </div>
      <pre class="code-box" style="margin:0;border:none;border-radius:0">${esc(content || '(No local additions at this layer — inherits from parent)')}</pre>
    </div>
  `;
  let body = `<div class="explain-box"><strong>Role in Harness²:</strong> ${esc(d.description)}</div>${scriptsHtml}`;
  body += renderLayer('L0 · GLOBAL (~/.mathdesk/harness2/)', 'var(--cobalt)', layers.global?.path, layers.global?.content);
  if (!globalOnly) {
    body += renderLayer('L1 · PROJECT (.mathdesk/harness2/)', 'var(--emerald)', layers.project?.path, layers.project?.content);
  }
  if (claimId) {
    body += renderLayer(`L2 · TASK (${claimId})`, 'var(--amber)', layers.task?.path, layers.task?.content);
  }
  openModal(
    `HARNESS² 3-LAYER INSPECTOR · ${d.file}`,
    d.component,
    body,
    `<span class="badge st-signed_off">L0 → L1 → L2</span>`
  );
}

async function promoteHarness2Global() {
  const res = await fetch('/api/h2/promote-global', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({})});
  if (res.ok) {
    const d = await res.json();
    toast(`Distilled ${d.promoted_count} edit(s) → L0 Global Harness² (evals ${d.eval_summary})`);
    await refresh();
  }
}

async function reflectHarness2() {
  const res = await fetch('/api/h2/reflect', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({})});
  if (res.ok) {
    const d = await res.json();
    toast(`Harness² Reflect: promoted ${d.promoted_count} edits (evals ${d.eval_summary})`);
    await refresh();
  }
}

async function inspectSkill(skillId) {
  const res = await fetch('/api/skillopt/' + encodeURIComponent(skillId));
  if (!res.ok) return;
  const v = await res.json();
  const action = v.status === 'candidate'
    ? `<button class="btn btn-emerald btn-sm" onclick="promoteSkill('${esc(v.id)}')">Promote v${v.version}</button>`
    : (v.status === 'archived' ? `<button class="btn btn-sm" onclick="promoteSkill('${esc(v.id)}')">Rollback to v${v.version}</button>` : `<span class="badge st-signed_off">Active</span>`);
  openModal(
    `SKILLOPT VERSION · v${v.version} (${v.ops_count} ops · ${v.delta_chars} chars · val ${v.val_passed}/${v.val_total})`,
    `best_skill.md v${v.version}`,
    `<div class="explain-box"><strong>Why SkillOpt proposed this edit:</strong><br/>${esc(v.rationale)}<br/><br/><strong>How it works:</strong> SkillOpt treats <code>best_skill.md</code> as a compact trainable guideline injected into Claude, GPT, and Gemini on every bootstrap. Edits are bounded by a textual learning rate and gated by the eval suite.</div>
     <div class="muted mono" style="font-size:10.5px;text-transform:uppercase;letter-spacing:.1em">Unified Diff</div>
     <pre class="code-box">${esc(v.diff_summary || '(Initial baseline version — no diff)')}</pre>
     <div class="muted mono" style="font-size:10.5px;text-transform:uppercase;letter-spacing:.1em">Full best_skill.md Content</div>
     <pre class="code-box">${esc(v.content)}</pre>`,
    action
  );
}

async function sendCouncil() {
  const input = document.getElementById('council-input');
  const target = document.getElementById('council-target').value;
  const content = input.value.trim();
  if (!content) return;
  const res = await fetch('/api/council/messages', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({sender: 'human', target_models: target, claim_id: selectedClaimId, content})
  });
  if (res.ok) { input.value = ''; toast('Posted to Research Council'); await refresh(); }
}

async function approveProposal(id) {
  const res = await fetch('/api/council/proposals/' + encodeURIComponent(id) + '/approve', {method: 'POST'});
  if (res.ok) {
    const d = await res.json();
    toast(`Approved ${id}: +${d.spawned_claims.length} claims, +${d.spawned_tasks.length} tasks`);
    await refresh();
  }
}

async function rejectProposal(id) {
  const res = await fetch('/api/council/proposals/' + encodeURIComponent(id) + '/reject', {method: 'POST'});
  if (res.ok) { toast(`Rejected ${id} (penalized Strategist UCB score)`); await refresh(); }
}

async function requestRedTeam(proposalId, proposerFamily, focusClaimId, title) {
  const res = await fetch('/api/council/red-team', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({proposal_id: proposalId, proposer_family: proposerFamily, focus_claim_id: focusClaimId, title})
  });
  if (res.ok) { const d = await res.json(); toast(`Queued cross-model Red-Team Critic (${d.task.id})`); await refresh(); }
}

function copyCouncilPrompt() {
  const txt = 'Act as a high-level Strategist. Run `mathdesk council read` (or MCP `read_council`), review the full Claim DAG, Failure Wiki, and latest Council question, then reply via `mathdesk council post --sender <your-model>` and optionally propose sub-claims/tasks via `mathdesk council propose`.';
  navigator.clipboard.writeText(txt).then(() => toast('Copied Pro-Agent Council Prompt!'));
}

const ROLE_GUIDE = {
  strategist: {
    summary: 'High-level proof director & Red-Team critic.',
    does: 'Reads the full Claim DAG, Failure Wiki, and Council thread; decomposes stuck claims, spots tangents, or pivots to counterexamples.',
    guardrails: 'Advisory only — cannot edit Lean files or tick Gate 3 sign-off. Proposals require your approval and cross-model Red-Team review.'
  },
  author: {
    summary: 'Writes formal Lean 4 proofs & human-readable Obsidian prose.',
    does: 'Works in an isolated proof/* branch/worktree, proves one claim, updates its Obsidian Human-Readable Proof, and submits for Gate 1 + Gate 2.',
    guardrails: 'Single-writer lock per claim/Lean file; blocked from editing ci/ policy files, merging PRs, or self-reviewing.'
  },
  reviewer: {
    summary: 'Independent Gate 2 verifier (sealed blind review).',
    does: 'Must not be the agent that did the work; a fresh subagent with its own session ID may be the same model. Submits a blind reconstruction from pinned Lean source BEFORE unsealing vault intent, then reproduces checks locally.',
    guardrails: 'Read-only on the repo; writes append-only review records to Obsidian reviews/.'
  },
  explorer: {
    summary: 'Computational & mathematical scout (SAT, Python, EM, counterexamples).',
    does: 'Tests conjectures numerically/symbolically, hunts for witnesses or boundary obstructions (like Law 9), and logs dead ends to the Failure Wiki.',
    guardrails: 'Writes findings to Obsidian experiments/ and scratch scripts; cannot modify pinned Lean statements.'
  },
  proof_writer: {
    summary: 'Expositions & final manuscript author.',
    does: 'Turns verified claims into standalone readable prose citing exact Lean declarations, writes Why This Matters notes, and compiles manuscript/Proof-Draft.md + .tex.',
    guardrails: 'Prose-vs-Lean fidelity checked; never alters verified Lean theorems.'
  },
  policy_author: {
    summary: 'Maintains Gate 1 CI, Audit.lean, and toolchain pins.',
    does: 'Adds newly merged theorems to ci/Audit.lean, updates ci/check.py or negative controls on a policy/* branch.',
    guardrails: 'Strictly separated from proof/* branches — blocked from editing proof Lean files.'
  },
  auto: {
    summary: 'Adaptive UCB1 bandit routing.',
    does: 'Lets MathDesk automatically assign the highest-priority eligible task based on each model\\'s learned empirical affinity.',
    guardrails: 'Still enforces independent Gate 2 review and single-writer locks.'
  }
};

function openRoleGuide() {
  const html = Object.entries(ROLE_GUIDE).map(([k, r]) => `
    <div class="explain-box">
      <div class="between" style="margin-bottom:4px">
        <strong class="mono" style="color:var(--ink);text-transform:uppercase">${esc(k)}</strong>
        <span class="muted">${esc(r.summary)}</span>
      </div>
      <div style="margin-bottom:4px"><strong>Does:</strong> ${esc(r.does)}</div>
      <div class="muted"><strong>Guardrails:</strong> ${esc(r.guardrails)}</div>
    </div>
  `).join('');
  openModal('MATHDESK ROLE GUIDE', 'Agent Roles & Guardrails', html);
}

async function setAgentRole(sessionId, pinnedRole) {
  const res = await fetch('/api/agents/' + encodeURIComponent(sessionId) + '/role', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({pinned_role: pinnedRole})
  });
  if (res.ok) { toast(`Pinned ${sessionId} → ${pinnedRole}`); await refresh(); }
}

async function createNewTask() {
  const role = document.getElementById('new-task-role').value;
  const claimId = document.getElementById('new-task-claim').value.trim() || null;
  const titleEl = document.getElementById('new-task-title');
  const title = titleEl.value.trim();
  if (!title) return;
  const res = await fetch('/api/tasks', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({role, title, claim_id: claimId, priority: role === 'strategist' ? 95 : 80})
  });
  if (res.ok) { titleEl.value = ''; toast(`Queued ${role} task`); await refresh(); }
}

async function cancelTask(taskId) {
  const res = await fetch('/api/tasks/' + encodeURIComponent(taskId) + '/cancel', {method: 'POST'});
  if (res.ok) { toast(`Cancelled task ${taskId}`); await refresh(); }
}

function renderTaskQueue(s) {
  const leasesByTask = {};
  (s.active_leases || []).forEach(l => { leasesByTask[l.task_id] = l; });
  let tasks = s.tasks || [];
  if (taskFilter === 'open') tasks = tasks.filter(t => t.status === 'open');
  else if (taskFilter === 'leased') tasks = tasks.filter(t => t.status === 'leased');
  else if (taskFilter === 'strategist') tasks = tasks.filter(t => t.role === 'strategist');
  else if (taskFilter === 'reviewer') tasks = tasks.filter(t => t.role === 'reviewer');

  document.getElementById('task-queue-table').innerHTML = tasks.length ? `
    <table class="scorecard">
      <thead><tr><th>ID</th><th>Role</th><th>Pri</th><th>Claim</th><th>Task</th><th>Assignment / Independence</th><th>Status</th><th></th></tr></thead>
      <tbody>${tasks.map(t => {
        const lease = leasesByTask[t.id];
        const assignInfo = lease
          ? `<strong style="color:var(--cobalt)">${esc(lease.model_id)}</strong> (${esc(lease.agent_harness)})`
          : ((t.exclude_models || []).length ? `<span class="muted">excludes: ${esc(t.exclude_models.join(', '))}</span>` : '<span class="muted">any eligible model</span>');
        const stCls = t.status === 'completed' ? 'st-signed_off' : (t.status === 'leased' ? 'st-in_progress' : (t.status === 'open' ? 'st-gate1_pass' : 'st-open'));
        return `
          <tr>
            <td>${esc(t.id)}</td>
            <td><span class="pill" style="padding:2px 7px">${esc(t.role)}</span></td>
            <td>P${t.priority}</td>
            <td>${esc(t.claim_id || '—')}</td>
            <td style="font-family:var(--font-sans);font-size:12.5px">${esc(t.title)}</td>
            <td>${assignInfo}</td>
            <td><span class="badge ${stCls}">${esc(t.status)}</span></td>
            <td>${t.status === 'open' ? `<button class="btn btn-sm" onclick="cancelTask('${esc(t.id)}')">Cancel</button>` : ''}</td>
          </tr>
        `;
      }).join('')}</tbody>
    </table>
  ` : '<div class="muted">No tasks match this filter.</div>';
}

async function acceptTakeover(claimId, stalledModel, suggestedRole) {
  const res = await fetch('/api/router/takeover', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({claim_id: claimId, stalled_model: stalledModel, suggested_role: suggestedRole})
  });
  if (res.ok) {
    const d = await res.json();
    toast(`Takeover queued (${d.task.id}) rotating off ${stalledModel}`);
    await refresh();
  }
}

async function queueStrategist() {
  const res = await fetch('/api/council/queue-strategist', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({claim_id: selectedClaimId})
  });
  if (res.ok) {
    const d = await res.json();
    toast(`Queued Strategist task ${d.task.id} (${d.task.claim_id || 'programme'})`);
    await refresh();
  }
}

async function inspectPatch(patchId) {
  const res = await fetch('/api/patches/' + encodeURIComponent(patchId));
  if (!res.ok) return;
  const d = await res.json();
  const p = d.patch;
  const action = p.status === 'proposed' && p.eval_passed
    ? `<button class="btn btn-emerald btn-sm" onclick="approvePatch('${esc(p.id)}'); closeModal();">Promote Upgrade</button>`
    : `<span class="badge st-signed_off">${esc(p.status)}</span>`;
  openModal(
    `HARNESS UPGRADE · ${p.id} (pattern: ${p.pattern_tag})`,
    p.title,
    `<div class="explain-box"><strong>What changed & why:</strong><br/>${esc(p.diff_summary)}<br/><br/><strong>Eval Gate:</strong> ${p.eval_passed ? 'Passed 100% of living evals ✓' : 'Failed eval gate'}</div>
     <div class="muted mono" style="font-size:10.5px;text-transform:uppercase;letter-spacing:.1em">Generated File (${esc(p.target_file)})</div>
     <pre class="code-box">${esc(d.file_content || '(File not found on disk)')}</pre>`,
    action
  );
}

async function compileProof() {
  const res = await fetch('/api/manuscript/compile', {method:'POST'});
  if (res.ok) { const d = await res.json(); toast(`Compiled manuscript → ${d.markdown_path.split('/').pop()}`); }
}

async function distillHierarchy() {
  const res = await fetch('/api/hierarchy/distill', {method:'POST'});
  if (res.ok) {
    const d = await res.json();
    toast(`Distilled +${(d.domain_distilled||[]).length} domain, +${(d.global_distilled||[]).length} global`);
    await refresh();
  }
}

async function pullLtsProblem() {
  const res = await fetch('/api/lts/pull', {method:'POST'});
  if (res.ok) { const d = await res.json(); toast(`Pulled LTS problem ${d.problem_id}`); await refresh(); }
  else { toast('LeftToSolve pull failed (check network/API)'); }
}

function renderState(s) {
  latestState = s;
  document.getElementById('title').textContent = s.project_name;
  activeProjectName = s.project_name;
  if (!initialScopeApplied) {
    initialScopeApplied = true;
    if (s.start_in_hub) {
      openGlobalHub();
      return;
    }
  }
  renderBreadcrumb();
  document.getElementById('harness').textContent = `harness ${s.harness_version}`;
  document.getElementById('mode-pill').textContent = `mode: ${s.mode || 'research'}`;
  const ltsBtn = document.getElementById('btn-lts-pull');
  if (ltsBtn) ltsBtn.style.display = s.mode === 'lefttosolve' ? 'inline-flex' : 'none';

  const hi = s.hierarchy || { domains: [], problems: [], distilled: [] };
  const hiEl = document.getElementById('hierarchy-panel');
  if (hiEl) {
    const domPills = (hi.domains || []).map(d => `<span class="pill">domain:${esc(d)}</span>`).join(' ');
    const probPills = (hi.problems || []).slice(0, 6).map(p => `<span class="pill">prob:${esc(p)}</span>`).join(' ');
    const distRows = (hi.distilled || []).slice(0, 5).map(d => `
      <div class="feed-item">
        <div class="between">
          <code class="mono">${esc(d.pattern_tag)}</code>
          <span class="badge ${d.scope === 'global' ? 'st-signed_off' : 'st-gate1_pass'}">${esc(d.scope)} · ${esc(d.domain_tag)}</span>
        </div>
        <div class="muted" style="margin-top:4px">${esc(d.summary)}</div>
        <div class="muted mono" style="font-size:10px;margin-top:3px">from: ${esc((d.source_problems||[]).join(', '))} → ${esc(d.target_artifact)}</div>
      </div>
    `).join('');
    hiEl.innerHTML = `<div class="row" style="margin-bottom:8px">${domPills} ${probPills}</div>` + (distRows || '<div class="muted">Click "Distill Learnings" to promote recurring problem-local lessons into domain playbooks & global skills/evals.</div>');
  }
  document.getElementById('claim-count').textContent = `${s.claims.length} claims`;

  const m = s.metrics;
  const lastEval = (m.recent_eval_runs || [])[0];
  const evalRate = lastEval && lastEval.total > 0 ? `${lastEval.passed}/${lastEval.total}` : '—';
  const evalPct = lastEval && lastEval.total > 0 ? `${Math.round((lastEval.passed / lastEval.total) * 100)}% pass` : 'run evals';
  if (s.mode === 'lefttosolve') {
    const lts = s.lts_leases || [];
    const nSub = lts.filter(l => l.status === 'submitted').length;
    const nSolo = lts.filter(l => l.status === 'active').length;
    const nEsc = lts.filter(l => l.status === 'escalated').length;
    const nRel = lts.filter(l => l.status === 'released' || l.status === 'solved_upstream' || l.status === 'expired').length;
    document.getElementById('kpis').innerHTML = `
      <div class="kpi"><div><div class="kpi-label">Submitted / PRs</div><div class="kpi-val" style="color:var(--emerald)">${nSub}</div></div><div class="kpi-sub">of ${lts.length} attempted</div></div>
      <div class="kpi"><div><div class="kpi-label">In Flight (Solo)</div><div class="kpi-val" style="color:var(--cobalt)">${nSolo}</div></div><div class="kpi-sub">${nEsc} escalated</div></div>
      <div class="kpi"><div><div class="kpi-label">Released / Upstream</div><div class="kpi-val">${nRel}</div></div><div class="kpi-sub">${m.total_failures} dead ends</div></div>
      <div class="kpi"><div><div class="kpi-label">Overall Evals</div><div class="kpi-val" style="color:${lastEval && lastEval.failed===0 ? 'var(--emerald)' : 'var(--amber)'}">${evalRate}</div></div><div class="kpi-sub">${evalPct}</div></div>
    `;
  } else {
    document.getElementById('kpis').innerHTML = `
      <div class="kpi"><div><div class="kpi-label">Total Claims</div><div class="kpi-val">${m.total_claims}</div></div><div class="kpi-sub">${m.claims_by_status.in_progress || 0} active</div></div>
      <div class="kpi"><div><div class="kpi-label">Gate 3 Signed Off</div><div class="kpi-val" style="color:var(--emerald)">${m.claims_by_status.signed_off || 0}</div></div><div class="kpi-sub">${m.claims_by_status.gate2_pass || 0} ready</div></div>
      <div class="kpi"><div><div class="kpi-label">Overall Evals</div><div class="kpi-val" style="color:${lastEval && lastEval.failed===0 ? 'var(--emerald)' : 'var(--amber)'}">${evalRate}</div></div><div class="kpi-sub">${evalPct}</div></div>
      <div class="kpi"><div><div class="kpi-label">Failure Wiki / Upgrades</div><div class="kpi-val">${m.total_failures}</div></div><div class="kpi-sub">${(s.harness_patches || []).length} proposals</div></div>
    `;
  }

  document.getElementById('eval-summary-pill').textContent = lastEval
    ? `${lastEval.passed}/${lastEval.total} passed · ${lastEval.harness_version}`
    : 'no runs yet';

  document.getElementById('eval-runs').innerHTML = (m.recent_eval_runs || []).slice(0, 5).map(r => `
    <div class="feed-item between">
      <div>
        <code class="mono">${esc(r.id)}</code>
        <span class="muted mono"> · ${esc(r.harness_version)} (${esc(r.tier)})</span>
      </div>
      <span class="badge ${r.failed === 0 ? 'st-signed_off' : 'st-stale'}">${r.passed}/${r.total} pass</span>
    </div>
  `).join('') || '<div class="muted">No eval runs yet. Click "Run Eval Suite Now".</div>';

  const ef = s.eval_files || { active: [], candidates: [] };
  const activeHtml = ef.active.map(f => `
    <div class="feed-item between clickable" onclick="inspectEval('${esc(f)}')"><code class="mono">${esc(f)}</code><span class="badge st-signed_off">active · inspect</span></div>
  `).join('');
  const candHtml = ef.candidates.map(f => `
    <div class="feed-item between clickable" onclick="inspectEval('${esc(f)}')">
      <code class="mono">${esc(f)}</code>
      <button class="btn btn-emerald btn-sm" onclick="event.stopPropagation(); promoteEval('${esc(f)}')">Promote</button>
    </div>
  `).join('');
  document.getElementById('eval-files').innerHTML = (activeHtml + candHtml) || '<div class="muted">No eval files found.</div>';

  const mr = Object.entries(m.model_reviews || {});
  document.getElementById('model-scorecard').innerHTML = mr.length ? `
    <table class="scorecard">
      <thead><tr><th>Model</th><th>Reviews</th><th>Pass</th><th>Changes</th></tr></thead>
      <tbody>${mr.map(([fam, st]) => `
        <tr><td>${esc(fam)}</td><td>${st.total}</td><td style="color:var(--emerald)">${st.pass}</td><td style="color:var(--amber)">${st.changes_requested}</td></tr>
      `).join('')}</tbody>
    </table>
  ` : '<div class="muted">No Gate 2 cross-model reviews recorded yet.</div>';

  renderProofView(s);

  const cm = s.council_messages || [];
  const sp = s.strategy_proposals || [];
  const tk = s.takeover_suggestions || [];
  const ra = s.role_affinity || { models: [], roles: [], matrix: {}, recommended_owner: {} };
  // Closed sessions (no active lease) stay in the database as history but are not "connected".
  const sessions = (s.agent_sessions || []).filter(a => a.status !== 'closed');

  const openTaskCount = (s.tasks || []).filter(t => t.status === 'open' || t.status === 'leased').length;
  document.getElementById('tb-claims').textContent = s.claims.length;
  document.getElementById('tb-roster').textContent = `${sessions.length} · ${openTaskCount}Q`;
  renderTaskQueue(s);
  document.getElementById('tb-council').textContent = cm.length + sp.length;
  document.getElementById('tb-takeovers').textContent = tk.length;
  document.getElementById('tb-evals').textContent = evalRate;

  // Render Connected Roster by Role Lanes
  const roleLaneList = ['strategist', 'author', 'reviewer', 'explorer', 'proof_writer', 'auto'];
  document.getElementById('role-lanes').innerHTML = roleLaneList.map(r => {
    const inLane = sessions.filter(a => (a.current_role || a.pinned_role || 'auto') === r);
    const desc = (ROLE_GUIDE[r] || {}).summary || '';
    return `
      <div class="agent-card">
        <div class="between" style="margin-bottom:4px">
          <strong class="mono" style="font-size:13px;text-transform:uppercase">${esc(r)}</strong>
          <span class="badge ${inLane.length ? 'st-signed_off' : 'st-open'}">${inLane.length} connected</span>
        </div>
        <div class="muted" style="font-size:11.5px;margin-bottom:10px">${esc(desc)}</div>
        ${inLane.length ? inLane.map(a => `
          <div class="feed-item" style="margin-bottom:6px">
            <div class="between"><strong class="mono">${esc(a.model_id)}</strong><span class="muted mono">${esc(a.status)}</span></div>
            <div class="muted mono" style="font-size:10.5px">${esc(a.session_id)} · ${esc(a.agent_harness)} ${a.current_claim_id ? '· ' + esc(a.current_claim_id) : ''}</div>
          </div>
        `).join('') : '<div class="muted">No agent currently in this role.</div>'}
      </div>
    `;
  }).join('');

  document.getElementById('roster-table').innerHTML = sessions.length ? `
    <table class="scorecard">
      <thead><tr><th>Session</th><th>Model</th><th>Harness</th><th>Status</th><th>Active Claim</th><th>Pinned Role (Persisted)</th><th>Last Seen</th></tr></thead>
      <tbody>${sessions.map(a => `
        <tr>
          <td>${esc(a.session_id)}</td>
          <td><strong>${esc(a.model_id)}</strong> <span class="muted">(${esc(a.model_family)})</span></td>
          <td>${esc(a.agent_harness)}</td>
          <td><span class="badge ${a.status === 'working' ? 'st-in_progress' : 'st-signed_off'}">${esc(a.status)}</span></td>
          <td>${esc(a.current_claim_id || '—')}</td>
          <td>
            <select style="background:#10100f;color:var(--ink);border:1px solid var(--hairline-strong);border-radius:6px;padding:3px 7px;font-family:var(--font-mono);font-size:11px" onchange="setAgentRole('${esc(a.session_id)}', this.value)">
              ${roleLaneList.map(r => `<option value="${r}" ${a.pinned_role === r ? 'selected' : ''}>${r}</option>`).join('')}
            </select>
          </td>
          <td class="muted">${esc((a.last_seen_at || '').slice(11,19))}Z</td>
        </tr>
      `).join('')}</tbody>
    </table>
  ` : '<div class="muted">No connected agent sessions yet. Agents register automatically when they call <code>mathdesk bootstrap</code> or MCP <code>register_agent</code>.</div>';

  // Render Agent Overview Cards
  document.getElementById('agent-overview').innerHTML = (ra.models || []).map(fam => {
    const rolesForModel = Object.entries(ra.recommended_owner || {}).filter(([, m]) => m === fam).map(([r]) => r);
    const activeForModel = (s.active_leases || []).filter(l => l.model_family === fam);
    const failsForModel = (s.failures || []).filter(f => f.model_family === fam).length;
    const revStats = (m.model_reviews || {})[fam] || { total: 0, pass: 0 };
    return `
      <div class="agent-card">
        <div class="between" style="margin-bottom:8px">
          <strong class="mono" style="font-size:15px;text-transform:uppercase">${esc(fam)}</strong>
          <span class="badge ${activeForModel.length ? 'st-in_progress' : 'st-open'}">${activeForModel.length ? activeForModel.length + ' active' : 'standby'}</span>
        </div>
        <div class="muted" style="margin-bottom:8px"><strong>Top Learned Roles:</strong> ${rolesForModel.length ? rolesForModel.map(r => `<span class="pill" style="padding:2px 7px">${esc(r)}</span>`).join(' ') : 'exploring'}</div>
        <div class="row muted mono" style="font-size:11px">
          <span>Gate 2 reviews: ${revStats.total}</span><span>·</span><span>Dead ends: ${failsForModel}</span>
        </div>
      </div>
    `;
  }).join('');

  // Render Learned Model x Role Affinity Matrix
  if ((ra.models || []).length) {
    document.getElementById('role-affinity-matrix').innerHTML = `
      <table class="scorecard">
        <thead><tr><th>Role</th>${ra.models.map(fm => `<th>${esc(fm)}</th>`).join('')}<th>Recommended</th></tr></thead>
        <tbody>${(ra.roles || []).map(role => `
          <tr>
            <td><strong>${esc(role)}</strong></td>
            ${ra.models.map(fm => {
              const cell = (ra.matrix[fm] || {})[role] || { ucb_score: 0, trials: 0 };
              const isBest = ra.recommended_owner[role] === fm;
              return `<td style="${isBest ? 'color:var(--emerald);font-weight:700' : ''}">${cell.ucb_score.toFixed(2)} <span class="muted">(${cell.trials})</span></td>`;
            }).join('')}
            <td><span class="badge st-signed_off">${esc(ra.recommended_owner[role] || '—')}</span></td>
          </tr>
        `).join('')}</tbody>
      </table>
    `;
  }

  // Render Live Swarm Intent Broadcasts (Agensh 1.5)
  const intents = s.active_intents || [];
  const tbInt = document.getElementById('tb-takeovers');
  if (tbInt) tbInt.textContent = intents.length;
  const intEl = document.getElementById('active-intents-panel');
  if (intEl) {
    intEl.innerHTML = intents.map(it => `
      <div class="feed-item">
        <div class="between">
          <strong class="mono">${esc(it.session_id)}</strong>
          <span class="badge st-in_progress">${esc(it.claim_id || 'programme')}</span>
        </div>
        <div style="margin:6px 0">${esc(it.summary)}</div>
        <div class="muted mono" style="font-size:10.5px">${esc(it.model_id)} ${it.target_scope ? '· ' + esc(it.target_scope) : ''}</div>
      </div>
    `).join('') || '<div class="muted">No active intent broadcasts. Subagents announce intents via <code>mathdesk intent "..."</code> so concurrent peers never duplicate work.</div>';
  }

  document.getElementById('council-chat').innerHTML = cm.map(m => `
    <div class="chat-msg fam-${esc(m.model_family)}">
      <div class="between" style="margin-bottom:4px">
        <span class="mono" style="font-size:11px"><strong>${esc(m.sender)}</strong> <span class="muted">→ @${esc(m.target_models)}</span></span>
        <span class="muted mono" style="font-size:10px">${esc((m.created_at || '').slice(11,19))}Z</span>
      </div>
      <div>${esc(m.content)}</div>
    </div>
  `).join('') || '<div class="muted">No high-level council messages yet. Ask a question below across Claude, GPT, and Gemini.</div>';

  const ma = s.meandering_alerts || [];
  document.getElementById('meandering-alerts').innerHTML = ma.map(a => `
    <div class="feed-item" style="border-left:3px solid var(--coral)">
      <div class="between">
        <code class="mono" style="color:var(--coral)">${esc(a.kind)}</code>
        <span class="badge st-stale">${esc(a.claim_id)}</span>
      </div>
      <div class="muted" style="margin:5px 0">${esc(a.message)}</div>
      <button class="btn btn-sm" onclick="requestRedTeam('${esc(a.id)}','','${esc(a.claim_id)}','${esc(a.kind)}')">Queue Red-Team Critic (${esc(a.suggested_critic)})</button>
    </div>
  `).join('') || '<div class="muted">No meandering or tangent bloat detected. Critical path healthy.</div>';

  document.getElementById('strategy-proposals').innerHTML = sp.map(p => `
    <div class="feed-item">
      <div class="between">
        <strong style="font-size:13px">${esc(p.title)}</strong>
        <span class="badge st-${p.status === 'approved' ? 'signed_off' : (p.status === 'rejected' ? 'stale' : 'gate1_pass')}">${esc(p.status)}</span>
      </div>
      <div class="muted mono" style="margin:3px 0;font-size:10.5px">${esc(p.proposer_model)} · focus: ${esc(p.focus_claim_id || 'programme')}</div>
      <div style="font-size:12.5px;margin:6px 0">${esc(p.rationale)}</div>
      <div class="between">
        <span class="muted mono">${(p.proposed_claims||[]).length} sub-claims · ${(p.proposed_tasks||[]).length} tasks</span>
        ${p.status === 'proposed' ? `<div class="row"><button class="btn btn-sm" onclick="requestRedTeam('${esc(p.id)}','${esc(p.proposer_family)}','${esc(p.focus_claim_id || '')}','${esc(p.title)}')">Red-Team</button><button class="btn btn-sm" onclick="rejectProposal('${esc(p.id)}')">Reject</button><button class="btn btn-emerald btn-sm" onclick="approveProposal('${esc(p.id)}')">Approve & Spawn</button></div>` : ''}
      </div>
    </div>
  `).join('') || '<div class="muted">No strategy proposals yet. Ask your Strategist agents to propose a decomposition or pivot.</div>';

  document.getElementById('leases').innerHTML = s.active_leases.map(l => `
    <div class="feed-item">
      <div class="between">
        <strong class="mono">${esc(l.model_id)}</strong>
        <span class="badge st-in_progress">${esc(l.role)}</span>
      </div>
      <div class="muted mono" style="margin-top:4px">${esc(l.id)} · ${esc(l.agent_harness)} · task ${esc(l.task_id)}</div>
    </div>
  `).join('') || '<div class="muted">No active leases.</div>';

  document.getElementById('traces').innerHTML = s.recent_traces.slice(0, 4).map(t => `
    <div class="feed-item between">
      <span class="mono">${esc(t.run_id)}</span>
      <span class="muted mono">${t.event_count} events · ${esc((t.last_ts || '').slice(11,19))}Z</span>
    </div>
  `).join('') || '<div class="muted">No traces recorded yet.</div>';

  document.getElementById('patterns').innerHTML = Object.entries(m.failure_patterns || {}).map(
    ([k, v]) => `<span class="pill">${esc(k)}: ${v}</span>`
  ).join('') || '<span class="muted">No recurring patterns yet.</span>';

  document.getElementById('failures').innerHTML = s.failures.slice(0, 5).map(f => `
    <div class="feed-item">
      <div class="between">
        <code class="mono" style="color:var(--coral)">${esc(f.pattern_tag)}</code>
        <span class="muted mono">${esc(f.model_family)}</span>
      </div>
      <div style="margin-top:4px">${esc(f.strategy)}</div>
      <div class="muted" style="margin-top:3px"><strong>Breaks at:</strong> ${esc(f.breaks_at)}</div>
    </div>
  `).join('') || '<div class="muted">No dead ends logged yet.</div>';

  // Render Harness² 8-Component Grid + Task Recursion Log
  const h2 = s.harness2 || { components: [], steps: [] };
  const h2Comps = h2.components || [];
  const h2Steps = h2.steps || [];
  const h2Pill = document.getElementById('h2-summary-pill');
  if (h2Pill) h2Pill.textContent = `${h2Comps.length} components · ${h2Steps.length} recursion steps`;
  const h2Grid = document.getElementById('h2-components-grid');
  if (h2Grid) {
    h2Grid.innerHTML = h2Comps.map(c => `
      <button class="h2-card" onclick="inspectH2Component('${esc(c.name)}')">
        <div class="between">
          <strong class="mono" style="font-size:12px;color:var(--ink)">${esc(c.name)}</strong>
          <span class="muted mono" style="font-size:10px">${c.lines}L</span>
        </div>
        <div class="muted" style="font-size:11.5px;line-height:1.35">${esc(c.description)}</div>
      </button>
    `).join('');
  }
  const h2StepsEl = document.getElementById('h2-steps-list');
  if (h2StepsEl) {
    h2StepsEl.innerHTML = h2Steps.slice(0, 8).map(st => `
      <div class="feed-item">
        <div class="between">
          <span class="mono" style="font-size:11.5px"><strong>${esc(st.claim_id)}</strong> · <code>${esc(st.component)}</code> · ${esc(st.editor_model)}</span>
          <span class="badge st-${st.status === 'persisted' || st.status === 'composed' ? 'signed_off' : (st.status === 'probed_discard' ? 'stale' : 'gate1_pass')}">${esc(st.status)}</span>
        </div>
        <div class="muted" style="margin-top:4px;font-size:12px">${esc(st.rationale)}</div>
        ${st.probe_result ? `<div class="muted mono" style="margin-top:3px;font-size:10.5px">probe: ${esc(st.probe_result)}</div>` : ''}
      </div>
    `).join('') || '<div class="muted">No task-level Propose → Probe → Compose steps recorded yet. Agents can run <code>mathdesk h2 propose</code> / <code>probe</code> / <code>compose</code> or use MCP tools.</div>';
  }

  const sk = s.skillopt || { active: null, versions: [] };
  const skItems = (sk.versions || []).slice(0, 4).map(v => `
    <div class="feed-item clickable" onclick="inspectSkill('${esc(v.id)}')">
      <div class="between">
        <span class="mono"><strong>best_skill.md v${v.version}</strong> <span class="muted">(${v.ops_count} ops · ${v.delta_chars}ch)</span></span>
        <span class="badge st-${v.status === 'active' ? 'signed_off' : (v.status === 'candidate' ? 'gate1_pass' : 'open')}">${esc(v.status)}</span>
      </div>
      <div class="muted" style="margin:4px 0">${esc(v.rationale)}</div>
      <div class="between">
        <span class="muted mono">val: ${v.val_passed}/${v.val_total} · click to inspect diff</span>
        ${v.status === 'candidate' ? `<button class="btn btn-emerald btn-sm" onclick="event.stopPropagation(); promoteSkill('${esc(v.id)}')">Promote v${v.version}</button>` : ''}
        ${v.status === 'archived' ? `<button class="btn btn-sm" onclick="event.stopPropagation(); promoteSkill('${esc(v.id)}')">Rollback</button>` : ''}
      </div>
    </div>
  `).join('');
  document.getElementById('skillopt-panel').innerHTML = skItems || '<div class="muted">No SkillOpt versions yet.</div>';

  document.getElementById('patches').innerHTML = (s.harness_patches || []).slice(0, 4).map(p => `
    <div class="feed-item clickable" onclick="inspectPatch('${esc(p.id)}')">
      <div class="between">
        <code class="mono">${esc(p.id)}</code>
        <span class="badge st-${p.status === 'promoted' ? 'signed_off' : 'gate1_pass'}">${esc(p.status)}</span>
      </div>
      <div style="margin:5px 0">${esc(p.title)}</div>
      <div class="between">
        <span class="muted mono">${esc(p.target_file)} · inspect</span>
        ${p.status === 'proposed' && p.eval_passed ? `<button class="btn btn-emerald btn-sm" onclick="event.stopPropagation(); approvePatch('${p.id}')">Promote</button>` : ''}
      </div>
    </div>
  `).join('') || '<div class="muted">No harness patches proposed yet.</div>';
}

async function refresh() {
  const res = await fetch('/api/state');
  if (res.ok) renderState(await res.json());
  if (activeView === 'trace') await refreshAnalytics();
}

function roleColor(role) {
  return {
    author: '#34d399',
    reviewer: '#60a5fa',
    explorer: '#fbbf24',
    strategist: '#c084fc',
    policy_author: '#f87171',
    proof_writer: '#f1eee7'
  }[role] || '#94a3b8';
}

let timelineMode = 'subagent'; // 'subagent' | 'role' | 'family'
let timelineScale = 'seq'; // 'seq' (zero-overlap event order) | 'time' (wall-clock)
let latestTimelineLeases = [];

function setTimelineMode(m) {
  timelineMode = m;
  ['subagent', 'role', 'family'].forEach(k => {
    const el = document.getElementById('tl-mode-' + k);
    if (el) el.classList.toggle('active', k === m);
  });
  renderSwimlaneTimeline(latestTimelineLeases);
}

function setTimelineScale(sc) {
  timelineScale = sc;
  ['seq', 'time'].forEach(k => {
    const el = document.getElementById('tl-scale-' + k);
    if (el) el.classList.toggle('active', k === sc);
  });
  renderSwimlaneTimeline(latestTimelineLeases);
}

function toggleTimelineExpand() {
  const frame = document.getElementById('timeline-frame');
  if (!frame) return;
  const exp = frame.classList.toggle('expanded');
  frame.style.maxHeight = exp ? '100vh' : '540px';
  const btn = document.getElementById('tl-expand-btn');
  if (btn) btn.textContent = exp ? '✕' : '⤢';
}

async function refreshAnalytics() {
  const res = await fetch('/api/analytics');
  if (!res.ok) return;
  const a = await res.json();
  latestTimelineLeases = a.lease_timeline || [];
  document.getElementById('tb-trace').textContent = latestTimelineLeases.length;
  renderSwimlaneTimeline(latestTimelineLeases);
  renderReviewTriad(a.review_edges, a.model_totals);
  renderTrajectoryChart(a.trajectory);
  renderToolBreakdown(a.tool_categories, a.total_trace_events);
}

function renderSwimlaneTimeline(leases) {
  const svg = document.getElementById('svg-timeline');
  const pill = document.getElementById('timeline-span-pill');
  if (!leases || !leases.length) {
    svg.setAttribute('viewBox', '0 0 1120 140');
    svg.style.height = '140px';
    svg.innerHTML = '<text x="24" y="74" fill="#7d786d" font-family="JetBrains Mono" font-size="13">No leases recorded yet.</text>';
    pill.textContent = '0 runs';
    return;
  }
  const times = leases.map(l => new Date(l.created_at).getTime());
  const minT = Math.min(...times);
  const maxT = Math.max(...times, minT + 60000);
  const spanMins = Math.max(1, Math.round((maxT - minT) / 60000));
  const uniqueSess = new Set(leases.map(l => l.session_id || l.model_family)).size;
  pill.textContent = `${leases.length} runs · ${uniqueSess} sessions · ${spanMins} min`;

  // Build lanes according to selected mode
  let laneKeys = [];
  let laneLabel = {};
  let laneAccent = {};
  const famColors = { claude: '#fbbf24', gpt: '#34d399', gemini: '#60a5fa' };
  if (timelineMode === 'family') {
    laneKeys = ['claude', 'gpt', 'gemini'];
    laneKeys.forEach(k => { laneLabel[k] = k.toUpperCase(); laneAccent[k] = famColors[k] || '#94a3b8'; });
  } else if (timelineMode === 'role') {
    laneKeys = ['strategist', 'explorer', 'author', 'reviewer', 'policy_author', 'proof_writer'];
    const present = new Set(leases.map(l => l.role));
    laneKeys = laneKeys.filter(k => present.has(k) || ['strategist', 'explorer', 'author', 'reviewer'].includes(k));
    laneKeys.forEach(k => { laneLabel[k] = k.toUpperCase(); laneAccent[k] = roleColor(k); });
  } else {
    // Subagent session lanes: strategists first, then grouped by model family
    const sessMeta = {};
    leases.forEach(l => {
      const sid = l.session_id || l.model_family;
      if (!sessMeta[sid]) sessMeta[sid] = { sid, fam: l.model_family, isStrat: l.role === 'strategist', first: l.created_at };
      if (l.role === 'strategist') sessMeta[sid].isStrat = true;
    });
    const ordered = Object.values(sessMeta).sort((a, b) => {
      if (a.isStrat !== b.isStrat) return a.isStrat ? -1 : 1;
      if (a.fam !== b.fam) return a.fam.localeCompare(b.fam);
      return a.first.localeCompare(b.first);
    });
    laneKeys = ordered.map(o => o.sid);
    ordered.forEach(o => {
      laneLabel[o.sid] = o.sid.length > 18 ? o.sid.slice(0, 17) + '…' : o.sid;
      laneAccent[o.sid] = o.isStrat ? '#c084fc' : (famColors[o.fam] || '#94a3b8');
    });
  }

  const rowH = 34;
  const topPad = 14;
  const botPad = 26;
  const left = 166;
  const minStep = 66;
  const usableW = timelineScale === 'seq'
    ? Math.max(920, leases.length * minStep + 40)
    : 940;
  const totalW = left + usableW + 24;
  const totalH = Math.max(170, topPad + laneKeys.length * rowH + botPad);
  svg.setAttribute('viewBox', `0 0 ${totalW} ${totalH}`);
  svg.style.width = totalW + 'px';
  svg.style.minWidth = '100%';
  svg.style.height = totalH + 'px';

  const laneY = {};
  laneKeys.forEach((k, idx) => { laneY[k] = topPad + idx * rowH + rowH / 2; });

  let html = `
    <defs>
      <marker id="tl-fanout" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5" markerHeight="5" orient="auto">
        <path d="M 0 1 L 10 5 L 0 9 z" fill="rgba(192,132,252,0.75)" />
      </marker>
      <marker id="tl-fanin" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5" markerHeight="5" orient="auto">
        <path d="M 0 1 L 10 5 L 0 9 z" fill="rgba(96,165,250,0.8)" />
      </marker>
    </defs>
  `;

  laneKeys.forEach(k => {
    const y = laneY[k];
    html += `<rect x="${left}" y="${y - 13}" width="${usableW}" height="26" rx="6" fill="rgba(241,238,231,0.025)" stroke="rgba(241,238,231,0.08)" />`;
    html += `<circle cx="14" cy="${y}" r="3.5" fill="${laneAccent[k]}" />`;
    html += `<text x="24" y="${y + 3.5}" fill="#f1eee7" font-family="JetBrains Mono" font-size="10" font-weight="600">${esc(laneLabel[k])}</text>`;
  });

  // Compute node positions for fan-out / fan-in arcs (zero-overlap in 'seq' mode!)
  const nodes = leases.map((l, idx) => {
    const key = timelineMode === 'family' ? l.model_family : (timelineMode === 'role' ? l.role : (l.session_id || l.model_family));
    const y = laneY[key] ?? (topPad + rowH / 2);
    const t0 = new Date(l.created_at).getTime();
    const x = timelineScale === 'seq'
      ? (left + 10 + idx * minStep)
      : (left + ((t0 - minT) / (maxT - minT)) * (usableW - 62));
    return { ...l, idx, x, y, cx: x + 28, cy: y };
  });

  // Axis ticks
  const tickCount = Math.min(8, Math.max(4, Math.floor(usableW / 180)));
  for (let i = 0; i <= tickCount; i++) {
    const frac = i / tickCount;
    const tx = left + frac * usableW;
    let lbl = '';
    if (timelineScale === 'seq') {
      const nIdx = Math.min(nodes.length - 1, Math.round(frac * (nodes.length - 1)));
      lbl = nodes[nIdx] ? ('#' + (nIdx + 1) + ' · ' + nodes[nIdx].created_at.slice(11, 16) + 'Z') : '';
    } else {
      lbl = new Date(minT + frac * (maxT - minT)).toISOString().slice(11, 16) + 'Z';
    }
    html += `<line x1="${tx}" y1="${topPad}" x2="${tx}" y2="${totalH - botPad}" stroke="rgba(241,238,231,0.06)" stroke-dasharray="3 3" />`;
    html += `<text x="${tx}" y="${totalH - 8}" text-anchor="middle" fill="#7d786d" font-family="JetBrains Mono" font-size="9.5">${lbl}</text>`;
  }

  // Draw Fan-Out arcs (Strategist -> parallel author/explorer workers) & Fan-In arcs (Author/Explorer -> Reviewer on same claim)
  const lastStratByFam = {};
  const lastWorkerByClaim = {};
  nodes.forEach(n => {
    if (n.role === 'strategist') {
      lastStratByFam[n.model_family] = n;
    } else if (n.role === 'author' || n.role === 'explorer') {
      const st = lastStratByFam[n.model_family];
      if (st && st.y !== n.y) {
        const mx = (st.cx + n.cx) / 2;
        html += `<path d="M ${st.cx.toFixed(1)} ${st.cy.toFixed(1)} C ${mx.toFixed(1)} ${st.cy.toFixed(1)}, ${mx.toFixed(1)} ${n.cy.toFixed(1)}, ${n.x.toFixed(1)} ${n.cy.toFixed(1)}" fill="none" stroke="rgba(192,132,252,0.42)" stroke-width="1.4" stroke-dasharray="4 3" marker-end="url(#tl-fanout)" />`;
      }
      if (n.claim_id) lastWorkerByClaim[n.claim_id] = n;
    } else if (n.role === 'reviewer' && n.claim_id && lastWorkerByClaim[n.claim_id]) {
      const w = lastWorkerByClaim[n.claim_id];
      if (w.y !== n.y || Math.abs(w.cx - n.cx) > 20) {
        const mx = (w.cx + n.cx) / 2;
        html += `<path d="M ${(w.x + 56).toFixed(1)} ${w.cy.toFixed(1)} C ${mx.toFixed(1)} ${w.cy.toFixed(1)}, ${mx.toFixed(1)} ${n.cy.toFixed(1)}, ${n.x.toFixed(1)} ${n.cy.toFixed(1)}" fill="none" stroke="rgba(96,165,250,0.55)" stroke-width="1.6" marker-end="url(#tl-fanin)" />`;
      }
    }
  });

  // Draw lease nodes on top of arcs
  nodes.forEach(n => {
    const col = roleColor(n.role);
    const label = n.claim_id || n.role.slice(0, 5);
    html += `
      <g style="cursor:pointer" onclick="if('${esc(n.claim_id)}'){switchView('proof');selectClaim('${esc(n.claim_id)}');}">
        <title>${esc(n.session_id || n.model_id)} (${esc(n.model_id)}) · ${esc(n.role)} · ${esc(n.claim_id || '-')} · ${esc(n.status)} (${esc(n.created_at.slice(11,19))}Z)</title>
        <rect x="${n.x.toFixed(1)}" y="${n.y - 12}" width="56" height="24" rx="6" fill="#1b1b19" stroke="${col}" stroke-width="1.9" />
        <text x="${(n.x + 28).toFixed(1)}" y="${n.y + 3.5}" text-anchor="middle" fill="#f1eee7" font-family="JetBrains Mono" font-size="9" font-weight="600">${esc(label.slice(0,8))}</text>
      </g>
    `;
  });
  svg.innerHTML = html;
}

function renderReviewTriad(edges, totals) {
  const svg = document.getElementById('svg-triad');
  const pos = { claude: {x: 270, y: 54}, gpt: {x: 115, y: 215}, gemini: {x: 425, y: 215} };
  const colors = { claude: '#fbbf24', gpt: '#34d399', gemini: '#60a5fa' };
  let html = `
    <defs>
      <marker id="tri-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
        <path d="M 0 1 L 10 5 L 0 9 z" fill="rgba(241,238,231,0.55)" />
      </marker>
    </defs>
  `;
  (edges || []).forEach(e => {
    const a = pos[e.author], b = pos[e.reviewer];
    if (!a || !b || e.author === e.reviewer) return;
    const mx = (a.x + b.x) / 2 + (a.y - b.y) * 0.14;
    const my = (a.y + b.y) / 2 + (b.x - a.x) * 0.14;
    html += `<path d="M ${a.x} ${a.y} Q ${mx} ${my} ${b.x} ${b.y}" fill="none" stroke="rgba(241,238,231,0.35)" stroke-width="${Math.min(5, 1.5 + e.count * 0.6)}" marker-end="url(#tri-arrow)" />`;
    html += `<rect x="${mx - 22}" y="${my - 10}" width="44" height="18" rx="9" fill="#141413" stroke="rgba(241,238,231,0.22)" />`;
    html += `<text x="${mx}" y="${my + 3}" text-anchor="middle" fill="#f1eee7" font-family="JetBrains Mono" font-size="10">${e.count} rev</text>`;
  });
  Object.entries(pos).forEach(([fam, p]) => {
    const st = (totals || {})[fam] || { authored: 0, reviewed: 0 };
    html += `
      <circle cx="${p.x}" cy="${p.y}" r="36" fill="#1b1b19" stroke="${colors[fam]}" stroke-width="2.5" />
      <text x="${p.x}" y="${p.y - 3}" text-anchor="middle" fill="#f1eee7" font-family="JetBrains Mono" font-size="11.5" font-weight="700">${fam.toUpperCase()}</text>
      <text x="${p.x}" y="${p.y + 13}" text-anchor="middle" fill="#b5b0a4" font-family="JetBrains Mono" font-size="9">${st.authored}A · ${st.reviewed}R</text>
    `;
  });
  svg.innerHTML = html;
}

function renderTrajectoryChart(traj) {
  const svg = document.getElementById('svg-trajectory');
  if (!traj || !traj.length) {
    svg.innerHTML = '<text x="24" y="130" fill="#7d786d" font-family="JetBrains Mono" font-size="12">No review/failure trajectory data yet.</text>';
    return;
  }
  const padL = 42, padR = 20, padT = 22, padB = 34, w = 540, h = 270;
  const maxY = Math.max(5, ...traj.map(p => Math.max(p.reviews, p.failures)));
  const xOf = (i) => padL + (i / Math.max(1, traj.length - 1)) * (w - padL - padR);
  const yOf = (v) => (h - padB) - (v / maxY) * (h - padT - padB);

  const revPts = traj.map((p, i) => `${xOf(i).toFixed(1)},${yOf(p.reviews).toFixed(1)}`).join(' ');
  const failPts = traj.map((p, i) => `${xOf(i).toFixed(1)},${yOf(p.failures).toFixed(1)}`).join(' ');

  let html = `
    <line x1="${padL}" y1="${h - padB}" x2="${w - padR}" y2="${h - padB}" stroke="rgba(241,238,231,0.2)" />
    <line x1="${padL}" y1="${padT}" x2="${padL}" y2="${h - padB}" stroke="rgba(241,238,231,0.2)" />
    <text x="${padL - 8}" y="${padT + 4}" text-anchor="end" fill="#7d786d" font-family="JetBrains Mono" font-size="10">${maxY}</text>
    <text x="${padL - 8}" y="${h - padB + 4}" text-anchor="end" fill="#7d786d" font-family="JetBrains Mono" font-size="10">0</text>
    <polyline fill="none" stroke="#34d399" stroke-width="2.5" points="${revPts}" />
    <polyline fill="none" stroke="#f87171" stroke-width="2" stroke-dasharray="4 3" points="${failPts}" />
    <text x="${w - padR}" y="16" text-anchor="end" fill="#34d399" font-family="JetBrains Mono" font-size="10">● Gate 2 Reviews (${traj[traj.length-1].reviews})</text>
    <text x="${w - padR - 155}" y="16" text-anchor="end" fill="#f87171" font-family="JetBrains Mono" font-size="10">--- Dead Ends (${traj[traj.length-1].failures})</text>
    <text x="${w / 2}" y="${h - 8}" text-anchor="middle" fill="#7d786d" font-family="JetBrains Mono" font-size="10">Chronological Events (${traj.length} total)</text>
  `;
  svg.innerHTML = html;
}

function renderToolBreakdown(cats, total) {
  document.getElementById('trace-events-total').textContent = `${total} trace events`;
  const entries = Object.entries(cats || {}).sort((a, b) => b[1] - a[1]);
  const maxV = Math.max(1, ...entries.map(e => e[1]));
  document.getElementById('tool-breakdown').innerHTML = entries.map(([k, v]) => `
    <div style="margin-bottom:10px">
      <div class="between mono" style="font-size:11.5px;margin-bottom:4px">
        <span>${esc(k)}</span>
        <span class="muted">${v} (${Math.round((v / Math.max(1, total)) * 100)}%)</span>
      </div>
      <div style="height:8px;background:#0c0c0b;border:1px solid var(--hairline);border-radius:999px;overflow:hidden">
        <div style="height:100%;width:${Math.round((v / maxV) * 100)}%;background:var(--cobalt);border-radius:999px"></div>
      </div>
    </div>
  `).join('') || '<div class="muted">No trace events recorded yet.</div>';
}

refresh().then(() => {
  if (!selectedClaimId) {
    fetch('/api/state').then(r => r.json()).then(s => {
      const ready = s.claims.find(c => c.status === 'gate2_pass') || s.claims[0];
      if (ready) selectClaim(ready.id);
    });
  }
});

const es = new EventSource('/api/events');
es.onmessage = (ev) => { try { renderState(JSON.parse(ev.data)); } catch {} };

// Wire smooth drag-to-pan and wheel-to-zoom on Proof DAG viewport
(function initDagPanZoom() {
  const vp = document.getElementById('graph-viewport');
  if (!vp) return;
  vp.addEventListener('wheel', (e) => {
    e.preventDefault();
    dagZoom(e.deltaY < 0 ? 1.12 : 0.89);
  }, { passive: false });
  vp.addEventListener('mousedown', (e) => {
    if (e.target.closest('.graph-controls')) return;
    dagDragging = true; dagMoved = false;
    dagStartX = e.clientX; dagStartY = e.clientY;
  });
  window.addEventListener('mousemove', (e) => {
    if (!dagDragging) return;
    const dx = e.clientX - dagStartX, dy = e.clientY - dagStartY;
    if (Math.abs(dx) > 3 || Math.abs(dy) > 3) dagMoved = true;
    dagPanX += dx; dagPanY += dy;
    dagStartX = e.clientX; dagStartY = e.clientY;
    applyDagTransform();
  });
  window.addEventListener('mouseup', () => { dagDragging = false; setTimeout(() => { dagMoved = false; }, 30); });
  window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      const wrap = document.getElementById('graph-svg-wrap');
      if (wrap && wrap.classList.contains('expanded')) toggleDagExpand();
    }
  });
})();
</script>
</body>
</html>
"""


def create_app(config: ProjectConfig | None = None) -> FastAPI:
    startup_cfg = config or load_config()
    try:
        register_project(startup_cfg)
    except OSError:
        pass

    # Restore last active project across restarts; if it was deleted, fall back to Global Hub (L0)
    initial_cfg = startup_cfg
    start_in_hub = False
    if config is None:
        last_slug = load_last_project_slug()
        if last_slug:
            restored = find_registered_project_config(last_slug)
            if restored is not None:
                initial_cfg = restored
            else:
                start_in_hub = True
    else:
        last_slug = load_last_project_slug()
        if last_slug and last_slug != startup_cfg.project_slug:
            restored = find_registered_project_config(last_slug)
            if restored is not None:
                initial_cfg = restored
            else:
                start_in_hub = True

    active: dict[str, Any] = {
        "cfg": initial_cfg,
        "db": DeskDB(initial_cfg.db_path, strict_cross_model=initial_cfg.strict_cross_model_review),
        "start_in_hub": start_in_hub,
    }
    app = FastAPI(title=f"MathDesk · {initial_cfg.project_name}")

    def _cur() -> tuple[ProjectConfig, DeskDB]:
        return active["cfg"], active["db"]

    def snapshot() -> dict[str, Any]:
        cfg, db = _cur()
        active_evals = (
            sorted(p.name for p in cfg.evals_dir.glob("test_*.py"))
            if cfg.evals_dir.is_dir()
            else []
        )
        cand_dir = cfg.evals_dir / "candidates"
        cand_evals = (
            sorted(p.name for p in cand_dir.glob("test_*.py"))
            if cand_dir.is_dir()
            else []
        )
        return {
            "project_name": cfg.project_name,
            "project_slug": cfg.project_slug,
            "start_in_hub": bool(active.get("start_in_hub", False)),
            "mode": cfg.mode,
            "harness_version": cfg.harness_version,
            "claims": db.list_claims(),
            "tasks": db.list_tasks(),
            "active_leases": db.get_active_leases(),
            "active_intents": db.list_active_intents(),
            "agent_sessions": db.list_agent_sessions(),
            "lts_leases": list_lts_leases(db),
            "hierarchy": list_hierarchical_summary(cfg, db),
            "harness2": get_harness2_overview(cfg, db),
            "failures": db.list_failures(),
            "harness_patches": list_harness_patches(db),
            "skillopt": {
                "active": ensure_best_skill(cfg, db),
                "versions": list_skill_versions(db),
            },
            "council_messages": list_council_messages(db),
            "strategy_proposals": list_strategy_proposals(db),
            "role_affinity": compute_role_affinity(cfg, db),
            "takeover_suggestions": detect_takeover_suggestions(cfg, db),
            "meandering_alerts": detect_meandering_alerts(cfg, db),
            "eval_files": {"active": active_evals, "candidates": cand_evals},
            "metrics": db.get_metrics_summary(),
            "recent_traces": list_recent_traces(cfg.traces_dir, limit=10),
        }

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        return DASHBOARD_HTML

    @app.get("/api/hub")
    async def get_hub_overview() -> dict[str, Any]:
        cfg, _ = _cur()
        return {
            "active_project_slug": cfg.project_slug,
            "projects": list_registered_projects(active_config=cfg),
            "global_harness": get_global_harness_overview(),
            "domains": list_global_domains(),
        }

    @app.post("/api/hub/select")
    async def select_hub_project(body: dict[str, Any]) -> dict[str, Any]:
        nonlocal cfg, db
        slug = str(body.get("slug", "")).strip()
        new_cfg = resolve_project_config(slug, active["cfg"])
        new_db = DeskDB(new_cfg.db_path, strict_cross_model=new_cfg.strict_cross_model_review)
        active["cfg"] = new_cfg
        active["db"] = new_db
        active["start_in_hub"] = False
        cfg = new_cfg
        db = new_db
        try:
            save_last_project_slug(new_cfg.project_slug)
        except OSError:
            pass
        return {"selected": new_cfg.project_slug, "project_name": new_cfg.project_name, "mode": new_cfg.mode}

    @app.get("/api/state")
    async def get_state() -> dict[str, Any]:
        return snapshot()

    cfg = initial_cfg
    db = active["db"]

    @app.get("/api/analytics")
    async def get_analytics() -> dict[str, Any]:
        conn = db._connect()
        try:
            leases = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT l.id, l.session_id, l.model_id, l.model_family, l.role, l.status, l.created_at, t.claim_id, t.title
                    FROM leases l LEFT JOIN tasks t ON l.task_id = t.id
                    ORDER BY l.created_at ASC
                    """
                ).fetchall()
            ]
            reviews = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, claim_id, reviewer_family, verdict, created_at FROM reviews ORDER BY created_at ASC"
                ).fetchall()
            ]
            failures = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, claim_id, model_family, pattern_tag, created_at FROM failures ORDER BY created_at ASC"
                ).fetchall()
            ]
            authors_by_claim = {}
            for r in conn.execute(
                "SELECT claim_id, model_family FROM provenance WHERE action = 'author_submit' ORDER BY created_at ASC"
            ).fetchall():
                if r["claim_id"]:
                    authors_by_claim[r["claim_id"]] = r["model_family"]
        finally:
            conn.close()

        # Cross-model review edges (author -> reviewer)
        edge_counts: dict[tuple[str, str], int] = {}
        model_totals = {m: {"authored": 0, "reviewed": 0} for m in ("claude", "gpt", "gemini")}
        for l in leases:
            fam = l["model_family"]
            if fam in model_totals and l["role"] == "author":
                model_totals[fam]["authored"] += 1
        for rv in reviews:
            rf = rv["reviewer_family"]
            if rf in model_totals:
                model_totals[rf]["reviewed"] += 1
            af = authors_by_claim.get(rv["claim_id"])
            if af and rf and af != rf:
                edge_counts[(af, rf)] = edge_counts.get((af, rf), 0) + 1
        review_edges = [
            {"author": a, "reviewer": r, "count": c} for (a, r), c in sorted(edge_counts.items())
        ]

        # Cumulative trajectory of Gate 2 reviews vs dead-end failures
        events = [("review", r["created_at"]) for r in reviews] + [("failure", f["created_at"]) for f in failures]
        events.sort(key=lambda x: x[1])
        rev_cum = 0
        fail_cum = 0
        trajectory = []
        for kind, ts in events:
            if kind == "review":
                rev_cum += 1
            else:
                fail_cum += 1
            trajectory.append({"ts": ts, "reviews": rev_cum, "failures": fail_cum})

        # Tool-use breakdown from .mathdesk/traces/*.jsonl
        tool_cats: dict[str, int] = {}
        total_events = 0
        if cfg.traces_dir.is_dir():
            for tf in cfg.traces_dir.glob("*.jsonl"):
                for line in tf.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if not line.strip():
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    total_events += 1
                    et = ev.get("event", "")
                    cmd = str(ev.get("command", ""))
                    if et == "guard_block":
                        cat = "Guardrail Blocks"
                    elif et == "bootstrap":
                        cat = "Desk Bootstraps"
                    elif et == "blind_submitted":
                        cat = "Sealed Blind Reconstructions"
                    elif "lake" in cmd or "lean" in cmd:
                        cat = "Lean 4 / Lake Verification"
                    elif "python" in cmd or "sat" in cmd.lower() or "emfit" in cmd.lower():
                        cat = "Python / SAT / Numerical"
                    elif "git " in cmd or "gh " in cmd:
                        cat = "Git / GitHub PR Ops"
                    elif "mathdesk " in cmd:
                        cat = "MathDesk Coordination CLI"
                    else:
                        cat = f"Tool: {ev.get('tool') or et or 'other'}"
                    tool_cats[cat] = tool_cats.get(cat, 0) + 1

        return {
            "lease_timeline": leases,
            "review_edges": review_edges,
            "model_totals": model_totals,
            "trajectory": trajectory,
            "tool_categories": tool_cats,
            "total_trace_events": total_events,
        }

    def _obsidian_uri_for_path(p: Path) -> str:
        # Compute path relative to the Obsidian vault root (e.g. ~/Vaults/<vault>)
        vault_root = Path.home() / "Vaults" / cfg.vault_name
        try:
            rel = p.resolve().relative_to(vault_root.resolve()).with_suffix("")
            file_arg = str(rel)
        except ValueError:
            file_arg = p.stem
        return f"obsidian://open?vault={quote(cfg.vault_name)}&file={quote(file_arg)}"

    @app.get("/api/claims/{claim_id}")
    async def get_claim_detail(claim_id: str) -> dict[str, Any]:
        claim = db.get_claim(claim_id)
        if not claim:
            raise HTTPException(status_code=404, detail=f"Claim {claim_id} not found")
        md = ""
        obs_url = ""
        if claim["file_path"] and Path(claim["file_path"]).is_file():
            p = Path(claim["file_path"])
            md = p.read_text(encoding="utf-8")
            obs_url = _obsidian_uri_for_path(p)
        return {"claim": claim, "markdown": md, "obsidian_url": obs_url}

    @app.post("/api/claims/{claim_id}/open-obsidian")
    async def open_claim_in_obsidian(claim_id: str) -> dict[str, Any]:
        claim = db.get_claim(claim_id)
        if not claim or not claim["file_path"] or not Path(claim["file_path"]).is_file():
            raise HTTPException(status_code=404, detail=f"Claim file not found for {claim_id}")
        uri = _obsidian_uri_for_path(Path(claim["file_path"]))
        subprocess.Popen(["open", uri])
        return {"opened": True, "uri": uri}

    @app.post("/api/claims/{claim_id}/signoff")
    async def signoff_claim(claim_id: str) -> dict[str, Any]:
        try:
            claim = db.human_signoff(claim_id)
        except (KeyError, PermissionError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        sync_claim_note_from_db(cfg, db, claim_id)
        sync_all_views(cfg, db)
        return {"signed_off": True, "claim": claim}

    @app.get("/api/evals/file/{filename}")
    async def get_eval_file(filename: str) -> dict[str, Any]:
        safe_name = Path(filename).name
        active_path = cfg.evals_dir / safe_name
        cand_path = cfg.evals_dir / "candidates" / safe_name
        if active_path.is_file():
            path, kind = active_path, "active"
        elif cand_path.is_file():
            path, kind = cand_path, "candidate"
        else:
            raise HTTPException(status_code=404, detail=f"Eval file not found: {safe_name}")
        content = path.read_text(encoding="utf-8")
        # Extract top docstring as plain-English explanation
        explanation = "Automated pytest regression eval enforcing project harness invariants."
        if content.startswith('"""') or content.startswith("'''"):
            quote_tok = content[:3]
            end = content.find(quote_tok, 3)
            if end != -1:
                explanation = content[3:end].strip()
        return {
            "filename": safe_name,
            "kind": kind,
            "path": str(path.relative_to(cfg.repo_path)),
            "explanation": explanation,
            "content": content,
        }

    @app.get("/api/skillopt/{skill_id}")
    async def get_skillopt_detail(skill_id: str) -> dict[str, Any]:
        for v in list_skill_versions(db):
            if v["id"] == skill_id:
                return v
        raise HTTPException(status_code=404, detail=f"SkillOpt version not found: {skill_id}")

    @app.get("/api/patches/{patch_id}")
    async def get_patch_detail(patch_id: str) -> dict[str, Any]:
        for p in list_harness_patches(db):
            if p["id"] == patch_id:
                f = cfg.repo_path / p["target_file"]
                return {
                    "patch": p,
                    "file_content": f.read_text(encoding="utf-8") if f.is_file() else "",
                }
        raise HTTPException(status_code=404, detail=f"Harness patch not found: {patch_id}")

    @app.post("/api/patches/{patch_id}/approve")
    async def approve_patch_endpoint(patch_id: str) -> dict[str, Any]:
        try:
            return approve_harness_patch(cfg, db, patch_id)
        except (KeyError, PermissionError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/patches/{patch_id}/reject")
    async def reject_patch_endpoint(patch_id: str) -> dict[str, Any]:
        try:
            return reject_harness_patch(db, patch_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/evolve/scan")
    async def evolve_scan_endpoint() -> dict[str, Any]:
        proposed = scan_and_propose_patches(cfg, db, min_occurrences=1)
        return {"proposed": proposed}

    @app.post("/api/evals/run")
    async def run_evals_endpoint() -> dict[str, Any]:
        res = run_eval_suite(cfg, db, tier="dashboard")
        sync_all_views(cfg, db)
        return res

    @app.post("/api/evals/promote/{filename}")
    async def promote_eval_endpoint(filename: str) -> dict[str, Any]:
        try:
            dst = promote_candidate_eval(cfg, filename)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"promoted": dst.name}

    @app.post("/api/skillopt/reflect")
    async def skillopt_reflect_endpoint() -> dict[str, Any]:
        cand = reflect_and_propose_from_failures(cfg, db)
        return {"candidate": cand}

    @app.post("/api/skillopt/{skill_id}/promote")
    async def skillopt_promote_endpoint(skill_id: str) -> dict[str, Any]:
        try:
            return promote_skill_version(cfg, db, skill_id)
        except (KeyError, PermissionError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/skillopt/{skill_id}/rollback")
    async def skillopt_rollback_endpoint(skill_id: str) -> dict[str, Any]:
        try:
            return rollback_skill_version(cfg, db, skill_id)
        except (KeyError, PermissionError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/council/messages")
    async def post_council_endpoint(body: CouncilPostBody) -> dict[str, Any]:
        try:
            return post_council_message(
                cfg,
                db,
                sender=body.sender,
                content=body.content,
                target_models=body.target_models,
                claim_id=body.claim_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/council/proposals/{proposal_id}/approve")
    async def approve_proposal_endpoint(proposal_id: str) -> dict[str, Any]:
        try:
            return approve_strategy_proposal(cfg, db, proposal_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/council/proposals/{proposal_id}/reject")
    async def reject_proposal_endpoint(proposal_id: str) -> dict[str, Any]:
        try:
            return reject_strategy_proposal(cfg, db, proposal_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/council/red-team")
    async def red_team_endpoint(body: dict[str, Any]) -> dict[str, Any]:
        task = queue_red_team_critic(
            cfg,
            db,
            str(body.get("proposal_id", "DRIFT")),
            proposer_family=str(body.get("proposer_family", "")),
            focus_claim_id=body.get("focus_claim_id") or None,
            title=str(body.get("title", "")),
        )
        return {"queued": True, "task": task}

    @app.post("/api/council/queue-strategist")
    async def queue_strategist_endpoint(body: dict[str, Any] | None = None) -> dict[str, Any]:
        cid = (body or {}).get("claim_id")
        title = (
            f"High-level Strategist review for {cid} (decomposition / pivot / next move)"
            if cid
            else "High-level Strategist review of programme frontier"
        )
        task = db.create_task(role="strategist", title=title, claim_id=cid, priority=95)
        sync_all_views(cfg, db)
        return {"queued": True, "task": task}

    @app.post("/api/router/takeover")
    async def accept_takeover_endpoint(body: dict[str, Any]) -> dict[str, Any]:
        return accept_takeover(
            cfg,
            db,
            claim_id=str(body["claim_id"]),
            stalled_model=str(body["stalled_model"]),
            suggested_role=str(body.get("suggested_role", "explorer")),
        )

    @app.post("/api/agents/{session_id}/role")
    async def set_agent_role_endpoint(session_id: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return db.set_agent_pinned_role(session_id, str(body.get("pinned_role", "auto")))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/tasks")
    async def create_task_endpoint(body: dict[str, Any]) -> dict[str, Any]:
        task = db.create_task(
            role=str(body.get("role", "explorer")),
            title=str(body["title"]),
            claim_id=body.get("claim_id") or None,
            priority=int(body.get("priority", 80)),
        )
        sync_all_views(cfg, db)
        return {"created": True, "task": task}

    @app.post("/api/tasks/{task_id}/cancel")
    async def cancel_task_endpoint(task_id: str) -> dict[str, Any]:
        with db.transaction() as conn:
            conn.execute("UPDATE tasks SET status = 'cancelled' WHERE id = ? AND status = 'open'", (task_id,))
        sync_all_views(cfg, db)
        return {"cancelled": True, "task_id": task_id}

    @app.post("/api/manuscript/compile")
    async def compile_manuscript_endpoint() -> dict[str, Any]:
        md_path, tex_path = compile_proof_manuscript(cfg, db, include_unsigned=False)
        return {"markdown_path": str(md_path), "tex_path": str(tex_path)}

    @app.post("/api/hierarchy/distill")
    async def distill_hierarchy_endpoint() -> dict[str, Any]:
        return distill_learnings(cfg, db)

    @app.get("/api/h2/component/{component}")
    async def get_h2_component_endpoint(component: str, claim_id: str | None = None) -> dict[str, Any]:
        cur_cfg, _ = _cur()
        if component not in HARNESS2_COMPONENTS:
            raise HTTPException(status_code=404, detail=f"Unknown Harness² component: {component}")
        eff = load_effective_harness(cur_cfg, claim_id=claim_id)
        rel, desc = HARNESS2_COMPONENTS[component]
        return {
            "component": component,
            "file": rel,
            "description": desc,
            "scope": eff["scope"],
            "claim_id": eff["claim_id"],
            "content": eff["components"].get(component, ""),
            "scripts": eff["scripts"] if component == "scripts" else [],
        }

    @app.get("/api/h2/layered/{component}")
    async def get_h2_layered_endpoint(component: str, claim_id: str | None = None) -> dict[str, Any]:
        cur_cfg, _ = _cur()
        if component not in HARNESS2_COMPONENTS:
            raise HTTPException(status_code=404, detail=f"Unknown Harness² component: {component}")
        return get_layered_component(cur_cfg, component, claim_id=claim_id)

    @app.get("/api/h2/task/{claim_id}")
    async def get_h2_task_endpoint(claim_id: str) -> dict[str, Any]:
        cur_cfg, cur_db = _cur()
        return get_task_harness_overview(cur_cfg, cur_db, claim_id)

    @app.post("/api/h2/reflect")
    async def h2_reflect_endpoint(body: dict[str, Any] | None = None) -> dict[str, Any]:
        cur_cfg, cur_db = _cur()
        cid = (body or {}).get("claim_id")
        return reflect_to_persistent_harness(cur_cfg, cur_db, claim_id=cid)

    @app.post("/api/h2/promote-global")
    async def h2_promote_global_endpoint(body: dict[str, Any] | None = None) -> dict[str, Any]:
        cur_cfg, cur_db = _cur()
        comp = (body or {}).get("component")
        return promote_project_to_global_harness(cur_cfg, cur_db, component=comp)

    @app.post("/api/lts/pull")
    async def lts_pull_endpoint(body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            return pull_next_problem(
                cfg,
                db,
                problem_id=(body or {}).get("problem_id"),
                domain_tag=str((body or {}).get("domain_tag", "general")),
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/lts/beat")
    async def lts_beat_endpoint() -> dict[str, Any]:
        return {"results": heartbeat_all_lts_leases(cfg, db)}

    @app.post("/api/lts/{problem_id}/escalate")
    async def lts_escalate_endpoint(problem_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = body or {}
        try:
            return escalate_lts_problem(
                cfg,
                db,
                problem_id,
                stuck_model=str(payload.get("stuck_model") or "human"),
                reason=str(payload.get("reason") or "Escalated from dashboard for cross-model assist."),
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/events")
    async def sse_events() -> StreamingResponse:
        async def gen():
            while True:
                yield f"data: {json.dumps(snapshot())}\n\n"
                await asyncio.sleep(2.0)

        return StreamingResponse(gen(), media_type="text/event-stream")

    return app
