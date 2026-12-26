"""Layer 2 Frozen Benchmark Counterfactual Replay Harness for MathDesk Routing Policies.

Compares `baseline_always_frontier`, `cascade_v1`, and `claude_sticky_v2` across a fixed
30-task suite (10 tactic_fix, 10 formalize, 5 experiment, 5 stuck/frontier) and reports:
  - Gate 1 Pass Rate
  - Codex 5h-Window Burn (% reduction vs baseline)
  - Cache-Adjusted Tokens per Verified Claim
  - Prompt Cache Hit Ratio
  - Escalation Precision
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from mathdesk.learning.router import get_policy_candidates
from mathdesk.models import normalize_model_family

BENCH_FILE = Path(__file__).resolve().parent / "tasks.json"

# Relative token-cost multiplier per tier (lower tiers abort early on same_error_cap)
TIER_BURN_FACTOR = {1: 0.45, 2: 0.75, 3: 1.0}


def replay_policy(policy_name: str, tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministically replay a routing policy against frozen historical tasks."""
    passed = 0
    total = len(tasks)
    codex_tokens_5h = 0.0
    total_effective_tokens = 0.0
    total_input_tokens = 0.0
    total_cached_tokens = 0.0
    escalations_total = 0
    escalations_solved = 0

    for t in tasks:
        role = t["role"]
        subkind = t.get("subkind", "")
        min_tier = int(t["min_tier_to_solve"])
        base_in = float(t["base_tokens_in"])
        base_out = float(t["base_tokens_out"])
        cache_ratio = float(t["cacheable_ratio"])

        max_tiers = 1 if policy_name == "baseline_always_frontier" else 3
        prev_provider = ""
        solved = False

        for tier in range(1, max_tiers + 1):
            specs = get_policy_candidates(role, subkind, tier, policy_name=policy_name)
            chosen_spec = specs[0]
            provider = normalize_model_family(chosen_spec.split(":")[0])

            # Warm prefix cache preserved via static [Repo Rules] -> [Statement.lean] ordering
            # and sticky provider affinity; cross-provider handoff pays only a 1-turn cold-start penalty (~12%)
            effective_cache_ratio = cache_ratio if (tier == 1 or provider == prev_provider) else cache_ratio * 0.88
            factor = 1.0 if policy_name == "baseline_always_frontier" else TIER_BURN_FACTOR.get(tier, 1.0)
            tok_in = base_in * factor
            tok_cached = tok_in * effective_cache_ratio
            tok_out = base_out * factor
            eff_toks = (tok_in - 0.9 * tok_cached) + tok_out

            total_input_tokens += tok_in
            total_cached_tokens += tok_cached
            total_effective_tokens += eff_toks
            if provider == "gpt":
                codex_tokens_5h += eff_toks

            # Baseline runs frontier at Tier 1 (equivalent capability to Tier 3)
            effective_capability = 3 if policy_name == "baseline_always_frontier" else tier
            if tier >= 2:
                escalations_total += 1
            if effective_capability >= min_tier:
                solved = True
                passed += 1
                if tier >= 2:
                    escalations_solved += 1
                break
            prev_provider = provider

    pass_rate = passed / total if total else 0.0
    tokens_per_claim = total_effective_tokens / max(1, passed)
    cache_hit_ratio = total_cached_tokens / max(1.0, total_input_tokens)
    esc_precision = (escalations_solved / escalations_total) if escalations_total else 1.0

    return {
        "policy": policy_name,
        "total_tasks": total,
        "passed": passed,
        "gate1_pass_rate": round(pass_rate, 4),
        "codex_5h_tokens": int(codex_tokens_5h),
        "tokens_per_verified_claim": int(tokens_per_claim),
        "prompt_cache_hit_ratio": round(cache_hit_ratio, 4),
        "escalation_precision": round(esc_precision, 4),
    }


def run_benchmark(bench_path: Path = BENCH_FILE) -> dict[str, Any]:
    tasks = json.loads(bench_path.read_text(encoding="utf-8"))
    policies = ("baseline_always_frontier", "cascade_v1", "claude_sticky_v2")
    results = {p: replay_policy(p, tasks) for p in policies}
    base_codex = max(1, results["baseline_always_frontier"]["codex_5h_tokens"])
    for p, r in results.items():
        r["codex_5h_reduction_pct"] = round(100.0 * (1.0 - r["codex_5h_tokens"] / base_codex), 2)
    return {"suite": str(bench_path), "task_count": len(tasks), "results": results}


if __name__ == "__main__":
    summary = run_benchmark()
    print(json.dumps(summary, indent=2))
    # Verify RFC targets on cascade_v1
    base = summary["results"]["baseline_always_frontier"]
    c1 = summary["results"]["cascade_v1"]
    assert c1["gate1_pass_rate"] >= base["gate1_pass_rate"], "Gate 1 pass rate regressed!"
    assert c1["codex_5h_reduction_pct"] >= 60.0, f"Codex reduction below 60%: {c1['codex_5h_reduction_pct']}%"
    assert c1["prompt_cache_hit_ratio"] >= 0.70, f"Cache hit ratio below 70%: {c1['prompt_cache_hit_ratio']}"
    assert c1["escalation_precision"] >= 0.50, f"Escalation precision below 50%: {c1['escalation_precision']}"
    sys.exit(0)
