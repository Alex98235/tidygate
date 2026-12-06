#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=2"]
# ///
"""tidygate - a clang-tidy / clang-format pre-commit gate.

Why this exists
---------------
Running clang-tidy serially over the whole tree takes tens of minutes, and
naively parallelising it corrupts shared headers: clang-tidy's `--fix` /
`--fix-notes` write source in place, so two translation units fixing the same
header race each other.

This tool splits the work the way LLVM's own `run-clang-tidy` does:

  * analyze - runs every target translation unit in parallel, each with
    ``--export-fixes`` into its own file. Analysis never writes source.
  * fix     - applies the source-file replacements once, serially, with
    ``clang-apply-replacements`` (dedupes identical header fixes). Paths on
    the configured never-fix list are skipped; clang-tidy can rewrite tokens
    inside function-like macros and break code that compiled before.
  * format  - runs clang-format, one process per file, in parallel.

Scoping
-------
``analyze`` and ``format`` inspect only staged files by default, and ``format``
is a dry run unless ``--write`` is given. ``--all`` widens either command to
the whole source tree. A changed *header* has no compile command of its own,
so it is mapped to the translation units that include it and those are
analyzed instead - a header-only change is still covered.

The same engine is exposed as a CLI and as a stdio MCP server:

    uv run tidygate.py <command> ...
    uv run tidygate.py mcp
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import NoReturn

# --------------------------------------------------------------------------
# Paths and constants
# --------------------------------------------------------------------------

SOURCE_SUFFIXES = (".cpp", ".h", ".hpp")
DEFAULT_JOBS = max(1, min(8, os.cpu_count() or 4))


def _version() -> str:
    """The installed distribution version, or a placeholder when run as a file.

    pyproject.toml is the single source of truth: reading the installed
    metadata avoids a second constant that can drift from it. Running the
    module directly (uv script mode, tests) has no distribution to read.
    """
    try:
        return version("tidygate")
    except PackageNotFoundError:
        return "0+unknown"

# Repository identity. Nothing here is resolved at import time: locating the
# repository runs git, and that must happen when a command runs, not when the
# module is imported (the MCP server and the tests import it too).
ROOT_OVERRIDE: Path | None = None


def _die(message: str) -> NoReturn:
    print(f"tidygate: {message}", file=sys.stderr)
    raise SystemExit(2)


def _run_root() -> Path | None:
    """The repository root, or None when it cannot be determined.

    Order: an explicit ``--root``, then the enclosing git work tree. git walks
    upwards itself, so this answers the same from any depth. The result is
    cached once found, so it is never resolved again in the same process.
    """
    global ROOT_OVERRIDE
    if ROOT_OVERRIDE is not None:
        return ROOT_OVERRIDE

    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=Path.cwd(),
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        _die(
            f"could not run git ({exc}) - is git installed and on PATH? "
            "tidygate needs git to find the repository root"
        )
    if proc.returncode != 0:
        return None
    out = proc.stdout.strip()
    if not out:
        return None
    ROOT_OVERRIDE = Path(out).resolve()
    return ROOT_OVERRIDE


def REPO_ROOT() -> Path:  # noqa: N802 - called like a constant, never assigned
    """The repository root, or exit with an actionable message."""
    root = _run_root()
    if root is None:
        _die(
            f"no git work tree at or above {Path.cwd().as_posix()} - "
            "run inside a repository or pass --root PATH"
        )
    return root


def _set_root(root: Path | None) -> None:
    """Pin the repository root for this process (``--root``)."""
    global ROOT_OVERRIDE
    ROOT_OVERRIDE = None if root is None else root.resolve()


_CONFIG: Config | None = None


def CFG() -> Config:  # noqa: N802 - called like a constant, cached, never assigned
    """The loaded configuration, read once per process."""
    global _CONFIG
    if _CONFIG is None:
        _CONFIG = load_config()
    return _CONFIG


def _reset_config(config: Config | None = None) -> None:
    """Drop the cached configuration (tests, and --root handling)."""
    global _CONFIG
    _CONFIG = config


def config_path() -> Path:
    return REPO_ROOT() / CONFIG_NAME


def BUILD_DIR() -> Path:  # noqa: N802
    return REPO_ROOT() / "build"



# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
#
# One file, <root>/tidygate.toml, resolved once per process. Nothing is
# discovered by walking upwards: the git toplevel is the anchor, and a caller
# outside a work tree passes --root. A gate that silently matches no files
# looks exactly like a gate that passes, so every path rule below is checked
# when the config loads rather than when a target list comes back empty.

CONFIG_NAME = "tidygate.toml"

CONFIG_TEMPLATE = """\
# tidygate.toml - repository configuration for tidygate.
# Every path is relative to the repository root (the git toplevel) and may not
# escape it. Only the keys you need have to be present.

# Roots scanned for sources. Each must exist.
source_roots = ["src", "include"]

# Paths inside source_roots that are analysed and formatted but never written.
# `*` does not cross a directory separator; `**` does. So "test/**" covers the
# whole test tree, while "test/*.cpp" is only the files directly inside it.
never_fix = []

# clang-tidy's -header-filter. Generated from source_roots when absent.
# header_filter = .*[/\\\\](src|include)([/\\\\].*)?$

# File suffixes treated as C/C++ sources.
# suffixes = [".cpp", ".h", ".hpp", ".cc", ".cxx", ".hh"]

# Compile database, relative to the root. tidygate never builds your project.
compile_db = "build/compile_commands.json"

# Where sessions and the transformed database are kept. Under the compile
# database's directory unless you say otherwise.
# work_dir = "build/.tidygate"
"""


class Config:
    """Resolved configuration. Built by :func:`load_config`, never by hand."""

    __slots__ = (
        "path",
        "root",
        "source_roots",
        "never_fix",
        "header_filter",
        "suffixes",
        "compile_db",
        "db_cache",
        "work_dir",
        "sessions_dir",
        "current_session",
    )

    def __init__(self, **fields: object) -> None:
        for name in self.__slots__:
            setattr(self, name, fields[name])

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Config {self.path}>"


# --- globs ---------------------------------------------------------------
#
# The pattern language is deliberately small and documented: `*` and `?` stop
# at a directory separator, `**` crosses them. fnmatch cannot express that (it
# maps `**` onto `*`), and PurePath.full_match needs 3.13, so the matcher is
# written out here and covered by its own tests.

_GLOB_CACHE: dict[str, re.Pattern[str]] = {}


def _segment_regex(segment: str) -> str:
    out = []
    for char in segment:
        if char == "*":
            out.append(r"[^/]*")
        elif char == "?":
            out.append(r"[^/]")
        else:
            out.append(re.escape(char))
    return "".join(out)


def _glob_regex(pattern: str) -> re.Pattern[str]:
    """Compile a slash-separated glob into a matcher for root-relative paths.

    ``*`` and ``?`` stop at ``/``; a ``**`` segment spans any number of
    directories, including none. A pattern whose final segment is ``**``, or a
    literal (wildcard-free) final segment, also covers everything beneath it:
    ``test``, ``test/**`` and ``test/`` all mean the whole test tree, which is
    what a person writing an exclusion list means. A final segment that does
    contain a wildcard does not swallow subdirectories, so ``test/*.cpp`` is
    one level only and ``*.md`` is the files at the repository root.
    """
    cached = _GLOB_CACHE.get(pattern)
    if cached is not None:
        return cached

    segments = [s for s in pattern.replace("\\", "/").strip("/").split("/") if s]
    if segments == ["**"]:
        regex = re.compile(".*")
        _GLOB_CACHE[pattern] = regex
        return regex

    deep_tail = bool(segments) and segments[-1] == "**"
    if deep_tail:
        segments = segments[:-1]
    literal_last = bool(segments) and not any(c in segments[-1] for c in "*?")

    body = []
    for index, segment in enumerate(segments):
        last = index == len(segments) - 1
        if segment == "**":
            body.append("(?:[^/]+/)*")
        else:
            body.append(_segment_regex(segment) + ("" if last else "/"))

    tail = "(?:/.*)?" if (deep_tail or literal_last) else ""
    regex = re.compile("^" + "".join(body) + tail + "$")
    _GLOB_CACHE[pattern] = regex
    return regex


def glob_match(pattern: str, relpath: str) -> bool:
    """True when *relpath* (POSIX, root-relative) matches *pattern*."""
    return _glob_regex(pattern).match(relpath.replace("\\", "/").strip("/")) is not None


# --- loading -------------------------------------------------------------


def _config_error(path: Path, key: str, problem: str) -> NoReturn:
    _die(f"{path.as_posix()}: {key} {problem}")


def _as_str_list(path: Path, key: str, value: object) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        _config_error(path, key, "must be a list of strings")
    return list(value)


def _resolve_inside(path: Path, root: Path, key: str, value: str) -> Path:
    """Resolve *value* against *root*, refusing anything that escapes it."""
    candidate = Path(value)
    resolved = (candidate if candidate.is_absolute() else root / candidate).resolve()
    if resolved != root and root not in resolved.parents:
        _config_error(path, key, f"points outside the repository: {value!r}")
    return resolved


def load_config(root: Path | None = None, path: Path | None = None) -> Config:
    """Read and validate <root>/tidygate.toml.

    Exits 2, naming the file and the key, for anything that would make the
    gate examine the wrong files.
    """
    root = (root or REPO_ROOT()).resolve()
    cfg_path = path or (root / CONFIG_NAME)
    if not cfg_path.is_file():
        _die(
            f"no {CONFIG_NAME} at {cfg_path.as_posix()} - "
            "run `tidygate init` to write one"
        )

    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        _die(f"{cfg_path.as_posix()}: {exc}")
    except OSError as exc:
        _die(f"{cfg_path.as_posix()}: {exc}")

    roots_raw = data.get("source_roots")
    if not roots_raw:
        _config_error(cfg_path, "source_roots", "must list at least one directory")
    source_roots = []
    for entry in _as_str_list(cfg_path, "source_roots", roots_raw):
        directory = _resolve_inside(cfg_path, root, "source_roots", entry)
        if not directory.is_dir():
            _config_error(
                cfg_path, "source_roots", f"names a directory that does not exist: {entry!r}"
            )
        source_roots.append(directory)

    never_fix = _as_str_list(cfg_path, "never_fix", data.get("never_fix", []))
    for pattern in never_fix:
        if not pattern.strip():
            _config_error(cfg_path, "never_fix", "contains an empty pattern")
        if pattern.startswith("/"):
            _config_error(
                cfg_path, "never_fix", f"must be root-relative, not absolute: {pattern!r}"
            )

    suffixes = tuple(
        _as_str_list(cfg_path, "suffixes", data.get("suffixes", list(SOURCE_SUFFIXES)))
    )
    bad = [s for s in suffixes if not s.startswith(".")]
    if bad:
        _config_error(cfg_path, "suffixes", f"entries must start with a dot: {bad}")

    compile_db = data.get("compile_db", "build/compile_commands.json")
    if not isinstance(compile_db, str):
        _config_error(cfg_path, "compile_db", "must be a string path")
    compile_db_path = _resolve_inside(cfg_path, root, "compile_db", compile_db)

    work_raw = data.get("work_dir")
    if work_raw is None:
        work_dir = compile_db_path.parent / ".tidygate"
    elif isinstance(work_raw, str):
        work_dir = _resolve_inside(cfg_path, root, "work_dir", work_raw)
    else:
        _config_error(cfg_path, "work_dir", "must be a string path")

    header_filter = data.get("header_filter")
    if header_filter is None:
        header_filter = make_header_filter(root, tuple(source_roots))
    elif not isinstance(header_filter, str):
        _config_error(cfg_path, "header_filter", "must be a string regex")
    else:
        try:
            re.compile(header_filter)
        except re.error as exc:
            _config_error(cfg_path, "header_filter", f"is not a valid regex: {exc}")

    return Config(
        path=cfg_path,
        root=root,
        source_roots=tuple(source_roots),
        never_fix=tuple(never_fix),
        header_filter=header_filter,
        suffixes=suffixes,
        compile_db=compile_db_path,
        db_cache=work_dir / "compile_commands.json",
        work_dir=work_dir,
        sessions_dir=work_dir / "sessions",
        current_session=work_dir / "current-session",
    )


def make_header_filter(root: Path, source_roots: tuple[Path, ...]) -> str:
    """Build clang-tidy's -header-filter from the source roots.

    Anything inside a root matches, including a file sitting directly in it:
    the trailing part is optional, because requiring a separator after the root
    silently drops headers at the top of the tree.
    """
    parts = []
    for directory in source_roots:
        rel = directory.relative_to(root)
        parts.append(r"[/\\]".join(re.escape(part) for part in rel.parts))
    if not parts:
        return ""
    return r".*[/\\](" + "|".join(parts) + r")([/\\].*)?$"


def init_config(root: Path | None = None) -> dict:
    """Write CONFIG_TEMPLATE, refusing to overwrite an existing config."""
    root = (root or REPO_ROOT()).resolve()
    path = root / CONFIG_NAME
    if path.exists():
        _die(f"{path.as_posix()} already exists")
    path.write_text(CONFIG_TEMPLATE, encoding="utf-8", newline="\n")
    return {"written": path.as_posix()}


# --------------------------------------------------------------------------
# Tool discovery
# --------------------------------------------------------------------------


def _sibling(name: str) -> str | None:
    """Find a tool sitting next to clang-tidy (run-clang-tidy has no .exe)."""
    tidy = shutil.which("clang-tidy")
    if not tidy:
        return None
    for candidate in (Path(tidy).parent / name, Path(tidy).parent / f"{name}.exe"):
        if candidate.exists():
            return str(candidate)
    return None


def clang_tidy() -> str:
    return shutil.which("clang-tidy") or _sibling("clang-tidy") or _die("clang-tidy not found")


def clang_format() -> str:
    return shutil.which("clang-format") or _sibling("clang-format") or _die("clang-format not found")


def find_clang_tidy() -> str | None:
    """clang-tidy's path, or None. For callers that report rather than run."""
    return shutil.which("clang-tidy") or _sibling("clang-tidy")


def find_clang_format() -> str | None:
    """clang-format's path, or None. For callers that report rather than run."""
    return shutil.which("clang-format") or _sibling("clang-format")


def find_run_clang_tidy() -> str | None:
    """run-clang-tidy's path, or None."""
    return shutil.which("run-clang-tidy") or _sibling("run-clang-tidy")


def find_clang_apply_replacements() -> str | None:
    """clang-apply-replacements' path, or None."""
    return shutil.which("clang-apply-replacements") or _sibling("clang-apply-replacements")


def run_clang_tidy() -> str:
    found = shutil.which("run-clang-tidy") or _sibling("run-clang-tidy")
    return found or _die("run-clang-tidy not found (ships with LLVM)")


def clang_apply_replacements() -> str:
    found = shutil.which("clang-apply-replacements") or _sibling("clang-apply-replacements")
    return found or _die("clang-apply-replacements not found")


# --------------------------------------------------------------------------
# Compile database
# --------------------------------------------------------------------------

# MSYS2 reports POSIX drive paths (/C/...) in compile databases. The rewrite is
# Windows-only: on a POSIX host /C/ could legitimately be a directory name.
# The pattern matches a single-letter drive followed by real path content, so
# -I/C/msys64/... and --sysroot=/C/sdk both convert while /usr/include does not.
_DRIVE_RE = re.compile(r"(?<!/)/([A-Za-z])/(?=[\w.])")
_CONVERT_DRIVES = os.name == "nt"
_RSP_RE = re.compile(r"@([^\s]+\.rsp)")


def _transform_command(command: str, directory: str) -> str:
    """Normalize a compile_commands.json command entry for clang-tidy.

    Converts POSIX drive paths (/C/...) to native (C:/...) and expands
    response files, whose contents are already native.
    """
    if _CONVERT_DRIVES:
        command = _DRIVE_RE.sub(r"\1:/", command)
    command = command.replace("\\", "/")

    def expand(match: re.Match[str]) -> str:
        rsp = Path(directory) / match.group(1)
        try:
            return rsp.read_text(encoding="utf-8", errors="replace").strip() + " "
        except OSError:
            return match.group(0)

    return _RSP_RE.sub(expand, command)


def _map_target(path: Path | str, view_root: Path, invert: bool = False) -> Path:
    """Translate a path between the repository and a materialised view.

    A compile database written for the repository describes files under the
    repository root. Analysis runs in a view holding the same relative layout,
    so the only translation needed is the root prefix in either direction.
    """
    resolved = Path(path).resolve()
    from_root, to_root = (REPO_ROOT(), view_root) if not invert else (view_root, REPO_ROOT())
    try:
        return to_root / resolved.relative_to(from_root)
    except ValueError:
        return resolved


def ensure_db(force: bool = False) -> Path:
    """Return a clang-tidy friendly compile database, regenerating if stale.

    The cached database is canonical: every path in it is in repository space,
    regardless of whether the analysis later runs against a materialised view.
    Translation into a view belongs to the caller, which writes a session-local
    copy - a cache keyed on view paths would be rebuilt on every hook run.
    """
    cfg = CFG()
    src, cache, work = cfg.compile_db, cfg.db_cache, cfg.work_dir
    if not src.exists():
        _die(
            f"missing {cfg.compile_db.as_posix()} - tidygate does not build the "
            "project; generate a compile database and point compile_db at it"
        )
    fresh = cache.exists() and cache.stat().st_mtime >= src.stat().st_mtime
    if fresh and not force:
        return cache

    entries = json.loads(src.read_text(encoding="utf-8-sig"))
    for entry in entries:
        if entry.get("command"):
            entry["command"] = _transform_command(entry["command"], entry.get("directory", ""))
        # Normalise path separators: clang-tidy matches its source argument
        # against the file field by string comparison, so a path carrying
        # backslashes never matches one resolved through pathlib.
        for key in ("file", "directory"):
            if entry.get(key):
                entry[key] = entry[key].replace("\\", "/")

    work.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(entries, indent=2), encoding="utf-8")
    return cache


def _view_database(entries: list[dict], work_root: Path) -> list[dict]:
    """Rewrite compile-db entries so they describe *work_root*.

    clang-tidy compiles what the database points at. Analysing a materialised
    view means every path in the database has to name the view, or the analysis
    silently re-reads the working tree - which is the exact defect the view
    exists to prevent. The command string is rewritten too: it usually contains
    the source path as well as -o and -I arguments that must follow.
    """
    out = []
    for entry in entries:
        copy = dict(entry)
        for key in ("file", "directory"):
            if copy.get(key):
                copy[key] = str(_map_target(Path(copy[key]), work_root))
        # The view holds tracked files only, so a mapped directory (typically
        # <view>/build) does not exist. clang-tidy launched with a missing
        # working directory dies with an illegal-instruction fault, so point
        # the entry at the view root, which always exists and has the same
        # relative layout.
        if copy.get("directory") and not Path(copy["directory"]).is_dir():
            copy["directory"] = str(work_root)
        if copy.get("command"):
            # Longest first, so a directory prefix is replaced before a file
            # path that happens to contain it as a substring.
            root = REPO_ROOT().as_posix()
            replacement = work_root.as_posix()
            copy["command"] = copy["command"].replace(root, replacement)
        out.append(copy)
    return out


def _db_entries() -> list[dict]:
    return json.loads(ensure_db().read_text(encoding="utf-8"))


def _is_tidy_source(path: Path) -> bool:
    """True when *path* is a file clang-tidy can analyse.

    The compile database also lists inputs for other compilers - a Windows
    resource script built by windres, for instance. Those are compilations but
    not translation units: handing one to clang-tidy yields a
    clang-diagnostic-error with no analysis behind it, which reads as a broken
    unit rather than as a file that was never in scope.
    """
    return path.suffix in CFG().suffixes


def _db_tus() -> set[Path]:
    """The translation units the compile database knows about."""
    tus: set[Path] = set()
    for entry in _db_entries():
        if not entry.get("file"):
            continue
        path = Path(entry["file"]).resolve()
        if _is_tidy_source(path):
            tus.add(path)
    return tus


# --------------------------------------------------------------------------
# Git + path helpers
# --------------------------------------------------------------------------


def _git(*args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=REPO_ROOT(), capture_output=True, text=True)
    return proc.stdout


def _diff_hunks(staged: bool = True) -> dict[str, set[int]]:
    """Parse git diff to get changed line numbers per file.

    Returns ``{absolute_file_path: set_of_changed_line_numbers}``.
    Used to filter clang-tidy findings to only lines the user actually
    touched, avoiding pre-existing findings in unchanged regions. The analysis
    runs against the staged content (see :func:`prepare_staged_view`), so the
    line numbers here describe the same revision the diagnostics were
    produced from.
    """
    cmd = ["diff", "--cached", "--unified=0"] if staged else ["diff", "--unified=0", "HEAD"]
    raw = _git(*cmd)
    if not raw.strip():
        return {}

    hunks: dict[str, set[int]] = {}
    current_file: str | None = None

    for line in raw.splitlines():
        if line.startswith("--- a/") or line.startswith("+++ b/"):
            path = line[6:]
            current_file = str(_abs(path))
            if current_file not in hunks:
                hunks[current_file] = set()
        elif line.startswith("@@"):
            m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", line)
            if m:
                start = int(m.group(1))
                count = int(m.group(2)) if m.group(2) else 1
                if current_file and current_file in hunks:
                    for i in range(start, start + count):
                        hunks[current_file].add(i)

    return hunks


def changed_files(staged: bool) -> list[str]:
    if staged:
        out = _git("diff", "--cached", "--name-only", "--diff-filter=ACM")
    else:
        out = _git("diff", "--name-only", "--diff-filter=ACM", "HEAD")
        out += _git("ls-files", "--others", "--exclude-standard")
    return sorted({line.strip() for line in out.splitlines() if line.strip()})


# --------------------------------------------------------------------------
# Staged-content view
# --------------------------------------------------------------------------
#
# The gate judges the *index*, but clang-tidy analyses a directory on disk and
# clang-format --dry-run reads the file. With an unstaged edit to a staged
# file, the two disagree: diagnostics for lines the user staged come back
# attributed to working-tree text and get dropped by the hunk filter, while
# findings on lines they never staged can block the commit. Neither is
# acceptable for a gate, so analysis runs against a materialisation of the
# index instead of against the user's working tree.
#
# `git checkout-index` is used rather than an extra worktree. A worktree is
# better when it applies - a page-cache-warm checkout, no per-file blame - but
# it only works when the index can be named by ref, which it cannot once
# anything is staged. Repositories large enough for the cost to matter are far
# past the point where a per-commit copy is the bottleneck. The copy holds only
# tracked files, which is also what makes the hunk filter exact: paths outside
# the index cannot appear in a diagnostic.
#
# One caveat the copy inherits: a *deleted* translation unit has no copy, so a
# staged deletion whose header is still included elsewhere leaves the analysis
# reporting that include rather than skipping it. Deleting a TU and staging it
# is not a common pre-commit shape, and being noisy about it is the safe
# direction.

_SCRATCH: Path | None = None


class StagedView:
    """A throwaway tree holding the staged content, or the root when clean."""

    __slots__ = ("path", "mode")

    def __init__(self, path: Path, mode: str) -> None:
        self.path = path
        self.mode = mode

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<StagedView {self.mode} {self.path}>"


def _index_differs_from_head() -> bool:
    """True when a commit would change something."""
    return bool(_git("diff", "--cached", "--name-only").strip())


def _rmtree(path: Path) -> None:
    """Delete a tree, working around Windows read-only checkout files."""
    def _force(func, target, _exc):
        os.chmod(target, 0o700)
        func(target)

    shutil.rmtree(path, onerror=_force)


def prepare_staged_view() -> StagedView:
    """Materialise the index when it differs from HEAD.

    An index identical to HEAD means the commit would change nothing, so there
    is nothing to compare against and the working tree is a faithful stand-in.

    A repository with no commits yet has no HEAD to diff against: the file list
    is then everything staged for the first commit.
    """
    global _SCRATCH
    root = REPO_ROOT()
    if not _index_differs_from_head():
        return StagedView(root, "none")

    scratch = Path(tempfile.mkdtemp(prefix="tidygate-"))
    try:
        proc = subprocess.run(
            ["git", "checkout-index", "-a", "-f", f"--prefix={scratch.as_posix()}/"],
            cwd=root,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        _rmtree(scratch)
        _die(f"could not materialise the staged files: {exc}")
    if proc.returncode != 0:
        _rmtree(scratch)
        _die(
            "could not materialise the staged files for analysis: "
            f"{(proc.stderr or proc.stdout).strip()}"
        )
    # Copy clang-tidy configuration into the view so analysis uses the same
    # checks as the working tree.
    _copy_clang_config(root, scratch)
    # Populate submodule directories: checkout-index only creates empty dirs
    # for submodule paths, but clang-tidy needs the actual source files to
    # analyse translation units that include headers via submodule references.
    _populate_submodules(scratch)
    _SCRATCH = scratch
    return StagedView(scratch, "checkout-index")


def _copy_clang_config(from_root: Path, to_root: Path) -> None:
    """Copy .clang-tidy and .clang-format from *from_root* into *to_root*.

    clang-tidy discovers these files by walking up from the source file, and
    the source files in the staged view live under a temp directory with no
    ancestor config. The repository's config files must be present at the view
    root so they apply at the same relative depth.
    """
    for name in (".clang-tidy", ".clang-format"):
        src = from_root / name
        if src.is_file():
            dst = to_root / name
            if not dst.exists():
                shutil.copy2(src, dst)


def _populate_submodules(scratch: Path) -> None:
    """Copy submodule content from the working tree into the staged view.

    ``git checkout-index`` creates an empty directory for each submodule path
    (the index holds a gitlink, not the submodule's files).  Translation units
    that include headers from a submodule cannot be analysed without those
    sources, so every submodule directory found in the scratch view is
    populated from the real working tree.
    """
    root = REPO_ROOT()
    modules_path = root / ".gitmodules"
    if not modules_path.is_file():
        return

    proc = subprocess.run(
        ["git", "submodule", "status"],
        cwd=root,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return

    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        # Format: <sha> <path> (<ref>)
        # Strip leading - or + (flag characters)
        parts = line.lstrip("-+ ").split()
        if len(parts) < 2:
            continue
        sub_path = parts[1]
        source = root / sub_path
        target = scratch / sub_path
        if source.is_dir() and target.is_dir():
            # Copy the submodule's tracked files into the view.
            for entry in source.rglob("*"):
                if entry.is_file():
                    rel = entry.relative_to(source)
                    dest = target / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(entry, dest)


def _remove_view(view: StagedView | None) -> None:
    global _SCRATCH
    if view is None or view.mode == "none":
        return
    _rmtree(view.path)
    _SCRATCH = None


def _abs(rel: str) -> Path:
    root = REPO_ROOT()
    path = Path(rel)
    return (path if path.is_absolute() else root / path).resolve()


def _rel(path: str | Path) -> str:
    """Display a path relative to the repo root when possible."""
    try:
        return Path(path).resolve().relative_to(REPO_ROOT()).as_posix()
    except (OSError, ValueError):
        return str(path)


def _in_source_tree(path: Path) -> bool:
    return any(path == d or d in path.parents for d in CFG().source_roots)


def _fixable(path: Path) -> bool:
    """True when a path may be written: inside a source root, not excluded.

    This is the single place the write rule lives. Two overlapping lists of
    roots would let the tool rewrite a file it never analysed; one root list
    plus an exclusion list cannot.
    """
    cfg = CFG()
    inside = any(path == d or d in path.parents for d in cfg.source_roots)
    if not inside:
        return False
    rel = _rel_to(path, cfg.root)
    return not any(glob_match(pattern, rel) for pattern in cfg.never_fix)


def _is_fixable(path: str) -> bool:
    """String-path wrapper around :func:`_fixable`."""
    try:
        resolved = Path(path).resolve()
    except OSError:
        return False
    return _fixable(resolved)


def _rel_to(path: Path, root: Path) -> str:
    """A path relative to *root* in POSIX form, or the absolute POSIX path."""
    try:
        return path.resolve().relative_to(root).as_posix()
    except (OSError, ValueError):
        return path.as_posix()


def _iter_source_files():
    for directory in CFG().source_roots:
        for path in directory.rglob("*"):
            if path.suffix in CFG().suffixes:
                yield path.resolve()


# --------------------------------------------------------------------------
# Include graph (for changed-header -> translation unit mapping)
# --------------------------------------------------------------------------

_INCLUDE_RE = re.compile(r'^\s*#\s*include\s+"([^"]+)"', re.MULTILINE)


def _build_include_graph() -> dict[Path, set[Path]]:
    """Reverse include map: a file -> the files that include it."""
    included_by: dict[Path, set[Path]] = {}
    for source in _iter_source_files():
        try:
            text = source.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for inc in _INCLUDE_RE.findall(text):
            dep = (source.parent / inc)
            if not dep.exists():
                for root in (*CFG().source_roots, CFG().root):
                    if (root / inc).exists():
                        dep = root / inc
                        break
            if dep.exists():
                included_by.setdefault(dep.resolve(), set()).add(source)
    return included_by


def _tus_for_headers(headers: set[Path], included_by: dict[Path, set[Path]]) -> set[Path]:
    seen: set[Path] = set()
    stack = list(headers)
    tus: set[Path] = set()
    while stack:
        current = stack.pop()
        for parent in included_by.get(current, ()):
            if parent in seen:
                continue
            seen.add(parent)
            if parent.suffix == ".cpp":
                tus.add(parent)
            else:
                stack.append(parent)
    return tus


# --------------------------------------------------------------------------
# Target resolution
# --------------------------------------------------------------------------


def resolve_targets(
    diff: bool, staged: bool = True, explicit: list[str] | None = None
) -> dict[str, list[str]]:
    """Return the tidy and format target sets (absolute paths).

    The returned ``scope`` key lists every changed file (absolute) — callers
    can use it to filter diagnostics to only the files the user touched,
    avoiding noise from pre-existing findings in headers pulled in by the
    translation unit.
    """
    tus_in_db = _db_tus()

    if explicit:
        changed = [_abs(f) for f in explicit]
    elif diff:
        changed = [_abs(f) for f in changed_files(staged)]
    else:
        all_tidy = sorted(str(p) for p in tus_in_db if _in_source_tree(p))
        all_fmt = sorted(str(p) for p in _iter_source_files())
        return {"tidy": all_tidy, "format": all_fmt, "scope": []}

    tidy: set[Path] = set()
    fmt: set[Path] = set()
    headers: set[Path] = set()

    for path in changed:
        if not _in_source_tree(path) or path.suffix not in CFG().suffixes:
            continue
        fmt.add(path)
        if path.suffix == ".cpp" and path in tus_in_db:
            tidy.add(path)
        elif path.suffix in (".h", ".hpp"):
            headers.add(path)

    if headers:
        included_by = _build_include_graph()
        for tu in _tus_for_headers(headers, included_by):
            if tu in tus_in_db and _in_source_tree(tu):
                tidy.add(tu)

    return {
        "tidy": sorted(str(p) for p in tidy),
        "format": sorted(str(p) for p in fmt),
        "scope": sorted(str(p) for p in changed),
    }


# --------------------------------------------------------------------------
# Diagnostics parsing
# --------------------------------------------------------------------------

_DIAG_RE = re.compile(
    r"^\s*(?P<file>.*?\.(?:cpp|h|hpp)):(?P<line>\d+):(?P<col>\d+):"
    r"\s+(?P<sev>error|warning|note|remark):\s+(?P<msg>.*?)\s*$"
)
_CHECK_RE = re.compile(r"\[([\w.,=\-]+)\]\s*$")


def _parse_diagnostics(text: str) -> list[dict]:
    out: list[dict] = []
    seen: set[tuple] = set()
    for line in text.splitlines():
        match = _DIAG_RE.match(line)
        if not match:
            continue
        # Notes are source context for a preceding diagnostic, not findings.
        if match.group("sev") == "note":
            continue
        message = match.group("msg")
        check = ""
        check_match = _CHECK_RE.search(message)
        if check_match:
            check = check_match.group(1)
            message = message[: check_match.start()].rstrip()
        key = (
            os.path.normcase(os.path.normpath(match.group("file"))),
            match.group("line"),
            match.group("col"),
            message,
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "file": match.group("file"),
                "line": int(match.group("line")),
                "column": int(match.group("col")),
                "severity": match.group("sev"),
                "check": check,
                "message": message,
            }
        )
    return out


_FP_RE = re.compile(r"FilePath:\s*(.+)")


def _yaml_paths(yaml_file: Path) -> list[str]:
    text = yaml_file.read_text(encoding="utf-8", errors="replace")
    return [raw.strip().strip("'\"") for raw in _FP_RE.findall(text)]


def _yaml_fix_files(fixes_dir: Path) -> list[str]:
    files: set[str] = set()
    for yaml_file in fixes_dir.glob("*.yaml"):
        files.update(_yaml_paths(yaml_file))
    return sorted(files)


# --------------------------------------------------------------------------
# Core operations
# --------------------------------------------------------------------------


def _write_unit_databases(entries: list[dict], db_dir: Path) -> list[Path]:
    """Write one single-entry compile database per entry, and return its dirs.

    A unit is one compile command. Each gets its own database so clang-tidy
    runs exactly once for it: a file built by several targets is checked in
    every configuration, each command produces its own fixes file and exit
    code, and a failure names the command that failed instead of the whole
    file.
    """
    unit_dirs: list[Path] = []
    for index, entry in enumerate(entries):
        unit_dir = db_dir / f"unit-{index:02d}"
        unit_dir.mkdir(parents=True, exist_ok=True)
        (unit_dir / "compile_commands.json").write_text(
            json.dumps([entry], indent=2), encoding="utf-8"
        )
        _copy_clang_config(REPO_ROOT(), unit_dir)
        unit_dirs.append(unit_dir)
    return unit_dirs


def _unit_failed(returncode: int, output: str) -> bool:
    """True when clang-tidy never analysed the unit.

    A unit counts as analysed unless clang-tidy itself crashed or could not
    be started.  Findings - including ``clang-diagnostic-error`` such as
    undeclared identifiers or bad syntax - are real diagnostics that the
    scope and hunk filters handle: blocking on them is correct, and reporting
    them as ``could not analyse`` hides actionable information.

    An exit outside {0, 1} indicates a crash, missing tool or corrupted
    compile database.  An exit of 1 with WarningsAsErrors is a unit that
    ran fully.
    """
    return returncode not in (0, 1)


def _run_unit(
    unit_dir: Path, fixes_dir: Path, work_root: Path, jobs: int
) -> tuple[int, str]:
    """Analyse one single-entry database; return its exit code and output."""
    cmd = [
        sys.executable,
        run_clang_tidy(),
        "-p",
        str(unit_dir),
        f"-export-fixes={fixes_dir}{os.sep}",
        f"-header-filter={CFG().header_filter}",
        "-j",
        str(jobs),
    ]
    proc = subprocess.run(cmd, cwd=work_root, capture_output=True, text=True)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def analyze(
    targets: list[str],
    jobs: int = DEFAULT_JOBS,
    scope: str = "staged",
    files: list[str] | None = None,
    root: Path | None = None,
) -> dict:
    """Run clang-tidy in parallel, exporting fixes. Never writes source.

    *root* is the tree the compilation happens in. It defaults to the
    repository, and the hook passes the materialised index instead so the
    analysis sees the staged content rather than the working tree.

    Writes ``session.json`` recording the scope (``"staged"`` or ``"all"``),
    the scoped file list and the current HEAD, so ``apply_fixes`` can refuse
    to apply a stale or out-of-scope session.
    """
    if scope not in ("staged", "all"):
        _die(f"unknown analyze scope {scope!r}")
    if not targets:
        return {
            "session": None,
            "targets": 0,
            "scope": scope,
            "diagnostics": [],
            "fix_list": {"session": None, "files": [], "tu_yamls": 0},
            "clean": True,
            "returncode": 0,
        }

    work_root = (root or REPO_ROOT()).resolve()
    db = ensure_db()
    wanted = {
        str(_map_target(Path(t).resolve().as_posix(), work_root)) for t in targets
    }

    session_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    session = CFG().sessions_dir / session_id
    fixes_dir = session / "fixes"
    db_dir = session / "db"
    fixes_dir.mkdir(parents=True, exist_ok=True)
    db_dir.mkdir(parents=True, exist_ok=True)

    canonical = json.loads(db.read_text(encoding="utf-8"))
    canonical_targets = {str(Path(t).resolve()) for t in targets}
    kept = [
        e
        for e in canonical
        if e.get("file")
        and _is_tidy_source(Path(e["file"]))
        and str(Path(e["file"]).resolve()) in canonical_targets
    ]
    entries = _view_database(kept, work_root) if work_root != REPO_ROOT() else kept
    (db_dir / "compile_commands.json").write_text(json.dumps(entries, indent=2), encoding="utf-8")
    # Copy clang-tidy configuration into the database directory so
    # run-clang-tidy (which runs its --list-checks check from the -p directory)
    # finds the same checks the user configured.
    _copy_clang_config(REPO_ROOT(), db_dir)

    recorded_files = files if files is not None else targets
    metadata = {
        "session": session_id,
        "scope": scope,
        "files": sorted(str(_abs(f)) for f in recorded_files),
        "head": _git("rev-parse", "HEAD").strip(),
    }
    (session / "session.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")

    unit_dirs = _write_unit_databases(entries, db_dir)
    with ThreadPoolExecutor(max_workers=max(1, min(jobs, len(unit_dirs)))) as pool:
        units = list(
            pool.map(
                lambda unit_dir: _run_unit(unit_dir, fixes_dir, work_root, 1),
                unit_dirs,
            )
        )
    output = "".join(text for _, text in units)
    diagnostics = _parse_diagnostics(output)
    if work_root != REPO_ROOT():
        for diag in diagnostics:
            raw = diag["file"]
            path = Path(raw)
            # clang-tidy often reports paths relative to the compile-db
            # directory, so a bare "src/a.cpp" has to be anchored to the view
            # before it can be translated back to the repository. Without this
            # the path resolves against the process CWD and the scope filter
            # drops every finding.
            if not path.is_absolute():
                path = work_root / path
            diag["file"] = str(_map_target(path, work_root, invert=True))

    yamls = list(fixes_dir.glob("*.yaml"))
    fix_files = _yaml_fix_files(fixes_dir)

    # One invocation per compile-db entry, so a unit counted as analysed is a
    # unit clang-tidy processed: its exit code and output belong to that one
    # command, and no exported file has to exist for a clean unit to count.
    expected = len(entries)
    analysed = sum(1 for returncode, text in units if not _unit_failed(returncode, text))
    failed = max(0, expected - analysed)
    returncode = next((code for code, _ in units if code != 0), 0)

    CFG().work_dir.mkdir(parents=True, exist_ok=True)
    CFG().current_session.write_text(session_id, encoding="utf-8")

    return {
        "session": session_id,
        "targets": len(targets),
        "scope": scope,
        "diagnostics": diagnostics,
        "fix_list": {"session": session_id, "files": fix_files, "tu_yamls": len(yamls)},
        "clean": not diagnostics,
        "returncode": returncode,
        "units": {"expected": expected, "analysed": analysed, "failed": failed},
    }


def current_session() -> str | None:
    path = CFG().current_session
    if path.exists():
        value = path.read_text(encoding="utf-8").strip()
        return value or None
    return None


def _session_metadata(session: Path) -> dict:
    meta_file = session / "session.json"
    if not meta_file.is_file():
        _die(f"session {session.name} has no scope metadata - re-run analyze")
    try:
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        _die(f"session {session.name} has unreadable scope metadata - re-run analyze")
    if meta.get("scope") not in ("staged", "all") or "head" not in meta:
        _die(f"session {session.name} has incomplete scope metadata - re-run analyze")
    return meta


def apply_fixes(session_id: str | None = None, allow_all: bool = False) -> dict:
    """Apply an analyze session's fix-list once, serially.

    Only replacements inside a configured source root and not matching a
    never-fix pattern are applied. Paths on that list are analyzed and
    formatted but never written: clang-tidy can rewrite tokens inside
    function-like macros and break code that compiled before. Fix those
    findings by hand (or NOLINT them).

    Refuses when the session is stale (HEAD moved), when it was produced with
    ``analyze --all`` and the caller did not pass ``--all``, or when a staged
    session would modify a file that is no longer staged.
    """
    session_id = session_id or current_session()
    if not session_id:
        _die("no session to fix - run `analyze` first")
    session = CFG().sessions_dir / session_id
    fixes_dir = session / "fixes"
    if not fixes_dir.is_dir():
        _die(f"session {session_id} has no fixes directory")

    meta = _session_metadata(session)
    head_now = _git("rev-parse", "HEAD").strip()
    if head_now != meta["head"]:
        _die(
            f"session was produced at {meta['head']}; re-run analyze at the current HEAD"
        )
    scope = meta["scope"]
    if scope == "all" and not allow_all:
        _die(
            'session scope is "all" (whole tree); re-run analyze for staged scope '
            "or pass --all to fix"
        )

    # Stage only the source-file replacements; drop anything touching tests.
    staging = session / "fixes-src"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    applied = 0
    skipped = 0
    modify: set[Path] = set()
    for yaml_file in fixes_dir.glob("*.yaml"):
        paths = _yaml_paths(yaml_file)
        if not paths:
            continue
        if all(_is_fixable(p) for p in paths):
            shutil.copy2(yaml_file, staging / yaml_file.name)
            applied += 1
            modify.update(_abs(p) for p in paths)
        else:
            skipped += 1

    if applied == 0:
        return {
            "session": session_id,
            "returncode": 0,
            "applied": 0,
            "skipped": skipped,
            "files": [],
            "output": "no source-file fixes to apply",
        }

    targets = sorted(str(p) for p in modify)
    if scope == "staged":
        staged_now = {str(_abs(f)) for f in changed_files(staged=True)}
        for path in targets:
            if path not in staged_now:
                _die(
                    f"refusing to modify {_rel(path)}: it is no longer staged - re-run analyze"
                )

    print(f"tidygate: applying {applied} fix file(s); will modify:", file=sys.stderr)
    for path in targets:
        print(f"  {_rel(path)}", file=sys.stderr)

    proc = subprocess.run(
        [clang_apply_replacements(), "-ignore-insert-conflict", str(staging)],
        cwd=REPO_ROOT(),
        capture_output=True,
        text=True,
    )
    return {
        "session": session_id,
        "returncode": proc.returncode,
        "applied": applied,
        "skipped": skipped,
        "files": [_rel(p) for p in targets],
        "output": ((proc.stdout or "") + (proc.stderr or "")).strip(),
    }


def format_files(
    targets: list[str],
    check: bool = False,
    jobs: int = DEFAULT_JOBS,
    root: Path | None = None,
) -> dict:
    """Run clang-format in parallel; check mode is a dry run that never writes.

    In check mode ``ok`` is false when any file would change (the caller exits
    non-zero). In write mode ``ok`` is false only when a rewrite failed.

    *root* is the tree the files are read from, defaulting to the repository.
    The hook passes the materialised index so formatting is judged against the
    staged content. Reported paths are translated back to the repository.
    """
    if not targets:
        return {"files": [], "ok": True, "count": 0, "mode": "check" if check else "write"}

    exe = clang_format()
    work_root = (root or REPO_ROOT()).resolve()

    def mapped(path: str) -> str:
        return str(_map_target(Path(path), work_root))

    def back(path: str) -> str:
        if work_root == REPO_ROOT():
            return path
        return str(_map_target(Path(path), work_root, invert=True))

    def needs_format(path: str) -> tuple[str, int]:
        proc = subprocess.run(
            [exe, "--dry-run", "-Werror", mapped(path)],
            cwd=work_root,
            capture_output=True,
            text=True,
        )
        return path, proc.returncode

    changed: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        for path, code in pool.map(needs_format, targets):
            if code != 0:
                changed.append(path)

    ok = not changed
    if not check and changed:

        def rewrite(path: str) -> int:
            proc = subprocess.run(
                [exe, "-i", mapped(path)],
                cwd=work_root,
                capture_output=True,
                text=True,
            )
            return proc.returncode

        with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
            ok = all(code == 0 for code in pool.map(rewrite, changed))

    return {
        "files": [back(path) for path in changed] if work_root != REPO_ROOT() else changed,
        "ok": ok,
        "count": len(targets),
        "mode": "check" if check else "write",
    }


def affected(paths: list[str]) -> dict:
    resolved = [_abs(p) for p in paths]
    changed_headers = {p for p in resolved if p.suffix in (".h", ".hpp")}
    direct_tus = {p for p in resolved if p.suffix == ".cpp"}
    tus = set(direct_tus)
    if changed_headers:
        tus |= _tus_for_headers(changed_headers, _build_include_graph())
    return {
        "headers": sorted(str(p) for p in changed_headers),
        "tus": sorted(str(p) for p in tus),
    }


def _tool_version_path(exe: str | None, *args: str) -> str | None:
    """First line of a tool's version output, or None when it is missing.

    status() must answer even on a machine with no LLVM installed, so a tool
    that cannot be found, or that fails to run, reports as null instead of
    exiting the way the runners do.
    """
    if not exe:
        return None
    try:
        proc = subprocess.run([exe, *args], capture_output=True, text=True)
    except OSError:
        return None
    first = ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()
    return first[0] if first else None


def status() -> dict:
    cfg = CFG()
    stale = None
    if cfg.compile_db.exists() and cfg.db_cache.exists():
        stale = cfg.db_cache.stat().st_mtime < cfg.compile_db.stat().st_mtime
    return {
        "tidygate": _version(),
        "repo": cfg.root.as_posix(),
        "config": cfg.path.as_posix(),
        "compile_db": cfg.compile_db.as_posix() if cfg.compile_db.exists() else None,
        "db_cached": cfg.db_cache.exists(),
        "db_stale": stale,
        "tools": {
            "clang_tidy": _tool_version_path(find_clang_tidy(), "--version"),
            "clang_format": _tool_version_path(find_clang_format(), "--version"),
            "run_clang_tidy": _tool_version_path(find_run_clang_tidy(), "--version"),
            "clang_apply_replacements": _tool_version_path(
                find_clang_apply_replacements(), "--version"
            ),
        },
        "current_session": current_session(),
        "source_roots": [d.as_posix() for d in cfg.source_roots],
        "never_fix": list(cfg.never_fix),
        "suffixes": list(cfg.suffixes),
        "header_filter": cfg.header_filter,
        "work_dir": cfg.work_dir.as_posix(),
    }


# --------------------------------------------------------------------------
# Pre-commit hook
# --------------------------------------------------------------------------


def _in_scope(diag_file: str, scope: set[str]) -> bool:
    """True when *diag_file* (a path from a clang-tidy diagnostic) is one
    of the files in *scope* (absolute paths from the diff)."""
    norm = os.path.normcase(os.path.normpath(diag_file))
    return any(os.path.normcase(os.path.normpath(s)) == norm for s in scope)


def _hook_work(targets: dict[str, list[str]], view: StagedView) -> tuple[dict, dict, dict]:
    """Run the analysis and formatting checks against the staged content."""
    result = analyze(
        targets["tidy"],
        jobs=DEFAULT_JOBS,
        scope="staged",
        files=targets["scope"],
        root=view.path,
    )
    fmt = format_files(targets["format"], check=True, root=view.path)
    return result, fmt, _diff_hunks(staged=True)


def run_hook() -> int:
    targets = resolve_targets(diff=True, staged=True)
    if not targets["tidy"] and not targets["format"]:
        return 0

    # Everything below judges the same revision: the diagnostics come from the
    # materialised index, and the hunk filter describes that same tree.
    view = prepare_staged_view()
    try:
        result, fmt, hunks = _hook_work(targets, view)
    finally:
        _remove_view(view)

    scope = set(targets["scope"])

    # Only show diagnostics for files the user actually changed — otherwise
    # clang-tidy's -header-filter reports pre-existing findings in every
    # header the translation unit includes (dpi.h, sync.h, logger.h, etc.).
    filtered = [d for d in result["diagnostics"] if _in_scope(d["file"], scope)]
    n_pre_hunk = len(filtered)

    # Further filter to only lines the user's diff touched — avoids
    # blocking the commit on pre-existing findings in unchanged code.
    if hunks:
        filtered = [d for d in filtered if d["file"] in hunks and d["line"] in hunks[d["file"]]]

    n_hunk_filtered = n_pre_hunk - len(filtered)

    # A non-zero analyser exit with nothing parsable is a crash or a broken
    # database, not a clean run. So is any translation unit that never produced
    # a fixes file: run-clang-tidy reports the ones that survived, and passing on
    # a partial analysis would hide the finding that crashed it. Pass only when
    # every unit ran.
    units = result.get("units") or {}
    failed_units = units.get("failed", 0)

    if failed_units:
        print("", file=sys.stderr)
        print("tidygate: commit blocked", file=sys.stderr)
        print(
            f"  clang-tidy could not analyse {failed_units} of "
            f"{units['expected']} translation unit(s); {units['analysed']} ran.",
            file=sys.stderr,
        )
        print(
            "  the findings below are from the units that survived, so the gate "
            "cannot vouch for the rest. Run `tidygate analyze` for the raw output.",
            file=sys.stderr,
        )
        print("", file=sys.stderr)
        return 1

    if result["returncode"] != 0 and not result["diagnostics"]:
        print("", file=sys.stderr)
        print("tidygate: commit blocked", file=sys.stderr)
        print(
            "  clang-tidy did not run correctly: it exited "
            f"{result['returncode']} without reporting any diagnostic.",
            file=sys.stderr,
        )
        print(
            "  run `tidygate analyze` to see the raw output - this is a "
            "toolchain or compile-database fault, not a finding.",
            file=sys.stderr,
        )
        print("", file=sys.stderr)
        return 1

    problems = bool(filtered) or not fmt["ok"]
    if not problems:
        return 0

    print("", file=sys.stderr)
    print("tidygate: commit blocked", file=sys.stderr)
    if filtered:
        n_total = len(result["diagnostics"])
        n_scope_filtered = n_total - n_pre_hunk
        parts = [f"  clang-tidy: {len(filtered)} finding(s)"]
        if n_scope_filtered:
            parts.append(f"({n_total} total, {n_scope_filtered} scope-filtered")
            if n_hunk_filtered:
                parts[-1] += f", {n_hunk_filtered} hunk-filtered"
            parts[-1] += ")"
        print(" ".join(parts), file=sys.stderr)
        for diag in filtered[:20]:
            location = f"{diag['file']}:{diag['line']}:{diag['column']}"
            check = f" [{diag['check']}]" if diag["check"] else ""
            print(f"    {location}: {diag['message']}{check}", file=sys.stderr)
    if not fmt["ok"]:
        print(f"  clang-format: {len(fmt['files'])} file(s) need formatting", file=sys.stderr)
        for path in fmt["files"][:20]:
            print(f"    {path}", file=sys.stderr)
    print("", file=sys.stderr)
    if view.mode != "none":
        print("  checked the staged content, not your working tree.", file=sys.stderr)
    print("  review then apply fixes:  tidygate fix", file=sys.stderr)
    print("  apply formatting:         tidygate format --write", file=sys.stderr)
    print("  re-stage and commit again.", file=sys.stderr)
    return 1


_HOOK_TEMPLATE = """#!/bin/sh
# Installed by: tidygate install-hook
# Blocks a commit on clang-tidy findings or unformatted staged sources.
root=$(git rev-parse --show-toplevel 2>/dev/null) || exit 0
cd "$root" || exit 0
exec {command}
"""

# How the hook reaches this tool, most specific first. The first two cover a
# normal install (uv tool, pipx, pip); pre-commit passes no filenames and
# always exits non-zero, which is not a tidygate failure, so it comes last.
_HOOK_COMMANDS = (
    "tidygate hook",
    "uvx tidygate hook",
    "pre-commit run tidygate --hook-stage pre-commit --all-files --verbose --fail-fast",
)


def hook_plan() -> dict:
    """What install-hook would write, and whether it would work here."""
    installed = shutil.which("tidygate")
    notes = []
    if installed:
        command, status = "tidygate hook", "direct"
    else:
        command, status = "uvx tidygate hook", "uvx"
        notes.append(
            "tidygate is not on PATH; the hook will run it through uvx, which "
            "needs network access the first time and a uv installation"
        )
    notes.append(
        "this hook is outside pre-commit. If you use the pre-commit framework, "
        "add the repo there instead and skip this command"
    )
    return {"command": command, "status": status, "notes": notes}


def _hooks_dir() -> Path:
    """The directory git reads hooks from, or exit with an actionable message.

    Asking git rather than assuming ``.git/hooks`` keeps this correct in a
    linked worktree, where ``.git`` is a file pointing at the main checkout,
    and in a submodule.
    """
    proc = subprocess.run(
        ["git", "rev-parse", "--git-path", "hooks"],
        cwd=REPO_ROOT(),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        _die(f"could not locate the git hooks directory under {REPO_ROOT().as_posix()}")
    path = Path(proc.stdout.strip())
    if not path.is_absolute():
        path = REPO_ROOT() / path
    return path


def install_hook() -> dict:
    plan = hook_plan()
    hooks_dir = _hooks_dir()
    if not hooks_dir.is_dir():
        _die(f"no hooks directory at {hooks_dir.as_posix()} - is this a git checkout?")
    hook_path = hooks_dir / "pre-commit"
    existing = hook_path.read_text(encoding="utf-8", errors="replace") if hook_path.exists() else ""
    if existing and "tidygate" not in existing:
        _die(
            f"{hook_path.as_posix()} already exists and was not written by tidygate; "
            "move it aside first"
        )
    hook_path.write_text(_HOOK_TEMPLATE.format(command=plan["command"]), encoding="utf-8", newline="\n")
    try:
        hook_path.chmod(0o755)
    except OSError:
        pass
    return {"installed": hook_path.as_posix(), **plan}


# --------------------------------------------------------------------------
# MCP server
# --------------------------------------------------------------------------


def build_mcp_server():
    from mcp.server.mcpserver import MCPServer
    from mcp_types import ToolAnnotations

    _RO = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
    _DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)
    _MUTABLE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)

    server = MCPServer("tidygate", version=_version())

    @server.tool(annotations=_RO)
    def analyze_targets(diff: bool = True, staged: bool = True, files: list[str] | None = None) -> dict:
        """Run clang-tidy over targets without modifying any source.

        diff=true (default) limits to staged files and maps changed headers to
        the translation units that include them. diff=false covers the whole
        source tree. Returns diagnostics plus a fix-list for `apply_fixes`.
        `clean` is true when nothing was reported.

        Only diagnostics touching files in the diff scope are reported —
        pre-existing findings in headers pulled in by the translation unit
        (e.g. dpi.h, sync.h, logger.h) are filtered out.
        """
        targets = resolve_targets(diff=diff, staged=staged, explicit=files)
        scope_name = "staged" if diff else "all"
        result = analyze(
            targets["tidy"],
            scope=scope_name,
            files=targets["scope"] if diff else targets["tidy"],
        )
        scope = set(targets["scope"])
        result["diagnostics"] = [d for d in result["diagnostics"] if _in_scope(d["file"], scope)]
        result["clean"] = not result["diagnostics"]
        return result

    @server.tool(annotations=_DESTRUCTIVE)
    def apply_fixes_tool(session: str | None = None, allow_all: bool = False) -> dict:
        """Apply an analyze session's source-file fixes, once and serially.

        Only files inside a configured source root and not on the never-fix
        list are written. Refuses when HEAD moved since the analyze, or when
        a whole-tree session is applied without allow_all=true.
        """
        return apply_fixes(session, allow_all=allow_all)

    @server.tool(annotations=_MUTABLE)
    def format_sources(diff: bool = True, staged: bool = True, check: bool = True) -> dict:
        """Run clang-format. check=true is a dry run that reports files needing
        formatting; check=false rewrites them in place."""
        targets = resolve_targets(diff=diff, staged=staged)
        return format_files(targets["format"], check=check)

    @server.tool(annotations=_RO)
    def affected_files(paths: list[str]) -> dict:
        """Map changed files to the translation units and headers they affect."""
        return affected(paths)

    @server.tool(annotations=_RO)
    def status_tool() -> dict:
        """Report compile-database freshness, tool versions and session state."""
        return status()

    return server


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _emit(payload: dict) -> int:
    print(json.dumps(payload, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tidygate", description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--jobs", type=int, default=DEFAULT_JOBS, help="parallel jobs (default: %(default)s)")
    parser.add_argument(
        "--root",
        metavar="PATH",
        default=None,
        help="repository root (default: the enclosing git work tree)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_analyze = sub.add_parser("analyze", help="run clang-tidy, export fixes (no writes)")
    p_analyze.add_argument(
        "--all", action="store_true", help="entire source tree (default: staged files only)"
    )
    p_analyze.add_argument("--fail-on-findings", action="store_true", help="exit 1 if anything was reported")

    p_fix = sub.add_parser(
        "fix", help="apply the last analyze session's source fixes (never-fix paths are skipped)"
    )
    p_fix.add_argument("--session", default=None)
    p_fix.add_argument(
        "--all",
        action="store_true",
        dest="allow_all",
        help="confirm applying a whole-tree (analyze --all) session",
    )

    p_format = sub.add_parser("format", help="run clang-format (dry run unless --write)")
    p_format.add_argument(
        "--all", action="store_true", help="entire source tree (default: staged files only)"
    )
    p_format.add_argument(
        "--write", action="store_true", help="rewrite files in place (default: dry run)"
    )
    p_format.add_argument("--check", action="store_true", help=argparse.SUPPRESS)

    sub.add_parser("init", help="write a tidygate.toml with the defaults")
    sub.add_parser("status", help="report db freshness, tool versions, session state")
    sub.add_parser("hook", help="pre-commit entry point")
    sub.add_parser("install-hook", help="install the pre-commit hook")
    sub.add_parser("mcp", help="run the stdio MCP server")

    p_affected = sub.add_parser("affected", help="map files to affected translation units")
    p_affected.add_argument("paths", nargs="+")

    args = parser.parse_args(argv)
    _set_root(Path(args.root) if args.root else None)
    _reset_config(None)

    # The server is launched by a client that chooses the working directory, so
    # requiring a repository here would make it fail to start in the one place
    # it is most useful. Resolving the root is deferred to the tool calls, where
    # a missing repository becomes an error the client can read.
    if args.command == "mcp":
        build_mcp_server().run()
        return 0

    # Every other command needs the repository, so resolve it once, before the
    # work starts. A failure here is one clear message instead of whichever
    # function happened to call git first.
    REPO_ROOT()

    if args.command == "hook":
        return run_hook()
    if args.command == "install-hook":
        return _emit(install_hook())
    if args.command == "init":
        return _emit(init_config())

    # Every remaining command reads the configuration, so a bad or missing
    # tidygate.toml fails here, once, before any work starts.
    CFG()

    if args.command == "analyze":
        targets = resolve_targets(diff=not args.all, staged=True)
        result = analyze(
            targets["tidy"],
            jobs=args.jobs,
            scope="all" if args.all else "staged",
            files=targets["scope"] if not args.all else targets["tidy"],
        )
        if not args.all and targets["scope"]:
            scope = set(targets["scope"])
            result["diagnostics"] = [
                d for d in result["diagnostics"] if _in_scope(d["file"], scope)
            ]
            # Hunk-level filter: only report findings on lines the user
            # actually changed, not pre-existing issues in unchanged regions.
            hunks = _diff_hunks(staged=True)
            if hunks:
                result["diagnostics"] = [
                    d
                    for d in result["diagnostics"]
                    if d["file"] in hunks and d["line"] in hunks[d["file"]]
                ]
            result["clean"] = not result["diagnostics"]
        _emit(result)
        if args.fail_on_findings and not result["clean"]:
            return 1
        return 0

    if args.command == "fix":
        return _emit(apply_fixes(args.session, allow_all=args.allow_all))

    if args.command == "format":
        targets = resolve_targets(diff=not args.all, staged=True)
        result = format_files(targets["format"], check=not args.write, jobs=args.jobs)
        _emit(result)
        return 0 if result["ok"] else 1

    if args.command == "status":
        return _emit(status())

    if args.command == "affected":
        return _emit(affected(args.paths))

    parser.error(f"unknown command {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
