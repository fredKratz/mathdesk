"""Shared pytest fixtures for MathDesk tests."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_global_hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MATHDESK_HUB_DIR", str(tmp_path / "_global_hub"))
