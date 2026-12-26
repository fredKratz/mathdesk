"""Install Git hooks, Claude/Gemini agent CLI hooks, and MCP config inside a project."""

from __future__ import annotations

import json
import stat
from pathlib import Path

from mathdesk.config import ProjectConfig


def _write_executable(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        existing = path.read_text(encoding="utf-8")
        if "# Installed by mathdesk init" not in existing:
            backup = path.with_suffix(".pre-mathdesk")
            if not backup.exists():
                backup.write_text(existing, encoding="utf-8")
                backup.chmod(backup.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            content = content.rstrip() + f'\n"{backup}" "$@" || exit $?\n'
    path.write_text(content, encoding="utf-8")
    mode = path.stat().st_mode
    path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def install_git_hooks(config: ProjectConfig, mathdesk_bin: str = "mathdesk") -> list[Path]:
    hooks_dir = config.repo_path / ".git" / "hooks"
    if not hooks_dir.parent.is_dir():
        return []

    installed: list[Path] = []

    pre_commit = hooks_dir / "pre-commit"
    installed.append(
        _write_executable(
            pre_commit,
            f"""#!/usr/bin/env sh
# Installed by mathdesk init
if [ -x "{mathdesk_bin}" ]; then
  "{mathdesk_bin}" hook pre-commit
fi
""",
        )
    )

    pre_push = hooks_dir / "pre-push"
    installed.append(
        _write_executable(
            pre_push,
            f"""#!/usr/bin/env sh
# Installed by mathdesk init
if [ -x "{mathdesk_bin}" ]; then
  "{mathdesk_bin}" hook pre-push
fi
""",
        )
    )

    post_merge = hooks_dir / "post-merge"
    installed.append(
        _write_executable(
            post_merge,
            f"""#!/usr/bin/env sh
# Installed by mathdesk init
if [ -x "{mathdesk_bin}" ]; then
  "{mathdesk_bin}" hook post-merge
fi
""",
        )
    )
    return installed


def install_agent_cli_hooks(config: ProjectConfig, mathdesk_bin: str = "mathdesk") -> list[Path]:
    """Write Claude Code (.claude/settings.json), Gemini CLI (.gemini/settings.json), and .mcp.json."""
    installed: list[Path] = []

    claude_settings = config.repo_path / ".claude" / "settings.json"
    claude_settings.parent.mkdir(parents=True, exist_ok=True)
    claude_data = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Edit|Write|Bash",
                    "hooks": [{"type": "command", "command": f'if [ -x "{mathdesk_bin}" ]; then "{mathdesk_bin}" hook pre-tool; fi'}],
                }
            ],
            "PostToolUse": [
                {
                    "matcher": "Edit|Write|Bash",
                    "hooks": [{"type": "command", "command": f'if [ -x "{mathdesk_bin}" ]; then "{mathdesk_bin}" hook post-tool; fi'}],
                }
            ],
            "Stop": [
                {
                    "hooks": [{"type": "command", "command": f'if [ -x "{mathdesk_bin}" ]; then "{mathdesk_bin}" hook on-stop; fi'}],
                }
            ],
        }
    }
    claude_settings.write_text(json.dumps(claude_data, indent=2) + "\n", encoding="utf-8")
    installed.append(claude_settings)

    gemini_settings = config.repo_path / ".gemini" / "settings.json"
    gemini_settings.parent.mkdir(parents=True, exist_ok=True)
    gemini_data = {
        "hooks": {
            "BeforeTool": [
                {"matcher": "*", "command": f"{mathdesk_bin} hook pre-tool"}
            ],
            "AfterTool": [
                {"matcher": "*", "command": f"{mathdesk_bin} hook post-tool"}
            ],
        },
        "mcpServers": {
            "mathdesk": {
                "command": mathdesk_bin,
                "args": ["mcp", "--repo", str(config.repo_path)],
            }
        },
    }
    gemini_settings.write_text(json.dumps(gemini_data, indent=2) + "\n", encoding="utf-8")
    installed.append(gemini_settings)

    mcp_json = config.repo_path / ".mcp.json"
    mcp_data = {
        "mcpServers": {
            "mathdesk": {
                "command": mathdesk_bin,
                "args": ["mcp", "--repo", str(config.repo_path)],
            }
        }
    }
    mcp_json.write_text(json.dumps(mcp_data, indent=2) + "\n", encoding="utf-8")
    installed.append(mcp_json)

    codex_cfg = config.repo_path / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True, exist_ok=True)
    codex_cfg.write_text(
        "[mcp_servers.mathdesk]\n"
        f'command = "{mathdesk_bin}"\n'
        f'args = ["mcp", "--repo", "{config.repo_path}"]\n',
        encoding="utf-8",
    )
    installed.append(codex_cfg)

    return installed
