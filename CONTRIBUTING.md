# Contributing

Thanks for considering contributing to tidygate.

tidygate is deliberately narrow in scope. It is not a general-purpose
clang-tidy runner, a build system, or an editor integration. Contributions
that widen that scope are unlikely to fit, but ideas and discussion are
always welcome.

## Issues

Open an issue for:

- **Bug reports** -- include a description of the bug, your tidygate and
  clang-tidy version, operating system, and a minimal reproduction (a single
  C/C++ file and a compile_commands.json is ideal).
- **Feature requests** -- explain the use case behind the idea, not just the
  proposed solution. tidygate keeps a small, opinionated surface on purpose:
  what decides a request is whether it belongs in a pre-commit gate
  at all, and what it would cost to maintain.

Pull requests are currently locked. If you have a fix or improvement, open an
issue first and discuss it there.

## Development

```bash
git clone https://github.com/Alex98235/tidygate
cd tidygate
pip install -e ".[test]"
python -m pytest
```

Run the integration tests (requires clang-tidy, clang-format and
run-clang-tidy on PATH):

```bash
python -m pytest -m integration
```

## Design principles

1. **One file.** tidygate.py is the whole tool. No plugins, no framework.
2. **Zero runtime dependencies.** The MCP server is an optional extra.
3. **Fail loudly.** A gate that silently matches no files is indistinguishable
   from a passing gate.
4. **Staged content only.** Analysis runs against the index, never the working
   tree.
5. **Fix serially.** Never apply two clang-tidy fixes in parallel.
