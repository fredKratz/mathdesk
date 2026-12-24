"""Global MathDesk Hub (`~/.mathdesk/`): cross-project registry, L0 Global Harness², and Domain Playbooks."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mathdesk.config import ProjectConfig, load_config
from mathdesk.db import DeskDB
from mathdesk.vault import atomic_write


def hub_root() -> Path:
    """Return the user-global MathDesk Hub directory (`~/.mathdesk` or `$MATHDESK_HUB_DIR`)."""
    env = os.getenv("MATHDESK_HUB_DIR")
    return Path(env).expanduser().resolve() if env else (Path.home() / ".mathdesk")


def global_harness_dir() -> Path:
    return hub_root() / "harness2"


def global_domains_dir() -> Path:
    return hub_root() / "domains"


def projects_registry_path() -> Path:
    return hub_root() / "projects.json"


def hub_state_path() -> Path:
    return hub_root() / "hub_state.json"


def save_last_project_slug(slug: str) -> None:
    """Persist the last selected project slug in `~/.mathdesk/hub_state.json`."""
    p = hub_state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(p, json.dumps({"last_project_slug": slug, "updated_at": _now_iso()}, indent=2) + "\n")


def load_last_project_slug() -> str | None:
    """Read the last selected project slug from `~/.mathdesk/hub_state.json`, if present."""
    p = hub_state_path()
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        val = str(data.get("last_project_slug") or "").strip()
        return val or None
    except Exception:
        return None


def find_registered_project_config(slug: str) -> ProjectConfig | None:
    """Return ProjectConfig for `slug` if it is registered and still exists on disk, else None."""
    reg_path = projects_registry_path()
    if reg_path.is_file():
        try:
            for it in json.loads(reg_path.read_text(encoding="utf-8")):
                if it.get("slug") == slug:
                    repo = Path(str(it.get("repo_root", "")))
                    if (repo / ".mathdesk" / "config.toml").is_file():
                        return load_config(repo)
        except Exception:
            pass
    return None


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def register_project(config: ProjectConfig) -> dict[str, Any]:
    """Upsert a MathDesk project into `~/.mathdesk/projects.json`."""
    # Never pollute the real user's ~/.mathdesk/projects.json with pytest temp dirs
    if not os.getenv("MATHDESK_HUB_DIR") and "pytest-" in str(config.repo_path):
        return {
            "slug": config.project_slug,
            "name": config.project_name,
            "repo_root": str(config.repo_path),
            "mode": config.mode,
        }
    reg_path = projects_registry_path()
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    items: list[dict[str, Any]] = []
    if reg_path.is_file():
        try:
            raw = json.loads(reg_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                items = raw
        except json.JSONDecodeError:
            items = []

    entry = {
        "slug": config.project_slug,
        "name": config.project_name,
        "repo_root": str(config.repo_path),
        "vault_project_dir": str(config.vault_path),
        "mode": config.mode,
        "verifier_mode": config.verifier_mode,
        "updated_at": _now_iso(),
    }
    replaced = False
    for i, it in enumerate(items):
        if it.get("slug") == config.project_slug or it.get("repo_root") == entry["repo_root"]:
            items[i] = entry
            replaced = True
            break
    if not replaced:
        items.append(entry)
    atomic_write(reg_path, json.dumps(items, indent=2) + "\n")
    return entry


def list_registered_projects(active_config: ProjectConfig | None = None) -> list[dict[str, Any]]:
    """Return all registered projects enriched with live claim/task/eval counts."""
    if active_config is not None:
        try:
            register_project(active_config)
        except OSError:
            pass

    reg_path = projects_registry_path()
    items: list[dict[str, Any]] = []
    if reg_path.is_file():
        try:
            raw = json.loads(reg_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                items = raw
        except json.JSONDecodeError:
            items = []

    enriched: list[dict[str, Any]] = []
    for it in items:
        repo = Path(str(it.get("repo_root", "")))
        if not (repo / ".mathdesk" / "config.toml").is_file():
            continue
        summary = dict(it)
        try:
            cfg = load_config(repo)
            db = DeskDB(cfg.db_path, strict_cross_model=cfg.strict_cross_model_review)
            claims = db.list_claims()
            tasks = db.list_tasks(status="open")
            leases = db.get_active_leases()
            metrics = db.get_metrics_summary()
            eval_runs = metrics.get("recent_eval_runs") or []
            latest_eval = f"{eval_runs[0]['passed']}/{eval_runs[0]['total']}" if eval_runs else "—"
            lts_counts = {"submitted": 0, "active": 0, "escalated": 0, "released": 0}
            if cfg.mode == "lefttosolve":
                conn = db._connect()
                try:
                    for row in conn.execute("SELECT status FROM lts_leases").fetchall():
                        st = row["status"]
                        if st == "submitted":
                            lts_counts["submitted"] += 1
                        elif st == "active":
                            lts_counts["active"] += 1
                        elif st == "escalated":
                            lts_counts["escalated"] += 1
                        else:
                            lts_counts["released"] += 1
                finally:
                    conn.close()
            summary.update(
                {
                    "name": cfg.project_name,
                    "slug": cfg.project_slug,
                    "mode": cfg.mode,
                    "harness_version": cfg.harness_version,
                    "claims_total": len(claims),
                    "claims_verified": sum(
                        1 for c in claims if c["status"] in ("gate2_pass", "signed_off")
                    ),
                    "open_tasks": len(tasks),
                    "active_leases": len(leases),
                    "latest_eval": latest_eval,
                    "lts_counts": lts_counts,
                }
            )
        except Exception:
            summary.setdefault("claims_total", 0)
            summary.setdefault("claims_verified", 0)
            summary.setdefault("open_tasks", 0)
            summary.setdefault("active_leases", 0)
            summary.setdefault("latest_eval", "—")
        enriched.append(summary)
    return enriched


def resolve_project_config(slug: str | None, default_config: ProjectConfig) -> ProjectConfig:
    """Resolve a project slug from the Global Hub registry, falling back to `default_config`."""
    if not slug or slug == default_config.project_slug:
        return default_config
    reg_path = projects_registry_path()
    if reg_path.is_file():
        try:
            for it in json.loads(reg_path.read_text(encoding="utf-8")):
                if it.get("slug") == slug:
                    repo = Path(str(it.get("repo_root", "")))
                    if (repo / ".mathdesk" / "config.toml").is_file():
                        return load_config(repo)
        except Exception:
            pass
    return default_config


def list_global_domains() -> list[dict[str, Any]]:
    """List cross-project domain playbooks stored in `~/.mathdesk/domains/*.md`."""
    ddir = global_domains_dir()
    if not ddir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(ddir.glob("*.md")):
        text = p.read_text(encoding="utf-8")
        out.append(
            {
                "name": p.stem,
                "file": p.name,
                "lines": len(text.splitlines()),
                "preview": " ".join(l.strip() for l in text.splitlines() if l.strip() and not l.startswith("#"))[:180],
            }
        )
    return out
