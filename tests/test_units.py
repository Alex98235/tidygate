"""
Unit accounting: what counts as a translation unit, and what counts as one
that ran.

A unit is one compile command. Counting commands rather than files means a
file built by several targets is checked in each configuration, and a command
that never ran is named instead of being averaged away. A unit is analysed
unless clang-tidy itself crashes (exit outside {0, 1}); a compile error
reported by clang-tidy is a real diagnostic, not a unit failure.

These tests pin both rules without needing clang on the machine.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import tidygate as tg


def _use_repo(repo: Path) -> None:
    """Point the tool at *repo* without leaving the process CWD inside it.

    ``conftest.reporoot`` also chdirs, which is right for the subprocess-based
    hook tests and wrong here: on Windows the temporary directory cannot be
    removed while it is still the working directory, so the fixture teardown
    fails after the assertions have passed.
    """
    tg._set_root(repo)
    tg._reset_config(None)


# -- what "failed" means ---------------------------------------------------


class TestUnitFailed:
    @pytest.mark.parametrize(
        "returncode, output, expected",
        [
            # A clean run.
            (0, "", False),
            # Findings promoted to errors: the unit ran, it found something.
            (1, "a.cpp:3:5: error: x [misc-const-correctness]", False),
            # A compile error is a real diagnostic, not a unit failure.
            # clang-tidy ran and found something actionable, so the unit
            # counts as analysed. The scope and hunk filters decide whether
            # to block the commit.
            (1, "error: 'lua.h' file not found [clang-diagnostic-error]", False),
            (
                1,
                "error: 'lua.h' file not found [clang-diagnostic-error]\n"
                "Error while processing transaction.cpp.",
                False,
            ),
            # The analyser itself dying (crash, OOM, signal).
            (2, "", True),
            (139, "", True),
        ],
    )
    def test_classification(
        self, returncode: int, output: str, expected: bool
    ) -> None:
        assert tg._unit_failed(returncode, output) is expected

    def test_clean_exit_is_always_clean(self) -> None:
        """Exit 0 means the tool ran even if its output contains an error tag."""
        assert tg._unit_failed(0, "error: bad [clang-diagnostic-error]") is False


# -- what is a translation unit --------------------------------------------


class TestTidySources:
    def test_source_suffixes_are_units(self, repo_with_db: Path) -> None:
        _use_repo(repo_with_db)
        assert tg._is_tidy_source(Path("a.cpp"))
        assert tg._is_tidy_source(Path("a.h"))
        assert tg._is_tidy_source(Path("a.hpp"))

    def test_a_resource_script_is_not(self, repo_with_db: Path) -> None:
        """windres entries are compilations, not translation units."""
        _use_repo(repo_with_db)
        assert not tg._is_tidy_source(Path("dpi.rc"))


# -- one database per compile-db entry -------------------------------------


class TestUnitDatabases:
    def test_duplicate_entries_each_get_their_own_database(
        self, repo_with_db: Path
    ) -> None:
        """Two targets compiling one file stay two units."""
        _use_repo(repo_with_db)
        db_path = repo_with_db / "build" / "compile_commands.json"
        entry = json.loads(db_path.read_text(encoding="utf-8"))[0]
        debug = dict(entry)
        debug["command"] = entry["command"].replace("clang++", "clang++ -DDEBUG")
        db_path.write_text(json.dumps([entry, debug], indent=2), encoding="utf-8")

        db_dir = repo_with_db / "build" / "tidygate-units"
        db_dir.mkdir()
        unit_dirs = tg._write_unit_databases(
            json.loads(db_path.read_text(encoding="utf-8")), db_dir
        )

        assert len(unit_dirs) == 2
        commands = []
        for unit_dir in unit_dirs:
            entries = json.loads(
                (unit_dir / "compile_commands.json").read_text(encoding="utf-8")
            )
            assert len(entries) == 1
            commands.append(entries[0]["command"])
        assert commands[0] != commands[1]


class TestAnalyzeAccounting:
    @pytest.fixture
    def duplicate_db(self, repo_with_db: Path) -> Path:
        _use_repo(repo_with_db)
        db_path = repo_with_db / "build" / "compile_commands.json"
        entry = json.loads(db_path.read_text(encoding="utf-8"))[0]
        test_build = dict(entry)
        test_build["command"] = entry["command"].replace(
            "clang++", "clang++ -DBFWM_BUILD_TESTING"
        )
        db_path.write_text(
            json.dumps([entry, test_build], indent=2), encoding="utf-8"
        )
        tg.ensure_db(force=True)
        return repo_with_db

    def test_two_entries_are_two_analysed_units(
        self, duplicate_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[Path] = []

        def fake_run(unit_dir: Path, fixes_dir: Path, work_root: Path, jobs: int):
            seen.append(unit_dir)
            return 0, ""

        monkeypatch.setattr(tg, "_run_unit", fake_run)
        result = tg.analyze([str(duplicate_db / "src" / "a.cpp")])

        assert result["units"] == {"expected": 2, "analysed": 2, "failed": 0}
        assert len(seen) == 2
        assert result["returncode"] == 0

    def test_a_crashing_unit_is_counted_as_failed(
        self, duplicate_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = {"n": 0}

        def fake_run(unit_dir: Path, fixes_dir: Path, work_root: Path, jobs: int):
            calls["n"] += 1
            if calls["n"] == 1:
                # Simulate a tool crash (exit code outside {0, 1}).
                return 2, ""
            return 0, ""

        monkeypatch.setattr(tg, "_run_unit", fake_run)
        result = tg.analyze([str(duplicate_db / "src" / "a.cpp")])

        assert result["units"] == {"expected": 2, "analysed": 1, "failed": 1}

    def test_a_resource_script_entry_is_not_a_unit(
        self, repo_with_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _use_repo(repo_with_db)
        db_path = repo_with_db / "build" / "compile_commands.json"
        entry = json.loads(db_path.read_text(encoding="utf-8"))[0]
        resource = dict(entry)
        resource["file"] = str(repo_with_db / "src" / "dpi.rc")
        resource["command"] = entry["command"].replace("clang++", "windres")
        db_path.write_text(
            json.dumps([entry, resource], indent=2), encoding="utf-8"
        )
        tg.ensure_db(force=True)

        seen: list[Path] = []

        def fake_run(unit_dir: Path, fixes_dir: Path, work_root: Path, jobs: int):
            seen.append(unit_dir)
            return 0, ""

        monkeypatch.setattr(tg, "_run_unit", fake_run)
        result = tg.analyze(
            [
                str(repo_with_db / "src" / "a.cpp"),
                str(repo_with_db / "src" / "dpi.rc"),
            ]
        )

        assert result["units"] == {"expected": 1, "analysed": 1, "failed": 0}
        assert len(seen) == 1
