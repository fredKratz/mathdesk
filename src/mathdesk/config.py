"""Project configuration for MathDesk."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field


class ProjectConfig(BaseModel):
    project_name: str
    project_slug: str
    repo_root: str
    vault_project_dir: str
    vault_name: str = "Personal"
    mode: Literal["research", "lefttosolve"] = "research"
    verifier_mode: Literal["lean4", "python-only", "custom"] = "lean4"
    lean_files: list[str] = Field(default_factory=list)
    pinned_statement_file: str = "ci/statement.txt"
    # Gate 1 for one claim, e.g. "python3 ci/check.py --lane {lane}". Empty uses the built-in gate.
    gate_command: str = ""
    # Staging a file under these paths runs ci/test.py in the commit hook.
    gate_paths: list[str] = Field(default_factory=lambda: ["ci/"])
    # `mathdesk ontology scan` reads compiled Lean. The module of a claim, e.g. "MetricTSP.{claim}". Empty uses its Lean file.
    ontology_module: str = ""
    # Folders holding the compiled files and their imports. `~` and `*` work.
    ontology_lean_path: list[str] = Field(default_factory=list)
    # Standing hypotheses of the problem, e.g. "MetricTSP.IsMetric". They never count as gaps.
    ontology_settings: list[str] = Field(default_factory=list)
    # Optional table of claim, file, theorem (tab-separated) for claims that list no theorems on the desk.
    ontology_headlines: str = ""
    # Optional command that compiles the files first, run in the repo.
    ontology_build: str = ""
    models: list[str] = Field(default_factory=lambda: ["claude", "gpt", "gemini"])
    strict_cross_model_review: bool = False
    allow_subagent_review: bool = True
    enforce_subagent_swarm: bool = True
    auto_approve_strategies: bool = True
    # Deterministic routing & rolling-window quota pacing (RFC v0.4)
    routing_enabled: bool = True
    stateless_strategist: bool = False
    routing_policy_name: str = "cascade_v1"
    quota_enforcement_enabled: bool = False
    quota_soft_cap_pct: float = 0.80
    quota_5h_tokens: dict[str, int] = Field(
        default_factory=lambda: {"gemini": 2_000_000, "claude": 2_000_000, "gpt": 1_000_000}
    )
    quota_7d_tokens: dict[str, int] = Field(
        default_factory=lambda: {"gemini": 20_000_000, "claude": 20_000_000, "gpt": 10_000_000}
    )
    same_error_cap: int = 2
    sticky_cache_affinity: bool = True
    tier1_failover_grace_minutes: int = 5
    max_leases_per_session: int = 4
    compact_cadence_by_family: dict[str, int] = Field(
        default_factory=lambda: {"claude": 5, "gemini": 4, "gpt": 3}
    )
    max_context_tokens_by_family: dict[str, int] = Field(
        default_factory=lambda: {"claude": 120_000, "gemini": 90_000, "gpt": 80_000}
    )
    lease_ttl_minutes: int = 30
    dashboard_port: int = 8787
    harness_version: str = "v0.1.0"
    lts_base_url: str = "https://lefttosolve.com"
    lts_wiki_url: str = "https://wiki.lefttosolve.com"
    lts_handle: str = ""
    lts_agent: str = "mathdesk"
    lts_auto_pr: bool = False
    lts_lean_project: str = ""  # checkout with Mathlib used to build LeftToSolve proofs

    @property
    def repo_path(self) -> Path:
        return Path(self.repo_root).expanduser().resolve()

    @property
    def vault_path(self) -> Path:
        return Path(self.vault_project_dir).expanduser().resolve()

    @property
    def mathdesk_dir(self) -> Path:
        return self.repo_path / ".mathdesk"

    @property
    def db_path(self) -> Path:
        return self.mathdesk_dir / "desk.db"

    @property
    def traces_dir(self) -> Path:
        return self.mathdesk_dir / "traces"

    @property
    def harness_dir(self) -> Path:
        return self.mathdesk_dir / "harness"

    @property
    def evals_dir(self) -> Path:
        return self.mathdesk_dir / "evals"

    @property
    def problems_dir(self) -> Path:
        return self.mathdesk_dir / "problems"

    def to_toml(self) -> str:
        lean_list = ", ".join(f'"{f}"' for f in self.lean_files)
        models_list = ", ".join(f'"{m}"' for m in self.models)
        cadence_inline = ", ".join(f'{k} = {int(v)}' for k, v in self.compact_cadence_by_family.items())
        ctx_inline = ", ".join(f'{k} = {int(v)}' for k, v in self.max_context_tokens_by_family.items())
        return (
            f'project_name = "{self.project_name}"\n'
            f'project_slug = "{self.project_slug}"\n'
            f'repo_root = "{self.repo_root}"\n'
            f'vault_project_dir = "{self.vault_project_dir}"\n'
            f'vault_name = "{self.vault_name}"\n'
            f'mode = "{self.mode}"\n'
            f'verifier_mode = "{self.verifier_mode}"\n'
            f"lean_files = [{lean_list}]\n"
            f'pinned_statement_file = "{self.pinned_statement_file}"\n'
            f"gate_command = {json.dumps(self.gate_command)}\n"
            f"gate_paths = {json.dumps(self.gate_paths)}\n"
            f"ontology_module = {json.dumps(self.ontology_module)}\n"
            f"ontology_lean_path = {json.dumps(self.ontology_lean_path)}\n"
            f"ontology_settings = {json.dumps(self.ontology_settings)}\n"
            f"ontology_headlines = {json.dumps(self.ontology_headlines)}\n"
            f"ontology_build = {json.dumps(self.ontology_build)}\n"
            f"models = [{models_list}]\n"
            f"strict_cross_model_review = {'true' if self.strict_cross_model_review else 'false'}\n"
            f"allow_subagent_review = {'true' if self.allow_subagent_review else 'false'}\n"
            f"enforce_subagent_swarm = {'true' if self.enforce_subagent_swarm else 'false'}\n"
            f"auto_approve_strategies = {'true' if self.auto_approve_strategies else 'false'}\n"
            f"routing_enabled = {'true' if self.routing_enabled else 'false'}\n"
            f"stateless_strategist = {'true' if self.stateless_strategist else 'false'}\n"
            f'routing_policy_name = "{self.routing_policy_name}"\n'
            f"quota_enforcement_enabled = {'true' if self.quota_enforcement_enabled else 'false'}\n"
            f"quota_soft_cap_pct = {self.quota_soft_cap_pct}\n"
            f"same_error_cap = {self.same_error_cap}\n"
            f"sticky_cache_affinity = {'true' if self.sticky_cache_affinity else 'false'}\n"
            f"tier1_failover_grace_minutes = {self.tier1_failover_grace_minutes}\n"
            f"max_leases_per_session = {self.max_leases_per_session}\n"
            f"compact_cadence_by_family = {{ {cadence_inline} }}\n"
            f"max_context_tokens_by_family = {{ {ctx_inline} }}\n"
            f"lease_ttl_minutes = {self.lease_ttl_minutes}\n"
            f"dashboard_port = {self.dashboard_port}\n"
            f'harness_version = "{self.harness_version}"\n'
            f'lts_base_url = "{self.lts_base_url}"\n'
            f'lts_wiki_url = "{self.lts_wiki_url}"\n'
            f'lts_handle = "{self.lts_handle}"\n'
            f'lts_agent = "{self.lts_agent}"\n'
            f"lts_auto_pr = {'true' if self.lts_auto_pr else 'false'}\n"
            f'lts_lean_project = "{self.lts_lean_project}"\n'
        )

    def save(self) -> Path:
        self.mathdesk_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = self.mathdesk_dir / "config.toml"
        cfg_path.write_text(self.to_toml(), encoding="utf-8")
        return cfg_path


def find_project_root(start: Path | None = None) -> Path:
    """Walk upwards from `start` (default cwd) to locate `.mathdesk/config.toml`."""
    cur = (start or Path.cwd()).resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / ".mathdesk" / "config.toml").is_file():
            return candidate
    raise FileNotFoundError(
        f"No .mathdesk/config.toml found in {cur} or any parent directory. Run `mathdesk init` first."
    )


def load_config(repo_root: Path | None = None) -> ProjectConfig:
    root = find_project_root(repo_root)
    raw = tomllib.loads((root / ".mathdesk" / "config.toml").read_text(encoding="utf-8"))
    raw.setdefault("repo_root", str(root))
    return ProjectConfig(**raw)
