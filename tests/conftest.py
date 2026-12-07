"""Shared pytest fixtures for engine and UI tests."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture
def tmp_csv_dir(tmp_path: Path) -> Path:
    """Isolated temporary directory for CSV test artifacts."""
    out = tmp_path / "csv_cases"
    out.mkdir(parents=True, exist_ok=True)
    return out
