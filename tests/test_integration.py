"""
Integration test: runs clang-tidy and clang-format against a real C++ file.

Marked as ``integration`` because it needs a working toolchain. Skipped by
default; run with ``pytest -m integration``.

Each test builds its own throwaway repository rather than sharing a fixture,
because the state these tests manipulate - what is staged, what is on disk -
is exactly the thing under test.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

import tidygate as tg
from conftest import clang_toolchain_available

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not clang_toolchain_available(), reason="requires a real clang toolchain"
    ),
]

CLEAN = "int main() {\n  return 0;\n}\n"
FAULT = "int main() {\n  int x = 42;\n  return x;\n}\n"


def _git(root: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr}")
    return r.stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A committed repository whose clang-tidy config flags const-correctness."""
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "test@tidygate")
    _git(tmp_path, "config", "user.name", "tidygate-test")
    (tmp_path / "src").mkdir()
    (tmp_path / "build").mkdir()

    # Unquoted: clang-tidy's YAML reader treats a quoted value as literal text,
    # so 'Checks: "-*,foo"' enables nothing and the gate reports clean forever.
    (tmp_path / ".clang-tidy").write_text("Checks: -*,misc-const-correctness\n", encoding="utf-8")
    (tmp_path / "tidygate.toml").write_text(
        'source_roots = ["src"]\ncompile_db = "build/compile_commands.json"\n',
        encoding="utf-8",
    )
    (tmp_path / ".gitignore").write_text("build/\n", encoding="utf-8")
    (tmp_path / "src" / "a.cpp").write_text(CLEAN, encoding="utf-8")

    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "init")

    root_posix = tmp_path.as_posix()
    db = [{
        "directory": root_posix,
        "file": f"{root_posix}/src/a.cpp",
        "command": "clang++ -std=c++20 -c src/a.cpp -o a.o",
    }]
    (tmp_path / "build" / "compile_commands.json").write_text(
        json.dumps(db, indent=2), encoding="utf-8"
    )
    return tmp_path


def _hook(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(Path(tg.__file__)), "hook"],
        cwd=root, capture_output=True, text=True,
    )


class TestHookEndToEnd:
    def test_clean_tree_passes(self, repo: Path) -> None:
        assert _hook(repo).returncode == 0

    def test_staged_fault_is_caught(self, repo: Path) -> None:
        """The fault is in the index and nowhere on disk.

        This is the case the working-tree analysis missed entirely: the file on
        disk is clean, so a gate that reads the disk reports nothing.
        """
        (repo / "src" / "a.cpp").write_text(FAULT, encoding="utf-8")
        _git(repo, "add", "src/a.cpp")
        (repo / "src" / "a.cpp").write_text(CLEAN, encoding="utf-8")

        assert "x = 42" in _git(repo, "show", ":src/a.cpp")
        assert "x = 42" not in (repo / "src" / "a.cpp").read_text()

        result = _hook(repo)
        assert result.returncode == 1, f"should block: {result.stderr[:300]}"
        assert "commit blocked" in result.stderr
        assert "misc-const-correctness" in result.stderr
        assert "checked the staged content" in result.stderr

    def test_unstaged_edit_does_not_block(self, repo: Path) -> None:
        (repo / "src" / "a.cpp").write_text(FAULT, encoding="utf-8")
        assert _hook(repo).returncode == 0

    def test_no_copy_is_left_behind(self, repo: Path) -> None:
        (repo / "src" / "a.cpp").write_text(FAULT, encoding="utf-8")
        _git(repo, "add", "src/a.cpp")
        _hook(repo)
        assert not [p for p in repo.iterdir() if p.name.startswith("tidygate-")]

    def test_finding_is_reported_at_a_repository_path(self, repo: Path) -> None:
        """A finding must name a path the user can open, not a scratch copy."""
        (repo / "src" / "a.cpp").write_text(FAULT, encoding="utf-8")
        _git(repo, "add", "src/a.cpp")

        result = _hook(repo)
        assert "src/a.cpp" in result.stderr.replace("\\", "/")


def _duplicate_entry(repo: Path) -> None:
    """Give the repository a second compile-db entry for the same file.

    This is the shape of any project with more than one target: a release and
    a debug executable, or a test runner that compiles the same sources. Both
    commands are real work, so both are analysed and both are counted.
    """
    db_path = repo / "build" / "compile_commands.json"
    entry = json.loads(db_path.read_text(encoding="utf-8"))[0]
    debug = dict(entry)
    debug["command"] = entry["command"].replace("clang++", "clang++ -DDEBUG")
    db_path.write_text(json.dumps([entry, debug], indent=2), encoding="utf-8")


class TestDuplicateCompileEntries:
    """One file, two targets: two analyses, both accounted for."""

    def test_clean_tree_with_two_targets_passes(self, repo: Path) -> None:
        _duplicate_entry(repo)

        result = _hook(repo)

        assert result.returncode == 0, result.stderr[:500]
        assert "could not analyse" not in result.stderr

    def test_fault_is_found_and_not_blamed_on_a_broken_unit(self, repo: Path) -> None:
        _duplicate_entry(repo)
        (repo / "src" / "a.cpp").write_text(FAULT, encoding="utf-8")
        _git(repo, "add", "src/a.cpp")

        result = _hook(repo)

        assert result.returncode == 1
        assert "misc-const-correctness" in result.stderr
        assert "could not analyse" not in result.stderr

