"""
pytest configuration and fixtures for the tidygate test suite.

The shared fixture constructs a throwaway git repository with a tiny C++
translation unit, a compile database and a .clang-tidy, all under a
tempfile.TemporaryDirectory. Tests can request ``repo`` for the path,
``cfg`` for a loaded Config, or ``view`` for a StagedView, each built on
the previous.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Iterator

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator as IterT

import tidygate as tg

REPO_DIR = Path(__file__).resolve().parent.parent
TOOL = str(REPO_DIR / "tidygate.py")


# -- helpers ---------------------------------------------------------------


def _git(root: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr}")
    return r.stdout


# -- fixtures --------------------------------------------------------------


@pytest.fixture
def repo() -> Iterator[Path]:
    """A temporary git repository with one C++ file and a compile database.

    The tree under *repo* is:
        .clang-tidy
        tidygate.toml
        src/a.cpp         -> ``int main() { return 0; }``
        build/compile_commands.json
    """
    with tempfile.TemporaryDirectory(prefix="tidygate-test-") as td:
        root = Path(td)
        _git(root, "init", "-q")
        _git(root, "config", "user.email", "test@tidygate")
        _git(root, "config", "user.name", "tidygate-test")

        (root / "src").mkdir()
        (root / ".clang-tidy").write_text(
            "Checks: -*,readability-*\n", encoding="utf-8"
        )

        yield root


def with_db(repo: Path, src_text: str = "int main() { return 0; }\n") -> None:
    """Add a C++ source file, its compile db entry and a minimal config."""
    (repo / "src" / "a.cpp").write_text(src_text, encoding="utf-8")
    _git(repo, "add", "src/a.cpp")

    db = [
        {
            "directory": str(repo),
            "file": str(repo / "src" / "a.cpp"),
            "command": "clang++ -std=c++20 -c src/a.cpp -o a.o",
        }
    ]
    (repo / "build").mkdir(exist_ok=True)
    (repo / "build" / "compile_commands.json").write_text(
        json.dumps(db, indent=2), encoding="utf-8"
    )

    (repo / "tidygate.toml").write_text(
        'source_roots = ["src"]\ncompile_db = "build/compile_commands.json"\n',
        encoding="utf-8",
    )

    _git(repo, "commit", "-qm", "init")


@pytest.fixture
def repo_with_db(repo: Path) -> Iterator[Path]:
    """Like *repo*, but with a committed C++ file and a compile database."""
    with_db(repo)
    yield repo
    tg._remove_view(getattr(tg, "_SCRATCH", None))


def reporoot(repo: Path, *, commit: str | None = None) -> None:
    """Pin the tool's root resolution to *repo* and reset the cached config."""
    os.chdir(str(repo))
    tg._set_root(repo)
    tg._reset_config(None)
    if commit:
        _git(repo, "commit", "-qm", commit)


@pytest.fixture
def cfg(repo_with_db: Path) -> tg.Config:
    """A loaded Config pointing at *repo_with_db*."""
    reporoot(repo_with_db)
    return tg.load_config()


# -- platform markers -----------------------------------------------------


def clang_toolchain_available() -> bool:
    """True when clang-tidy, clang-format and run-clang-tidy are usable here.

    Checked through the tool's own discovery functions rather than
    shutil.which: run-clang-tidy ships as an extensionless Python script, which
    shutil.which does not find on Windows, yet the tool locates it through a
    sibling probe next to clang-tidy.
    """
    return all(
        fn() is not None
        for fn in (
            tg.find_clang_tidy,
            tg.find_clang_format,
            tg.find_run_clang_tidy,
            tg.find_clang_apply_replacements,
        )
    )


clang_required = pytest.mark.skipif(
    not clang_toolchain_available(),
    reason="requires clang-tidy, clang-format and run-clang-tidy on PATH",
)
