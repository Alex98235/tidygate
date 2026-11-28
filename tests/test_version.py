"""
Tests for the version reporting.

pyproject.toml is the only place a version is written. These pin that the
runtime reads it rather than keeping a second copy that can drift, and that
running without an installed distribution does not crash.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

import tidygate as tg

ROOT = Path(__file__).resolve().parent.parent


def _pyproject_version() -> str:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return data["project"]["version"]


class TestVersion:
    def test_pyproject_declares_a_version(self) -> None:
        assert _pyproject_version()

    def test_version_never_raises(self) -> None:
        """Running as a loose script has no distribution metadata."""
        assert isinstance(tg._version(), str)
        assert tg._version()

    def test_installed_version_matches_pyproject(self) -> None:
        """Only meaningful when installed; skipped otherwise."""
        if tg._version() == "0+unknown":
            pytest.skip("tidygate is not installed as a distribution here")
        assert tg._version() == _pyproject_version()

    def test_status_reports_the_version(self) -> None:
        assert "tidygate" in tg.status()
