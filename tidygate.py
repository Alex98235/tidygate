#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=2"]
# ///
"""tidygate - clang-tidy / clang-format driver for BFWM.

Why this exists
---------------
Running clang-tidy serially over the whole tree takes tens of minutes, and
naively parallelising it corrupts shared headers: clang-tidy's `--fix` /
`--fix-notes` write source in place, so two translation units fixing the same
header race each other.

This tool splits the work the way LLVM's own `run-clang-tidy` does:

  * analyze - runs every target translation unit in parallel, each with
    ``--export-fixes`` into its own file. Analysis never writes source.
  * fix     - applies the *source-file* replacements (``src/``, ``include/``)
    once, serially, with ``clang-apply-replacements`` (dedupes identical header
    fixes). Test files are never auto-fixed.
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
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NoReturn

# --------------------------------------------------------------------------
# Paths and constants
# --------------------------------------------------------------------------

SOURCE_SUFFIXES = (".cpp", ".h", ".hpp")
DEFAULT_JOBS = max(1, min(8, os.cpu_count() or 4))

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
        _die(f"could not run git: {exc}")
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


def config_path() -> Path:
    return REPO_ROOT() / "tidygate.toml"


def BUILD_DIR() -> Path:  # noqa: N802
    return REPO_ROOT() / "build"


def WORK_DIR() -> Path:  # noqa: N802
    return BUILD_DIR() / ".tidygate"


def DB_SRC() -> Path:  # noqa: N802
    return BUILD_DIR() / "compile_commands.json"


def DB_CACHE() -> Path:  # noqa: N802
    return WORK_DIR() / "compile_commands.json"


def SESSIONS_DIR() -> Path:  # noqa: N802
    return WORK_DIR() / "sessions"


def CURRENT_SESSION() -> Path:  # noqa: N802
    return WORK_DIR() / "current-session"


def SOURCE_DIRS() -> tuple[Path, ...]:  # noqa: N802
    root = REPO_ROOT()
    return tuple(
        d
        for d in (root / "src", root / "include", root / "test" / "tests")
        if d.is_dir()
    )


def FIXABLE_DIRS() -> tuple[Path, ...]:  # noqa: N802
    """Only source files are auto-fixed.

    Tests are analyzed and formatted but never auto-fixed by default: some
    codebases use function-like macros that clang-tidy rewrites into broken
    code. The exclusion list becomes configuration in the config lift.
    """
    root = REPO_ROOT()
    return tuple(d for d in (root / "src", root / "include") if d.is_dir())


def HEADER_FILTER() -> str:  # noqa: N802
    """Regex handed to clang-tidy's -header-filter.

    Derived from the source roots rather than written out by hand: a filter
    that disagrees with the root list silently drops findings from headers the
    tool was told to watch. Becomes generated config in the config lift.
    """
    root = REPO_ROOT()
    parts = []
    for directory in SOURCE_DIRS():
        rel = directory.relative_to(root)
        if len(rel.parts) > 1:
            # A pattern ending in [/\\]* also covers paths directly inside it.
            parts.append(r"[/\\]".join(re.escape(part) for part in rel.parts))
        else:
            parts.append(re.escape(rel.as_posix()))
    if not parts:
        return ""
    return r".*[/\\](" + "|".join(parts) + r")([/\\].*)?$"


_SRC_SUFFIX = SOURCE_SUFFIXES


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


def run_clang_tidy() -> str:
    found = shutil.which("run-clang-tidy") or _sibling("run-clang-tidy")
    return found or _die("run-clang-tidy not found (ships with LLVM)")


def clang_apply_replacements() -> str:
    found = shutil.which("clang-apply-replacements") or _sibling("clang-apply-replacements")
    return found or _die("clang-apply-replacements not found")


# --------------------------------------------------------------------------
# Compile database
# --------------------------------------------------------------------------

_DRIVE_RE = re.compile(r'(^|[\s"\'])/([A-Za-z])/')
_RSP_RE = re.compile(r"@([^\s]+\.rsp)")


def _transform_command(command: str, directory: str) -> str:
    """Normalize a compile_commands.json command entry for clang-tidy.

    Converts POSIX drive paths (/C/...) to native (C:/...) and expands
    response files, whose contents are already native.
    """
    command = _DRIVE_RE.sub(r"\1\2:/", command)

    def expand(match: re.Match[str]) -> str:
        rsp = Path(directory) / match.group(1)
        try:
            return rsp.read_text(encoding="utf-8", errors="replace").strip() + " "
        except OSError:
            return match.group(0)

    return _RSP_RE.sub(expand, command)


def ensure_db(force: bool = False) -> Path:
    """Return a clang-tidy friendly compile database, regenerating if stale."""
    src, cache, work = DB_SRC(), DB_CACHE(), WORK_DIR()
    if not src.exists():
        _die(f"missing {src} - generate a compile database first (`tidygate build` does)")
    fresh = cache.exists() and cache.stat().st_mtime >= src.stat().st_mtime
    if fresh and not force:
        return cache

    entries = json.loads(src.read_text(encoding="utf-8-sig"))
    for entry in entries:
        if entry.get("command"):
            entry["command"] = _transform_command(entry["command"], entry.get("directory", ""))

    work.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(entries, indent=2), encoding="utf-8")
    return cache


def _db_entries() -> list[dict]:
    return json.loads(ensure_db().read_text(encoding="utf-8"))


def _db_tus() -> set[Path]:
    return {Path(e["file"]).resolve() for e in _db_entries() if e.get("file")}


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
    touched, avoiding pre-existing findings in unchanged regions.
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
    return any(path == d or d in path.parents for d in SOURCE_DIRS())


def _is_fixable(path: str) -> bool:
    """True when a path may be auto-fixed (under a configured fixable root)."""
    try:
        resolved = Path(path).resolve()
    except OSError:
        return False
    return any(resolved == d or d in resolved.parents for d in FIXABLE_DIRS())


def _iter_source_files():
    for directory in SOURCE_DIRS():
        for path in directory.rglob("*"):
            if path.suffix in _SRC_SUFFIX:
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
                for root in (*SOURCE_DIRS(), REPO_ROOT()):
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
        if not _in_source_tree(path) or path.suffix not in SOURCE_SUFFIXES:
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


def analyze(
    targets: list[str],
    jobs: int = DEFAULT_JOBS,
    scope: str = "staged",
    files: list[str] | None = None,
) -> dict:
    """Run clang-tidy in parallel, exporting fixes. Never writes source.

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

    db = ensure_db()
    wanted = {str(Path(t).resolve()) for t in targets}

    session_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    session = SESSIONS_DIR() / session_id
    fixes_dir = session / "fixes"
    db_dir = session / "db"
    fixes_dir.mkdir(parents=True, exist_ok=True)
    db_dir.mkdir(parents=True, exist_ok=True)

    entries = [e for e in json.loads(db.read_text(encoding="utf-8")) if str(Path(e["file"]).resolve()) in wanted]
    (db_dir / "compile_commands.json").write_text(json.dumps(entries, indent=2), encoding="utf-8")

    recorded_files = files if files is not None else targets
    metadata = {
        "session": session_id,
        "scope": scope,
        "files": sorted(str(_abs(f)) for f in recorded_files),
        "head": _git("rev-parse", "HEAD").strip(),
    }
    (session / "session.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")

    cmd = [
        sys.executable,
        run_clang_tidy(),
        "-p",
        str(db_dir),
        f"-export-fixes={fixes_dir}{os.sep}",
        f"-header-filter={HEADER_FILTER()}",
        "-j",
        str(jobs),
    ]
    proc = subprocess.run(cmd, cwd=REPO_ROOT(), capture_output=True, text=True)
    output = (proc.stdout or "") + (proc.stderr or "")
    diagnostics = _parse_diagnostics(output)

    yamls = list(fixes_dir.glob("*.yaml"))
    fix_files = _yaml_fix_files(fixes_dir)

    WORK_DIR().mkdir(parents=True, exist_ok=True)
    CURRENT_SESSION().write_text(session_id, encoding="utf-8")

    return {
        "session": session_id,
        "targets": len(targets),
        "scope": scope,
        "diagnostics": diagnostics,
        "fix_list": {"session": session_id, "files": fix_files, "tu_yamls": len(yamls)},
        "clean": not diagnostics,
        "returncode": proc.returncode,
    }


def current_session() -> str | None:
    if CURRENT_SESSION().exists():
        value = CURRENT_SESSION().read_text(encoding="utf-8").strip()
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

    Only replacements targeting source files (``src/``, ``include/``) are
    applied. Test files are analyzed but never auto-fixed: clang-tidy rewrites
    tokens inside CBelt's function-like macros and breaks the build. Fix test
    findings by hand (or NOLINT them).

    Refuses when the session is stale (HEAD moved), when it was produced with
    ``analyze --all`` and the caller did not pass ``--all``, or when a staged
    session would modify a file that is no longer staged.
    """
    session_id = session_id or current_session()
    if not session_id:
        _die("no session to fix - run `analyze` first")
    session = SESSIONS_DIR() / session_id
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


def format_files(targets: list[str], check: bool = False, jobs: int = DEFAULT_JOBS) -> dict:
    """Run clang-format in parallel; check mode is a dry run that never writes.

    In check mode ``ok`` is false when any file would change (the caller exits
    non-zero). In write mode ``ok`` is false only when a rewrite failed.
    """
    if not targets:
        return {"files": [], "ok": True, "count": 0, "mode": "check" if check else "write"}

    exe = clang_format()

    def needs_format(path: str) -> tuple[str, int]:
        proc = subprocess.run(
            [exe, "--dry-run", "-Werror", path],
            cwd=REPO_ROOT(),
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
                [exe, "-i", path],
                cwd=REPO_ROOT(),
                capture_output=True,
                text=True,
            )
            return proc.returncode

        with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
            ok = all(code == 0 for code in pool.map(rewrite, changed))

    return {
        "files": changed,
        "ok": ok,
        "count": len(targets),
        "mode": "check" if check else "write",
    }


def do_build() -> dict:
    proc = subprocess.run(
        ["cmake", "--build", "build"], cwd=REPO_ROOT(), capture_output=True, text=True
    )
    tail = "\n".join(((proc.stdout or "") + (proc.stderr or "")).splitlines()[-15:])
    if proc.returncode == 0:
        ensure_db(force=True)
    return {"returncode": proc.returncode, "tail": tail}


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


def _tool_version(exe: str, *args: str) -> str | None:
    try:
        proc = subprocess.run([exe, *args], capture_output=True, text=True)
        first = ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()
        return first[0] if first else None
    except OSError:
        return None


def status() -> dict:
    stale = None
    if DB_SRC().exists() and DB_CACHE().exists():
        stale = DB_CACHE().stat().st_mtime < DB_SRC().stat().st_mtime
    return {
        "repo": str(REPO_ROOT()),
        "compile_db": str(DB_SRC()) if DB_SRC().exists() else None,
        "db_cached": DB_CACHE().exists(),
        "db_stale": stale,
        "clang_tidy": _tool_version(clang_tidy(), "--version"),
        "clang_format": _tool_version(clang_format(), "--version"),
        "current_session": current_session(),
        "source_dirs": [str(d) for d in SOURCE_DIRS()],
    }


# --------------------------------------------------------------------------
# Pre-commit hook
# --------------------------------------------------------------------------


def _in_scope(diag_file: str, scope: set[str]) -> bool:
    """True when *diag_file* (a path from a clang-tidy diagnostic) is one
    of the files in *scope* (absolute paths from the diff)."""
    norm = os.path.normcase(os.path.normpath(diag_file))
    return any(os.path.normcase(os.path.normpath(s)) == norm for s in scope)


def run_hook() -> int:
    targets = resolve_targets(diff=True, staged=True)
    if not targets["tidy"] and not targets["format"]:
        return 0

    scope = set(targets["scope"])
    result = analyze(
        targets["tidy"], jobs=DEFAULT_JOBS, scope="staged", files=targets["scope"]
    )
    fmt = format_files(targets["format"], check=True)

    # Only show diagnostics for files the user actually changed — otherwise
    # clang-tidy's -header-filter reports pre-existing findings in every
    # header the translation unit includes (dpi.h, sync.h, logger.h, etc.).
    filtered = [d for d in result["diagnostics"] if _in_scope(d["file"], scope)]
    n_pre_hunk = len(filtered)

    # Further filter to only lines the user's diff touched — avoids
    # blocking the commit on pre-existing findings in unchanged code.
    hunks = _diff_hunks(staged=True)
    if hunks:
        filtered = [d for d in filtered if d["file"] in hunks and d["line"] in hunks[d["file"]]]

    n_hunk_filtered = n_pre_hunk - len(filtered)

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
    print("  review then apply fixes:  uv run tidygate.py fix", file=sys.stderr)
    print("  apply formatting:         uv run tidygate.py format --write", file=sys.stderr)
    print("  re-stage and commit again.", file=sys.stderr)
    return 1


_HOOK_TEMPLATE = """#!/bin/sh
# Installed by: uv run tidygate.py install-hook
# Blocks a commit on clang-tidy findings or unformatted staged sources.
root=$(git rev-parse --show-toplevel 2>/dev/null) || exit 0
cd "$root" || exit 0
exec uv run tidygate.py hook
"""


def install_hook() -> dict:
    hooks_dir = REPO_ROOT() / ".git" / "hooks"
    if not hooks_dir.is_dir():
        _die(f"no .git/hooks directory under {REPO_ROOT().as_posix()} - is this a git checkout?")
    hook_path = hooks_dir / "pre-commit"
    hook_path.write_text(_HOOK_TEMPLATE, encoding="utf-8", newline="\n")
    try:
        hook_path.chmod(0o755)
    except OSError:
        pass
    return {"installed": str(hook_path)}


# --------------------------------------------------------------------------
# MCP server
# --------------------------------------------------------------------------


def build_mcp_server():
    from mcp.server.mcpserver import MCPServer

    server = MCPServer("tidygate")

    @server.tool()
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

    @server.tool()
    def apply_fixes_tool(session: str | None = None, allow_all: bool = False) -> dict:
        """Apply an analyze session's source-file fixes, once and serially.

        Only `src/` and `include/` files are fixed; test files are never
        auto-fixed (clang-tidy's fixes break CBelt's macros). Refuses when
        HEAD moved since the analyze, or when a whole-tree session is applied
        without allow_all=true.
        """
        return apply_fixes(session, allow_all=allow_all)

    @server.tool()
    def format_sources(diff: bool = True, staged: bool = True, check: bool = True) -> dict:
        """Run clang-format. check=true is a dry run that reports files needing
        formatting; check=false rewrites them in place."""
        targets = resolve_targets(diff=diff, staged=staged)
        return format_files(targets["format"], check=check)

    @server.tool()
    def build() -> dict:
        """Run an incremental cmake build and refresh the compile database."""
        return do_build()

    @server.tool()
    def affected_files(paths: list[str]) -> dict:
        """Map changed files to the translation units and headers they affect."""
        return affected(paths)

    @server.tool()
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
        "fix", help="apply the last analyze session's source fixes (tests are never auto-fixed)"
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

    sub.add_parser("build", help="incremental cmake build + refresh compile db")
    sub.add_parser("status", help="report db freshness, tool versions, session state")
    sub.add_parser("hook", help="pre-commit entry point")
    sub.add_parser("install-hook", help="install the pre-commit hook")
    sub.add_parser("mcp", help="run the stdio MCP server")

    p_affected = sub.add_parser("affected", help="map files to affected translation units")
    p_affected.add_argument("paths", nargs="+")

    args = parser.parse_args(argv)
    _set_root(Path(args.root) if args.root else None)
    # Resolve the repository once, before any command runs, so a failure here
    # is one clear message instead of whichever function happened to call git.
    REPO_ROOT()

    if args.command == "mcp":
        build_mcp_server().run()
        return 0
    if args.command == "hook":
        return run_hook()
    if args.command == "install-hook":
        return _emit(install_hook())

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

    if args.command == "build":
        return _emit(do_build())

    if args.command == "status":
        return _emit(status())

    if args.command == "affected":
        return _emit(affected(args.paths))

    parser.error(f"unknown command {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
