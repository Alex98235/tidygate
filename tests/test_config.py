"""
Tests for configuration loading and validation.

Every case here is a way the gate can silently examine the wrong files. A
misconfigured root or a regex assembled from nothing looks exactly like a
clean run, which is why each of these has to fail loudly and name the key.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import tidygate as tg


def _root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, toml: str) -> Path:
    monkeypatch.chdir(tmp_path)
    tg._set_root(tmp_path)
    tg._reset_config(None)
    (tmp_path / "tidygate.toml").write_text(toml, encoding="utf-8")
    return tmp_path


def _touch(*paths: Path) -> None:
    for path in paths:
        path.mkdir(parents=True, exist_ok=True)


class TestMissingConfig:
    def test_no_config_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        tg._set_root(tmp_path)
        tg._reset_config(None)
        with pytest.raises(SystemExit) as exc:
            tg.load_config()
        assert exc.value.code == 2

    def test_message_names_the_command_that_writes_one(self, tmp_path: Path,
                                                      monkeypatch: pytest.MonkeyPatch,
                                                      capsys: pytest.CaptureFixture[str]) -> None:
        monkeypatch.chdir(tmp_path)
        tg._set_root(tmp_path)
        tg._reset_config(None)
        with pytest.raises(SystemExit):
            tg.load_config()
        err = capsys.readouterr().err
        assert "tidygate.toml" in err
        assert "tidygate init" in err


class TestSourceRoots:
    def test_missing_directory_is_fatal(self, tmp_path: Path,
                                        monkeypatch: pytest.MonkeyPatch,
                                        capsys: pytest.CaptureFixture[str]) -> None:
        _root(tmp_path, monkeypatch, 'source_roots = ["src", "nope"]\n')
        _touch(tmp_path / "src")
        with pytest.raises(SystemExit):
            tg.load_config()
        err = capsys.readouterr().err
        assert "source_roots" in err and "nope" in err

    def test_empty_list_is_fatal(self, tmp_path: Path,
                                 monkeypatch: pytest.MonkeyPatch) -> None:
        _root(tmp_path, monkeypatch, 'source_roots = []\n')
        with pytest.raises(SystemExit):
            tg.load_config()

    def test_absent_key_is_fatal(self, tmp_path: Path,
                                 monkeypatch: pytest.MonkeyPatch) -> None:
        _root(tmp_path, monkeypatch, 'never_fix = []\n')
        with pytest.raises(SystemExit):
            tg.load_config()

    @pytest.mark.parametrize("escape", ["../outside", "src/../../outside", "/etc"])
    def test_path_escaping_the_repository_is_fatal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str], escape: str
    ) -> None:
        _root(tmp_path, monkeypatch, f'source_roots = ["{escape}"]\n')
        with pytest.raises(SystemExit):
            tg.load_config()
        assert "outside the repository" in capsys.readouterr().err

    def test_relative_root_is_accepted(self, tmp_path: Path,
                                       monkeypatch: pytest.MonkeyPatch) -> None:
        _root(tmp_path, monkeypatch, 'source_roots = ["src", "include"]\n')
        _touch(tmp_path / "src", tmp_path / "include")
        cfg = tg.load_config()
        assert [p.name for p in cfg.source_roots] == ["src", "include"]


class TestNeverFix:
    def test_absolute_pattern_is_fatal(self, tmp_path: Path,
                                       monkeypatch: pytest.MonkeyPatch,
                                       capsys: pytest.CaptureFixture[str]) -> None:
        _root(tmp_path, monkeypatch,
              'source_roots = ["src"]\nnever_fix = ["/test/**"]\n')
        _touch(tmp_path / "src")
        with pytest.raises(SystemExit):
            tg.load_config()
        assert "root-relative" in capsys.readouterr().err

    def test_empty_pattern_is_fatal(self, tmp_path: Path,
                                    monkeypatch: pytest.MonkeyPatch) -> None:
        _root(tmp_path, monkeypatch,
              'source_roots = ["src"]\nnever_fix = [""]\n')
        _touch(tmp_path / "src")
        with pytest.raises(SystemExit):
            tg.load_config()

    def test_matching_nothing_is_not_fatal(self, tmp_path: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
        """A stale exclusion is untidy, not broken - unlike a stale root."""
        _root(tmp_path, monkeypatch,
              'source_roots = ["src"]\nnever_fix = ["does/not/exist/**"]\n')
        _touch(tmp_path / "src")
        cfg = tg.load_config()
        assert cfg.never_fix == ("does/not/exist/**",)


class TestHeaderFilter:
    def test_generated_from_source_roots(self, tmp_path: Path,
                                         monkeypatch: pytest.MonkeyPatch) -> None:
        _root(tmp_path, monkeypatch,
              'source_roots = ["src", "include", "test/tests"]\n')
        _touch(tmp_path / "src", tmp_path / "include", tmp_path / "test" / "tests")
        cfg = tg.load_config()
        assert "src" in cfg.header_filter
        assert "include" in cfg.header_filter
        # The whole tree, not just files with a directory below the root.
        assert "(/\\\\" not in cfg.header_filter or ".*)?" in cfg.header_filter

    def test_invalid_regex_is_fatal(self, tmp_path: Path,
                                    monkeypatch: pytest.MonkeyPatch,
                                    capsys: pytest.CaptureFixture[str]) -> None:
        _root(tmp_path, monkeypatch,
              'source_roots = ["src"]\nheader_filter = "([unclosed"\n')
        _touch(tmp_path / "src")
        with pytest.raises(SystemExit):
            tg.load_config()
        assert "not a valid regex" in capsys.readouterr().err

    def test_explicit_filter_is_kept(self, tmp_path: Path,
                                     monkeypatch: pytest.MonkeyPatch) -> None:
        _root(tmp_path, monkeypatch,
              'source_roots = ["src"]\nheader_filter = "my/own/.+"\n')
        _touch(tmp_path / "src")
        assert tg.load_config().header_filter == "my/own/.+"


class TestSuffixesAndDatabase:
    def test_suffix_without_dot_is_fatal(self, tmp_path: Path,
                                         monkeypatch: pytest.MonkeyPatch) -> None:
        _root(tmp_path, monkeypatch,
              'source_roots = ["src"]\nsuffixes = ["cpp"]\n')
        _touch(tmp_path / "src")
        with pytest.raises(SystemExit):
            tg.load_config()

    def test_defaults(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _root(tmp_path, monkeypatch, 'source_roots = ["src"]\n')
        _touch(tmp_path / "src")
        cfg = tg.load_config()
        assert ".cpp" in cfg.suffixes
        assert cfg.compile_db.name == "compile_commands.json"

    def test_work_dir_follows_the_compile_database(self, tmp_path: Path,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
        _root(tmp_path, monkeypatch,
              'source_roots = ["src"]\ncompile_db = "out/db/compile_commands.json"\n')
        _touch(tmp_path / "src")
        cfg = tg.load_config()
        assert cfg.work_dir.parent.name == "db"
        assert cfg.work_dir.name == ".tidygate"


class TestMalformedInput:
    def test_broken_toml(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                         capsys: pytest.CaptureFixture[str]) -> None:
        _root(tmp_path, monkeypatch, 'source_roots = ["src"\n')
        with pytest.raises(SystemExit):
            tg.load_config()
        assert "tidygate.toml" in capsys.readouterr().err

    def test_wrong_type(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _root(tmp_path, monkeypatch, 'source_roots = "src"\n')
        with pytest.raises(SystemExit):
            tg.load_config()


class TestInit:
    def test_writes_a_loadable_template(self, tmp_path: Path,
                                        monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        tg._set_root(tmp_path)
        tg._reset_config(None)
        # The template's defaults name src and include, so both must exist for
        # the written file to load: a root that does not exist is fatal.
        (tmp_path / "src").mkdir()
        (tmp_path / "include").mkdir()
        result = tg.init_config()
        assert Path(result["written"]).exists()

        cfg = tg.load_config()
        assert [p.name for p in cfg.source_roots] == ["src", "include"]

    def test_refuses_to_overwrite(self, tmp_path: Path,
                                  monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        tg._set_root(tmp_path)
        tg._reset_config(None)
        (tmp_path / "src").mkdir()
        tg.init_config()
        with pytest.raises(SystemExit) as exc:
            tg.init_config()
        assert exc.value.code == 2


class TestRootResolution:
    def test_from_a_subdirectory(self, tmp_path: Path,
                                 monkeypatch: pytest.MonkeyPatch) -> None:
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        deep = tmp_path / "a" / "b" / "c"
        deep.mkdir(parents=True)
        monkeypatch.chdir(deep)
        tg._set_root(None)
        tg._reset_config(None)
        assert tg.REPO_ROOT() == tmp_path.resolve()

    def test_outside_a_work_tree(self, tmp_path: Path,
                                 monkeypatch: pytest.MonkeyPatch,
                                 capsys: pytest.CaptureFixture[str]) -> None:
        monkeypatch.chdir(tmp_path)
        tg._set_root(None)
        tg._reset_config(None)
        with pytest.raises(SystemExit) as exc:
            tg.REPO_ROOT()
        assert exc.value.code == 2
        assert "--root" in capsys.readouterr().err

    def test_explicit_root_wins(self, tmp_path: Path,
                                monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        tg._set_root(tmp_path.resolve())
        assert tg.REPO_ROOT() == tmp_path.resolve()
