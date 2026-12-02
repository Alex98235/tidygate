# tidygate

A clang-tidy / clang-format pre-commit gate that only complains about the lines
you changed.

**Opinionated, not a framework.** One Python file, MIT licence, zero runtime
dependencies.

---

## Quickstart

```bash
# Run from git (no install needed)
uvx --from git+https://github.com/Alex98235/tidygate tidygate --help

# Or install it
uv tool install git+https://github.com/Alex98235/tidygate

# Write a config
tidygate init

# Run the gate on your staged changes
tidygate hook
```

### With the pre-commit framework

```yaml
# .pre-commit-config.yaml
repos:
  - repo: https://github.com/Alex98235/tidygate
    rev: v0.1.2
    hooks:
      - id: tidygate
```

### Without pre-commit

```bash
tidygate install-hook
```

This writes a native `.git/hooks/pre-commit` that runs `tidygate hook` on every
`git commit`. The hook is fail-only: it reports findings and exits non-zero,
leaving you to apply fixes and re-stage.

### Updating

A git install is pinned to whatever it was installed from, so updating means
installing again at an explicit ref:

```bash
# An exact release
uv tool install --force git+https://github.com/Alex98235/tidygate@v0.1.2

# The latest commit on main
uv tool install --force git+https://github.com/Alex98235/tidygate
```

`uv tool upgrade` is unreliable for git sources, since it may reuse the cached
checkout; pin the ref instead. With the pre-commit framework, update `rev:` in
`.pre-commit-config.yaml` and run `pre-commit autoupdate`.

---

## How it works

tidygate runs clang-tidy and clang-format over your **staged** files (the
files that would go into the next commit) and reports only findings that land
on lines the diff actually changed.

1. It diffs the index to find what changed and where.
2. It materialises the staged content into a temporary directory, so
    analysis always sees exactly what you intend to commit, not your
    working tree.
3. It runs `run-clang-tidy` once per compile-database entry, in parallel, so a
    file built by more than one target - release, debug, tests - is analysed in
    every configuration and a finding behind a configuration-specific macro is
    not skipped. Translation units pulled in by a changed header are included.
4. It filters every diagnostic against the diff hunks: a warning on an
    unchanged line is silently dropped.
5. It runs `clang-format --dry-run` on the same set of files.
6. It exits non-zero with a readable summary when anything is wrong.

Because analysis never writes source, clang-tidy can run every translation unit
in parallel without races on shared headers.

### Fixing findings

```bash
# Review what clang-tidy found
# (runs automatically whenever you commit if you installed the pre-commit hook)
tidygate hook

# Apply auto-fixes for the current session
tidygate fix

# Format staged files.
tidygate format --write

# Re-stage and commit
git add -u
git commit
```

---

## Configuration

tidygate reads `tidygate.toml` at the git repository root. Run `tidygate init`
to write the template, then edit.

```toml
# Roots scanned for sources. Each must exist.
source_roots = ["src", "include"]

# Paths inside source_roots that are analysed but never written.
# clang-tidy can break function-like macros, so test fixtures and
# generated code are good candidates.
never_fix = ["test/**"]

# clang-tidy -header-filter regex. Generated from source_roots when absent.
# header_filter = .*[/\\](src|include)([/\\].*)?$

# File suffixes treated as C/C++ sources.
# suffixes = [".cpp", ".h", ".hpp", ".cc", ".cxx", ".hh"]

# Compile database. tidygate never builds your project.
compile_db = "build/compile_commands.json"

# Where sessions and the cached database are kept.
# work_dir = "build/.tidygate"
```

### Keys

| Key | Required | Default | Description |
| --- | --- | --- | --- |
| `source_roots` | yes | — | Directories scanned for C/C++ sources. Each must exist. |
| `never_fix` | no | `[]` | Glob patterns for paths inside source_roots that are analysed but never written. `*` stops at `/`, `**` spans directories. |
| `header_filter` | no | Generated from source_roots | Regex passed to clang-tidy's `-header-filter`. |
| `suffixes` | no | `[".cpp", ".h", ".hpp", ".cc", ".cxx", ".hh"]` | File suffixes treated as C/C++ sources. |
| `compile_db` | no | `build/compile_commands.json` | Path to `compile_commands.json`, relative to the repository root. |
| `work_dir` | no | `<compile_db dir>/.tidygate` | Where sessions, cached database and fix files are kept. |

### Glob language

A small, documented pattern language for `never_fix`:

- `*` matches everything except `/`.
- `?` matches a single character except `/`.
- `**` matches any number of directories, including none.
- A pattern whose final segment is a literal name or `**` also covers
  everything beneath it. So `test`, `test/**` and `test/` all mean the
  whole `test/` tree, while `test/*.cpp` is files directly inside `test/`
  only, and `*.md` is files at the repository root.

---

## MCP server

tidygate can run as a stdio MCP server exposing its analysis, fixing and
formatting as tools an agent can call directly. Requires the `mcp` extra:

```bash
# Run once
uvx --with mcp --from git+https://github.com/Alex98235/tidygate tidygate mcp

# Or install with MCP support
uv tool install --with mcp git+https://github.com/Alex98235/tidygate
tidygate mcp
```

### OpenCode configuration

```json
{
  "mcp": {
    "tidygate": {
      "type": "local",
      "command": ["tidygate", "mcp"],
      "enabled": true
    }
  }
}
```

Restart opencode after changing the config, since it is loaded once at startup.

### Tools

| Tool | Description |
| --- | --- |
| `analyze_targets` | Run clang-tidy. `diff=true` (default) limits to staged files and maps changed headers; `diff=false` covers the whole tree. Returns diagnostics and a fix-list. |
| `apply_fixes_tool` | Apply the last analyze session's source-file fixes, once and serially. Refuses a stale session (HEAD moved) or a whole-tree session without `allow_all=true`. |
| `format_sources` | Run clang-format. `check=true` (default) is a dry run; `check=false` rewrites in place. |
| `affected_files` | Map files to the translation units and headers they affect. |
| `status_tool` | Report compile-database freshness, tool versions and session state. |

---

## Commands

| Command | Description |
| --- | --- |
| `tidygate hook` | Run the gate on staged changes. Exit 0 on clean, 1 on findings. |
| `tidygate init` | Write a `tidygate.toml` template. Refuses to overwrite. |
| `tidygate status` | Show paths, tool versions, session state. Never fails on a missing toolchain. |
| `tidygate analyze [--all]` | Run clang-tidy and export fixes. Staged files by default; `--all` for the whole source tree. |
| `tidygate fix [--all]` | Apply the last `analyze` session's fixes serially. |
| `tidygate format [--write]` | Check or apply clang-format. Dry run by default. |
| `tidygate install-hook` | Write a native `.git/hooks/pre-commit`. |
| `tidygate affected <path>...` | Show which translation units include the given headers. |
| `tidygate mcp` | Start a stdio MCP server exposing `analyze_targets`. Requires `mcp` extra. |

---

## Platform support

tidygate runs on **Linux, macOS and Windows (MSYS2)**.

- **MSYS2 drive paths** (`/C/...`) in compile databases are rewritten to native
  form. This is the only MSYS2-specific code and is gated to `os.name == "nt"`.
- **Tool discovery** uses `shutil.which` with a sibling-probe next to
  clang-tidy (run-clang-tidy ships without an extension on Windows).
- **Git hooks** use the standard `#!/bin/sh` shebang. This works on MSYS2 and
  Git for Windows (which ships a POSIX emulation layer). Native cmd/PowerShell
  without a POSIX shell on PATH cannot run the native hook; use the pre-commit
  framework instead.
- **Python 3.11+** is required. The glob matcher is written out (~15 lines)
  rather than relying on `PurePath.full_match` (3.13) or `fnmatch` (which maps
  `**` onto `*`).

---

## Limitations

- **Needs a compile database.** tidygate does not build your project. Point
  `compile_db` at an existing `compile_commands.json`.
- **Needs the clang toolchain.** clang-tidy, clang-format, run-clang-tidy and
  clang-apply-replacements must be on PATH.
- **Fail-only hook.** tidygate never rewrites source during a commit. Run
  `tidygate fix` and `tidygate format --write` manually, then re-stage.
- **No CI integration beyond a non-zero exit code.** tidygate exits 1 on
  findings; pipe that into your CI.
- **No editor or LSP integration.** It is a pre-commit gate, not a language
  server.

---

## Licence

MIT
