"""
Tests for the fail-closed contract of the hook.

A gate that cannot run must not pass. The hook judges three things: the
diagnostics, the formatting check, and whether the analyser actually ran. The
last one is easy to forget, and forgetting it turns a crashed clang-tidy into a
green light - the worst possible failure for a pre-commit gate.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import tidygate as tg


@pytest.fixture
def hook_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub everything around the analyser so run_hook is pure decision logic."""
    monkeypatch.setattr(
        tg, "resolve_targets",
        lambda **kw: {"tidy": ["src/a.cpp"], "format": ["src/a.cpp"], "scope": ["src/a.cpp"]},
    )
    monkeypatch.setattr(
        tg, "prepare_staged_view",
        lambda: type("V", (), {"path": Path("."), "mode": "none"})(),
    )
    monkeypatch.setattr(tg, "_remove_view", lambda _v: None)
    monkeypatch.setattr(tg, "_diff_hunks", lambda staged=True: {})
    monkeypatch.setattr(
        tg, "format_files",
        lambda *a, **k: {"files": [], "ok": True, "count": 1, "mode": "check"},
    )


def _analysis(returncode: int, diagnostics: list[dict] | None = None,
              units: dict | None = None) -> dict:
    diags = diagnostics or []
    return {
        "session": "s",
        "targets": 1,
        "scope": "staged",
        "diagnostics": diags,
        "fix_list": {"session": "s", "files": [], "tu_yamls": 0},
        "clean": not diags,
        "returncode": returncode,
        "units": units or {"expected": 1, "analysed": 1, "failed": 0},
    }


class TestAnalyserCrashFailsClosed:
    def test_crash_with_no_diagnostics_blocks_the_commit(self, hook_env: None,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
        """A non-zero exit and no parsed output is a crash, not a clean run."""
        monkeypatch.setattr(tg, "analyze", lambda *a, **k: _analysis(-1073741795))
        assert tg.run_hook() == 1

    def test_crash_message_names_the_fault_not_a_finding(
        self, hook_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(tg, "analyze", lambda *a, **k: _analysis(-1073741795))
        tg.run_hook()
        err = capsys.readouterr().err
        assert "did not run correctly" in err
        assert "toolchain or compile-database fault" in err

    def test_clean_run_still_passes(self, hook_env: None,
                                    monkeypatch: pytest.MonkeyPatch) -> None:
        """A successful analysis with no findings must not be turned into a block."""
        monkeypatch.setattr(tg, "analyze", lambda *a, **k: _analysis(0))
        assert tg.run_hook() == 0

    def test_findings_block_the_commit(self, hook_env: None,
                                       monkeypatch: pytest.MonkeyPatch) -> None:
        diag = {"file": "src/a.cpp", "line": 1, "column": 1,
                "severity": "error", "check": "x", "message": "m"}
        monkeypatch.setattr(tg, "analyze", lambda *a, **k: _analysis(1, [diag]))
        assert tg.run_hook() == 1


class TestPartialAnalysisFailsClosed:
    """Diagnostics from surviving units must not paper over a unit that crashed."""

    def test_partial_failure_blocks_even_with_findings(
        self, hook_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        diag = {"file": "src/a.cpp", "line": 1, "column": 1,
                "severity": "error", "check": "x", "message": "m"}
        units = {"expected": 3, "analysed": 1, "failed": 2}
        monkeypatch.setattr(tg, "analyze", lambda *a, **k: _analysis(1, [diag], units))
        assert tg.run_hook() == 1

    def test_partial_failure_blocks_even_when_clean(
        self, hook_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        units = {"expected": 2, "analysed": 1, "failed": 1}
        monkeypatch.setattr(tg, "analyze", lambda *a, **k: _analysis(1, [], units))
        assert tg.run_hook() == 1

    def test_partial_failure_message_counts_the_units(
        self, hook_env: None, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]
    ) -> None:
        units = {"expected": 3, "analysed": 1, "failed": 2}
        monkeypatch.setattr(tg, "analyze", lambda *a, **k: _analysis(1, [], units))
        tg.run_hook()
        err = capsys.readouterr().err
        assert "could not analyse 2 of 3" in err
        assert "cannot vouch for the rest" in err

    def test_all_units_analysed_with_findings_still_reports_findings(
        self, hook_env: None, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The normal case must not be mistaken for a partial failure."""
        diag = {"file": "src/a.cpp", "line": 1, "column": 1,
                "severity": "error", "check": "x", "message": "m"}
        units = {"expected": 2, "analysed": 2, "failed": 0}
        monkeypatch.setattr(tg, "analyze", lambda *a, **k: _analysis(1, [diag], units))
        assert tg.run_hook() == 1
        err = capsys.readouterr().err
        assert "could not analyse" not in err
        assert "clang-tidy: 1 finding(s)" in err
