"""
Tests for the staged-content view.

The gate judges the index, not the working tree. These tests pin that down:
what gets materialised, what does not, that the working tree is never touched,
and that cleanup happens even when analysis fails.

Nothing here needs clang. The view is pure git.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

import pytest

import tidygate as tg

CLEAN = "int main() {\n  return 0;\n}\n"
FAULT = "int main() {\n  int unused = 42;\n  return 0;\n}\n"


def _git(root: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr}")
    return r.stdout


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A committed repo with one source file, ready to stage changes into."""
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "a@b")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.cpp").write_text(CLEAN, encoding="utf-8")
    (tmp_path / "tidygate.toml").write_text('source_roots = ["src"]\n', encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "init")

    monkeypatch.chdir(tmp_path)
    tg._set_root(tmp_path)
    tg._reset_config(None)
    yield tmp_path
    tg._remove_view(None)


class TestViewMode:
    def test_clean_index_makes_no_copy(self, repo: Path) -> None:
        view = tg.prepare_staged_view()
        assert view.mode == "none"
        assert view.path == repo

    def test_staged_change_makes_a_copy(self, repo: Path) -> None:
        (repo / "src" / "a.cpp").write_text(FAULT, encoding="utf-8")
        _git(repo, "add", "src/a.cpp")

        view = tg.prepare_staged_view()
        try:
            assert view.mode == "checkout-index"
            assert view.path != repo
            assert repo.resolve() not in view.path.resolve().parents
        finally:
            tg._remove_view(view)

    def test_unstaged_change_alone_makes_no_copy(self, repo: Path) -> None:
        """Nothing is being committed, so there is nothing to gate."""
        (repo / "src" / "a.cpp").write_text(FAULT, encoding="utf-8")
        assert tg.prepare_staged_view().mode == "none"


class TestViewContent:
    def test_copy_holds_the_staged_text(self, repo: Path) -> None:
        (repo / "src" / "a.cpp").write_text(FAULT, encoding="utf-8")
        _git(repo, "add", "src/a.cpp")

        view = tg.prepare_staged_view()
        try:
            assert "unused" in (view.path / "src" / "a.cpp").read_text()
        finally:
            tg._remove_view(view)

    def test_copy_ignores_a_later_unstaged_edit(self, repo: Path) -> None:
        """The whole point: stage a fault, then revert the file on disk."""
        (repo / "src" / "a.cpp").write_text(FAULT, encoding="utf-8")
        _git(repo, "add", "src/a.cpp")
        (repo / "src" / "a.cpp").write_text(CLEAN, encoding="utf-8")

        assert "unused" not in (repo / "src" / "a.cpp").read_text()

        view = tg.prepare_staged_view()
        try:
            assert "unused" in (view.path / "src" / "a.cpp").read_text()
        finally:
            tg._remove_view(view)

    def test_copy_ignores_an_unstaged_addition(self, repo: Path) -> None:
        _git(repo, "commit", "--allow-empty", "-qm", "empty")
        (repo / "src" / "extra.cpp").write_text("int x;\n", encoding="utf-8")
        (repo / "src" / "a.cpp").write_text(FAULT, encoding="utf-8")
        _git(repo, "add", "src/a.cpp")

        view = tg.prepare_staged_view()
        try:
            assert not (view.path / "src" / "extra.cpp").exists()
            assert (view.path / "src" / "a.cpp").exists()
        finally:
            tg._remove_view(view)

    def test_clang_config_is_available_in_the_copy(self, repo: Path) -> None:
        (repo / ".clang-tidy").write_text("Checks: '-*,readability-*'\n", encoding="utf-8")
        (repo / ".clang-format").write_text("BasedOnStyle: LLVM\n", encoding="utf-8")
        _git(repo, "add", "src/a.cpp")

        view = tg.prepare_staged_view()
        try:
            assert (view.path / ".clang-tidy").exists()
            assert (view.path / ".clang-format").exists()
        finally:
            tg._remove_view(view)


class TestWorkingTreeIsUntouched:
    def test_analysis_copy_does_not_modify_the_repo(self, repo: Path) -> None:
        (repo / "src" / "a.cpp").write_text(FAULT, encoding="utf-8")
        _git(repo, "add", "src/a.cpp")
        before = _git(repo, "status", "--porcelain")
        head_before = _git(repo, "rev-parse", "HEAD")

        view = tg.prepare_staged_view()
        try:
            pass
        finally:
            tg._remove_view(view)

        assert _git(repo, "status", "--porcelain") == before
        assert _git(repo, "rev-parse", "HEAD") == head_before

    def test_no_stray_worktree_registration(self, repo: Path) -> None:
        _git(repo, "add", "src/a.cpp")
        view = tg.prepare_staged_view()
        try:
            worktrees = _git(repo, "worktree", "list", "--porcelain")
            assert worktrees.count("worktree ") == 1
        finally:
            tg._remove_view(view)


class TestCleanup:
    def test_removal_deletes_the_copy(self, repo: Path) -> None:
        (repo / "src" / "a.cpp").write_text(FAULT, encoding="utf-8")
        _git(repo, "add", "src/a.cpp")
        view = tg.prepare_staged_view()
        assert view.mode == "checkout-index"
        path = view.path
        assert path.exists()
        tg._remove_view(view)
        assert not path.exists()

    def test_removal_of_a_none_view_is_a_no_op(self, repo: Path) -> None:
        view = tg.prepare_staged_view()
        assert view.mode == "none"
        tg._remove_view(view)  # must not delete the repository
        assert (repo / "src" / "a.cpp").exists()

    def test_removal_of_none_is_safe(self) -> None:
        tg._remove_view(None)

    def test_scratch_pointer_is_cleared(self, repo: Path) -> None:
        (repo / "src" / "a.cpp").write_text(FAULT, encoding="utf-8")
        _git(repo, "add", "src/a.cpp")
        view = tg.prepare_staged_view()
        assert tg._SCRATCH is not None
        tg._remove_view(view)
        assert tg._SCRATCH is None

    def test_repeated_preparation_does_not_leak_copies(self, repo: Path) -> None:
        """Each call must produce its own copy and leave the last one cleanable."""
        (repo / "src" / "a.cpp").write_text(FAULT, encoding="utf-8")
        _git(repo, "add", "src/a.cpp")
        first = tg.prepare_staged_view()
        tg._remove_view(first)
        second = tg.prepare_staged_view()
        try:
            assert second.path != first.path
        finally:
            tg._remove_view(second)


class TestFirstCommit:
    def test_repository_with_no_commits(self, tmp_path: Path,
                                        monkeypatch: pytest.MonkeyPatch) -> None:
        """An unborn HEAD has nothing to diff against; staged files still count."""
        _git(tmp_path, "init", "-q")
        _git(tmp_path, "config", "user.email", "a@b")
        _git(tmp_path, "config", "user.name", "t")
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "a.cpp").write_text(CLEAN, encoding="utf-8")
        (tmp_path / "tidygate.toml").write_text('source_roots = ["src"]\n', encoding="utf-8")
        _git(tmp_path, "add", "-A")

        monkeypatch.chdir(tmp_path)
        tg._set_root(tmp_path)
        tg._reset_config(None)

        view = tg.prepare_staged_view()
        try:
            assert view.mode == "checkout-index"
            assert (view.path / "src" / "a.cpp").exists()
        finally:
            tg._remove_view(view)


class TestViewDatabaseDirectories:
    """A view database must only name directories that exist.

    clang-tidy is launched with each entry's ``directory`` as its working
    directory. Pointing it at a path the view does not contain (the common
    case: a gitignored ``build/`` that checkout-index never materialises)
    makes clang-tidy fault instead of reporting, so the gate fails open.
    """

    def test_missing_directory_is_remapped_to_the_view_root(self, repo: Path) -> None:
        (repo / "src" / "a.cpp").write_text(FAULT, encoding="utf-8")
        _git(repo, "add", "src/a.cpp")

        view = tg.prepare_staged_view()
        try:
            entry = {
                "directory": str(repo / "build"),
                "file": str(repo / "src" / "a.cpp"),
                "command": "clang++ -c " + str(repo / "src" / "a.cpp"),
            }
            out = tg._view_database([entry], view.path)

            assert out[0]["directory"] == str(view.path)
            assert Path(out[0]["directory"]).is_dir()
            assert not (view.path / "build").exists()
        finally:
            tg._remove_view(view)

    def test_existing_directory_is_left_alone(self, repo: Path) -> None:
        (repo / "src" / "a.cpp").write_text(FAULT, encoding="utf-8")
        _git(repo, "add", "src/a.cpp")

        view = tg.prepare_staged_view()
        try:
            out = tg._view_database(
                [{"directory": str(view.path), "file": str(view.path / "src" / "a.cpp")}],
                view.path,
            )
            assert out[0]["directory"] == str(view.path)
        finally:
            tg._remove_view(view)

    def test_every_mapped_directory_exists(self, repo: Path) -> None:
        """The invariant, stated once: no entry may name a missing directory."""
        (repo / "src" / "a.cpp").write_text(FAULT, encoding="utf-8")
        _git(repo, "add", "src/a.cpp")

        view = tg.prepare_staged_view()
        try:
            entries = [
                {"directory": str(repo / "build"), "file": str(repo / "src" / "a.cpp")},
                {"directory": str(repo / "build" / "test"), "file": str(repo / "src" / "b.cpp")},
            ]
            for out in tg._view_database(entries, view.path):
                assert Path(out["directory"]).is_dir(), out["directory"]
        finally:
            tg._remove_view(view)
