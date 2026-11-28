"""
Tests for hook installation.

Hook files live outside the working tree, so their location cannot be derived
from the repository root. These pin the two shapes that matter: an ordinary
checkout, where .git is a directory, and a linked worktree, where .git is a
file pointing at the main checkout.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import tidygate as tg


def _git(root: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr}")
    return r.stdout


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "a@b")
    _git(repo, "config", "user.name", "t")
    (repo / "src").mkdir()
    (repo / "src" / "a.cpp").write_text("int main() { return 0; }\n", encoding="utf-8")
    (repo / "tidygate.toml").write_text('source_roots = ["src"]\n', encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    monkeypatch.chdir(repo)
    tg._set_root(repo)
    tg._reset_config(None)
    return repo


class TestHooksDirectory:
    def test_ordinary_checkout_uses_git_hooks(self, checkout: Path) -> None:
        assert tg._hooks_dir() == checkout / ".git" / "hooks"

    def test_install_writes_the_hook(self, checkout: Path) -> None:
        result = tg.install_hook()
        hook = checkout / ".git" / "hooks" / "pre-commit"
        assert hook.is_file()
        assert "tidygate hook" in hook.read_text(encoding="utf-8")
        assert result["installed"] == hook.as_posix()

    def test_linked_worktree_uses_the_shared_hooks_directory(
        self, checkout: Path, tmp_path: Path
    ) -> None:
        """In a worktree .git is a file, so the old REPO_ROOT/.git/hooks failed."""
        worktree = tmp_path / "wt"
        _git(checkout, "worktree", "add", "-q", str(worktree), "-b", "hook-test")

        tg._set_root(worktree)
        tg._reset_config(None)
        hooks = tg._hooks_dir()
        assert hooks.is_dir()
        assert hooks == checkout / ".git" / "hooks"
        assert not (worktree / ".git").is_dir()

        result = tg.install_hook()
        assert Path(result["installed"]).is_file()
        assert Path(result["installed"]).parent == hooks
