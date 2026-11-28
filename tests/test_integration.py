"""
Integration test: runs clang-tidy and clang-format against a real C++ file.

Marked as ``integration`` because it needs a working toolchain on PATH.
Skipped by default (``pytest -m 'not integration'``).

The test creates a temporary repo, stages a file with a known clang-tidy
finding, and asserts that the hook reports it. A second assertion checks
that a clean file passes. A third checks that an unstaged edit is ignored.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from conftest import clang_required, with_db

import tidygate as tg


@clang_required
class TestHookEndToEnd:
    """Runs ``tidygate hook`` against a real clang-tidy toolchain."""

    def _setup(self, root: Path) -> None:
        """One committed file, a compile db and a .clang-tidy that fires."""
        with_db(root)
        (root / ".clang-tidy").write_text(
            "Checks: '-*,misc-const-correctness'\nWarningsAsErrors: '*'\n",
            encoding="utf-8",
        )

    def test_staged_fault_is_caught(self, tmp_path: Path,
                                    monkeypatch: pytest.MonkeyPatch) -> None:
        root = tmp_path
        self._setup(root)
        monkeypatch.chdir(root)
        tg._set_root(root)
        tg._reset_config(None)

        # Stage a variable that clang-tidy wants as const.
        (root / "src" / "a.cpp").write_text(
            "int main() {\n  int x = 42;\n  return x;\n}\n", encoding="utf-8"
        )
        subprocess.run(["git", "-C", str(root), "add", "src/a.cpp"], check=True)
        # Revert the worktree so the old code would miss the finding.
        (root / "src" / "a.cpp").write_text("int main() {\n  return 0;\n}\n", encoding="utf-8")

        r = subprocess.run(
            [sys.executable, str(tg.REPO_DIR / "tidygate.py"), "hook"],
            cwd=root, capture_output=True, text=True,
        )
        assert r.returncode == 1, f"hook should block: {r.stderr[:200]}"
        assert "tidygate: commit blocked" in (r.stderr or "")

    def test_clean_file_passes(self, tmp_path: Path,
                               monkeypatch: pytest.MonkeyPatch) -> None:
        root = tmp_path
        self._setup(root)
        monkeypatch.chdir(root)
        tg._set_root(root)
        tg._reset_config(None)

        r = subprocess.run(
            [sys.executable, str(tg.REPO_DIR / "tidygate.py"), "hook"],
            cwd=root, capture_output=True, text=True,
        )
        assert r.returncode == 0

    def test_unstaged_edit_does_not_block(self, tmp_path: Path,
                                          monkeypatch: pytest.MonkeyPatch) -> None:
        root = tmp_path
        self._setup(root)
        monkeypatch.chdir(root)
        tg._set_root(root)
        tg._reset_config(None)

        # Stage a clean file, then dirty the worktree with a fault.
        subprocess.run(["git", "-C", str(root), "add", "src/a.cpp"], check=True)
        (root / "src" / "a.cpp").write_text(
            "int main() {\n  int x = 42;\n  return x;\n}\n", encoding="utf-8"
        )

        r = subprocess.run(
            [sys.executable, str(tg.REPO_DIR / "tidygate.py"), "hook"],
            cwd=root, capture_output=True, text=True,
        )
        assert r.returncode == 0