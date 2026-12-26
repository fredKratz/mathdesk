"""Core domain enums and helpers for MathDesk."""

from __future__ import annotations

from enum import StrEnum


class Role(StrEnum):
    AUTHOR = "author"
    REVIEWER = "reviewer"
    POLICY_AUTHOR = "policy_author"
    EXPLORER = "explorer"
    PROOF_WRITER = "proof_writer"
    HARNESS_OPTIMIZER = "harness_optimizer"
    STRATEGIST = "strategist"


# Reviews of a statement's translation, made before a proof exists: they never grant Gate 2.
TRANSLATION_CHECK_LABEL = "Translation fidelity check"


class ClaimStatus(StrEnum):
    OPEN = "open"
    EXPLORATORY = "exploratory"
    IN_PROGRESS = "in_progress"
    GATE1_PASS = "gate1_pass"
    GATE2_PASS = "gate2_pass"
    SIGNED_OFF = "signed_off"
    STALE = "stale"


class TaskStatus(StrEnum):
    OPEN = "open"
    LEASED = "leased"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    BLOCKED = "blocked"
    BLOCKED_NEEDS_STRATEGY = "blocked_needs_strategy"


class TaskSubkind(StrEnum):
    DEFAULT = ""
    TACTIC_FIX = "tactic_fix"
    FORMALIZE = "formalize"
    EXPERIMENT = "experiment"
    LIT_CHECK = "lit_check"
    CI = "ci"
    TOOLCHAIN = "toolchain"
    MANUSCRIPT = "manuscript"
    GATE2 = "gate2"
    PLAN = "plan"
    UNBLOCK = "unblock"


class Verdict(StrEnum):
    PASS = "pass"
    PASS_WITH_FINDINGS = "pass_with_findings"
    CHANGES_REQUESTED = "changes_requested"
    INCONCLUSIVE = "inconclusive"


def normalize_model_family(model_id: str) -> str:
    """Map an arbitrary model identifier to its canonical family for independence checks."""
    low = model_id.strip().lower()
    if any(tok in low for tok in ("gpt", "codex", "o1", "o3", "o4", "openai", "astra")):
        return "gpt"
    if any(tok in low for tok in ("claude", "opus", "sonnet", "haiku", "anthropic")):
        return "claude"
    if any(tok in low for tok in ("gemini", "google", "deepmind", "neon", "carbon", "helium")):
        return "gemini"
    return low.split("-")[0] if low else "unknown"
