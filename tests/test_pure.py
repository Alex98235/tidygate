"""
Unit tests for the pure functions: glob matching, path normalisation, the
include graph, diff hunk parsing and the fixable rule.

None of these touch clang-tidy. They cover the logic that silently produces
wrong answers if it breaks: a glob that over-matches, a path rewrite that
corrupts a command, an include graph that misses a header.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import os
import pytest

import tidygate as tg


windows_only = pytest.mark.skipif(os.name != "nt", reason="MSYS2 drive-path rewrite is Windows-only")


# -- glob matching ---------------------------------------------------------


class TestGlobMatch:
    """The pattern language is small and documented; it must match exactly."""

    @pytest.mark.parametrize(
        "pattern, path, expected",
        [
            # A trailing ** covers the whole subtree.
            ("test/**", "test/a.cpp", True),
            ("test/**", "test/tests/deep/b.cpp", True),
            ("test/**", "test/a/b/c/d.hpp", True),
            # A bare directory name means its whole subtree.
            ("test", "test/a.cpp", True),
            ("test", "test/deep/a.cpp", True),
            # Prefix collision must not match.
            ("test/**", "testing/a.cpp", False),
            ("test/**", "src/a.cpp", False),
            # A limited glob stays at one level.
            ("test/*.cpp", "test/a.cpp", True),
            ("test/*.cpp", "test/sub/a.cpp", False),
            # ** anywhere in the pattern.
            ("**/*.inl", "a.inl", True),
            ("**/*.inl", "x/y/z.inl", True),
            ("**/*.inl", "x/y/z.hpp", False),
            # Bare ** and bare * cover everything.
            ("**", "a/b/c.cpp", True),
            # A single * does not cross a directory.
            ("*", "a.cpp", True),
            ("*", "src/a.cpp", False),
            # ? matches exactly one character.
            ("a?.cpp", "ab.cpp", True),
            ("a?.cpp", "a.cpp", False),
            ("a?.cpp", "abc.cpp", False),
            # Literal dots are literal.
            ("a.cpp", "a.cpp", True),
            ("a.cpp", "axcpp", False),
        ],
    )
    def test_match(self, pattern: str, path: str, expected: bool) -> None:
        assert tg.glob_match(pattern, path) is expected

    def test_backslashes_are_normalised(self) -> None:
        assert tg.glob_match("test/**", r"test\deep\a.cpp") is True

    def test_leading_slash_is_ignored(self) -> None:
        assert tg.glob_match("/test/**", "test/a.cpp") is True
        assert tg.glob_match("test/**", "/test/a.cpp") is True


# -- command normalisation -------------------------------------------------


class TestTransformCommand:
    """A path rewrite that corrupts a command is the worst failure class."""

    @windows_only
    def test_posix_drive_path_to_native(self) -> None:
        got = tg._transform_command("clang++ -I/C/msys64/ucrt64/include -c a.cpp", ".")
        assert got == "clang++ -IC:/msys64/ucrt64/include -c a.cpp"

    @windows_only
    def test_drive_at_start_of_command(self) -> None:
        got = tg._transform_command("/C/msys64/ucrt64/bin/clang++ -c a.cpp", ".")
        assert got == "C:/msys64/ucrt64/bin/clang++ -c a.cpp"

    @windows_only
    def test_drive_inside_quotes(self) -> None:
        got = tg._transform_command('clang++ "-I/C/inc dir" -c a.cpp', ".")
        assert got == 'clang++ "-IC:/inc dir" -c a.cpp'

    def test_backslashes_become_forward_slashes(self) -> None:
        got = tg._transform_command(r"clang++ -IC:\msys64\ucrt64\include -c a.cpp", ".")
        assert "\\" not in got
        assert "C:/msys64/ucrt64/include" in got

    def test_posix_path_without_drive_letter_is_untouched(self) -> None:
        got = tg._transform_command("clang++ -I/usr/include -c a.cpp", ".")
        assert got == "clang++ -I/usr/include -c a.cpp"

    def test_relative_paths_untouched(self) -> None:
        got = tg._transform_command("clang++ -c src/a.cpp -o a.o", ".")
        assert got == "clang++ -c src/a.cpp -o a.o"

    def test_response_file_is_expanded(self, tmp_path: Path) -> None:
        (tmp_path / "flags.rsp").write_text("-DFOO=1  -DBAR=2\n", encoding="utf-8")
        got = tg._transform_command("clang++ @flags.rsp -c a.cpp", str(tmp_path))
        assert "-DFOO=1" in got
        assert "-DBAR=2" in got
        assert "@flags.rsp" not in got

    def test_missing_response_file_is_left_alone(self, tmp_path: Path) -> None:
        got = tg._transform_command("clang++ @missing.rsp -c a.cpp", str(tmp_path))
        assert "@missing.rsp" in got


# -- diff hunks ------------------------------------------------------------


class TestDiffHunks:
    """Line numbers from the diff are what the hunk filter compares against."""

    def _repo(self, root: Path) -> None:
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.email", "a@b"], check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.name", "t"], check=True)

    def _commit(self, root: Path, path: str, text: str) -> None:
        f = root / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", path], check=True)
        subprocess.run(["git", "-C", str(root), "commit", "-qm", path], check=True)

    def test_added_lines_are_reported(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._repo(tmp_path)
        self._commit(tmp_path, "a.cpp", "line1\nline2\n")
        (tmp_path / "a.cpp").write_text("line1\nnew\nline2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(tmp_path), "add", "a.cpp"], check=True)

        monkeypatch.chdir(tmp_path)
        tg._set_root(tmp_path)
        tg._reset_config(None)

        hunks = tg._diff_hunks(staged=True)
        key = str((tmp_path / "a.cpp").resolve())
        assert key in hunks
        assert hunks[key] == {2}

    def test_multiple_added_lines(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._repo(tmp_path)
        self._commit(tmp_path, "a.cpp", "a\nb\n")
        (tmp_path / "a.cpp").write_text("a\nx\ny\nb\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(tmp_path), "add", "a.cpp"], check=True)

        monkeypatch.chdir(tmp_path)
        tg._set_root(tmp_path)
        tg._reset_config(None)

        hunks = tg._diff_hunks(staged=True)
        assert hunks[str((tmp_path / "a.cpp").resolve())] == {2, 3}

    def test_no_changes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._repo(tmp_path)
        self._commit(tmp_path, "a.cpp", "a\n")
        monkeypatch.chdir(tmp_path)
        tg._set_root(tmp_path)
        tg._reset_config(None)
        assert tg._diff_hunks(staged=True) == {}


# -- include graph and header mapping -------------------------------------


class TestIncludeGraph:
    """A changed header must map to the translation units that include it."""

    def _root(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "src").mkdir(exist_ok=True)
        (tmp_path / "tidygate.toml").write_text('source_roots = ["src"]\n', encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        tg._set_root(tmp_path)
        tg._reset_config(None)

    def test_direct_include(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._root(tmp_path, monkeypatch)
        (tmp_path / "src" / "a.cpp").write_text('#include "b.h"\n', encoding="utf-8")
        (tmp_path / "src" / "b.h").write_text("", encoding="utf-8")

        graph = tg._build_include_graph()
        b_h = (tmp_path / "src" / "b.h").resolve()
        a_cpp = (tmp_path / "src" / "a.cpp").resolve()
        assert b_h in graph
        assert a_cpp in graph[b_h]

    def test_transitive_include(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._root(tmp_path, monkeypatch)
        (tmp_path / "src" / "a.cpp").write_text('#include "b.h"\n', encoding="utf-8")
        (tmp_path / "src" / "b.h").write_text('#include "c.h"\n', encoding="utf-8")
        (tmp_path / "src" / "c.h").write_text("", encoding="utf-8")

        graph = tg._build_include_graph()
        c_h = (tmp_path / "src" / "c.h").resolve()
        tus = tg._tus_for_headers({c_h}, graph)
        assert (tmp_path / "src" / "a.cpp").resolve() in tus

    def test_unrelated_header_maps_to_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._root(tmp_path, monkeypatch)
        (tmp_path / "src" / "a.cpp").write_text('#include "b.h"\n', encoding="utf-8")
        (tmp_path / "src" / "b.h").write_text("", encoding="utf-8")
        (tmp_path / "src" / "other.h").write_text("", encoding="utf-8")

        graph = tg._build_include_graph()
        tus = tg._tus_for_headers({(tmp_path / "src" / "other.h").resolve()}, graph)
        assert tus == set()

    def test_cycle_terminates(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._root(tmp_path, monkeypatch)
        (tmp_path / "src" / "a.cpp").write_text('#include "b.h"\n', encoding="utf-8")
        (tmp_path / "src" / "b.h").write_text('#include "c.h"\n', encoding="utf-8")
        (tmp_path / "src" / "c.h").write_text('#include "b.h"\n', encoding="utf-8")

        graph = tg._build_include_graph()
        tus = tg._tus_for_headers({(tmp_path / "src" / "c.h").resolve()}, graph)
        assert (tmp_path / "src" / "a.cpp").resolve() in tus


# -- the fixable rule ------------------------------------------------------


class TestFixable:
    """The single place the write rule lives: source root minus never-fix."""

    def _configure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                   never_fix: list[str]) -> tg.Config:
        for d in ("src", "test/tests"):
            (tmp_path / d).mkdir(parents=True, exist_ok=True)
        lines = ['source_roots = ["src", "test"]',
                 f"never_fix = {json.dumps(never_fix)}"]
        (tmp_path / "tidygate.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        tg._set_root(tmp_path)
        tg._reset_config(None)
        return tg.load_config()

    def test_inside_source_root_is_fixable(self, tmp_path: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
        self._configure(tmp_path, monkeypatch, [])
        assert tg._fixable((tmp_path / "src" / "a.cpp").resolve()) is True

    def test_excluded_by_never_fix(self, tmp_path: Path,
                                   monkeypatch: pytest.MonkeyPatch) -> None:
        self._configure(tmp_path, monkeypatch, ["test/**"])
        assert tg._fixable((tmp_path / "test" / "tests" / "a.cpp").resolve()) is False

    def test_exclusion_is_path_specific(self, tmp_path: Path,
                                        monkeypatch: pytest.MonkeyPatch) -> None:
        self._configure(tmp_path, monkeypatch, ["test/**"])
        assert tg._fixable((tmp_path / "src" / "a.cpp").resolve()) is True

    def test_outside_every_root_is_not_fixable(self, tmp_path: Path,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
        self._configure(tmp_path, monkeypatch, [])
        assert tg._fixable((tmp_path / "docs" / "a.cpp").resolve()) is False
