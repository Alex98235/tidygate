"""
Tests for the MCP server surface.

These speak the protocol the way a client does: spawn `tidygate mcp`, send
JSON-RPC over stdin, read responses from stdout. That catches what importing the
module cannot - a server that registers tools but never starts, or one that
requires a repository before it will talk.

Needs the `mcp` extra, so the module is skipped when it is absent.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("mcp", reason="requires the mcp extra")

PROTOCOL = "2024-11-05"


def _request(request_id: int, method: str, params: dict | None = None) -> bytes:
    return (json.dumps(
        {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}
    ) + "\n").encode()


def _handshake(cwd: Path, *extra: str, timeout: float = 15) -> dict[int, dict]:
    """Run initialize + tools/list and return responses keyed by id.

    Keeps stdin open while reading so the server finishes its event loop
    before EOF triggers the task-group cancel that races against a pipelined
    tools/list.
    """
    import threading

    proc = subprocess.Popen(
        [sys.executable, "-m", "tidygate", *extra, "mcp"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=cwd,
    )

    # Line buffer filled by a reader thread, consumed by the main thread.
    _lines: list[bytes] = []
    _lock = threading.Lock()
    _got_line = threading.Event()

    def _reader() -> None:
        try:
            for raw in proc.stdout:
                with _lock:
                    _lines.append(raw)
                _got_line.set()
        except ValueError:
            pass

    t = threading.Thread(target=_reader, daemon=True)
    t.start()

    responses: dict[int, dict] = {}
    expected = {1, 2}

    # Pipeline both requests before reading any responses.
    for req_id, method, params in [
        (1, "initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                           "clientInfo": {"name": "pytest", "version": "1"}}),
        (2, "tools/list", None),
    ]:
        proc.stdin.write(_request(req_id, method, params))
    proc.stdin.flush()

    # Drain responses until we have all we need.
    while expected - set(responses):
        if not _got_line.wait(timeout=timeout):
            raise AssertionError(
                f"timed out waiting for response; have {list(responses)}\n"
                f"stderr: {proc.stderr.read().decode('utf-8', 'replace')[:800]}"
            )
        _got_line.clear()
        with _lock:
            for raw in list(_lines):
                _lines.remove(raw)
                line = raw.strip()
                if not line.startswith(b"{"):
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict) and msg.get("id") in expected:
                    responses[msg["id"]] = msg

    # Clean up.
    proc.stdin.close()
    proc.stdout.close()
    proc.wait(timeout=timeout)
    return responses


class TestServerStartsOutsideARepository:
    """A client chooses the working directory; the server must still start."""

    def test_starts_in_a_directory_that_is_not_a_repository(self, tmp_path: Path) -> None:
        plain = tmp_path / "not-a-repo"
        plain.mkdir()
        responses = _handshake(plain)
        assert 1 in responses, "initialize was not answered"
        assert 2 in responses, "tools/list was not answered"

    def test_startup_does_not_require_git(self, tmp_path: Path) -> None:
        """No work tree above tmp_path is the normal case for an editor spawn."""
        plain = tmp_path / "plain"
        plain.mkdir()
        responses = _handshake(plain)
        tools = responses[2]["result"]["tools"]
        assert tools, "server answered but exposed no tools"


class TestProtocolSurface:
    def test_identifies_itself(self, tmp_path: Path) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()
        info = _handshake(plain)[1]["result"]["serverInfo"]
        assert info["name"] == "tidygate"
        assert info["version"]

    def test_exposes_the_documented_tools(self, tmp_path: Path) -> None:
        """The README table is a promise; this is the check that keeps it true."""
        plain = tmp_path / "plain"
        plain.mkdir()
        names = {t["name"] for t in _handshake(plain)[2]["result"]["tools"]}
        assert names == {
            "analyze_targets",
            "apply_fixes_tool",
            "format_sources",
            "affected_files",
            "status_tool",
        }

    def test_every_tool_has_a_description_and_schema(self, tmp_path: Path) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()
        for tool in _handshake(plain)[2]["result"]["tools"]:
            assert tool.get("description"), f"{tool['name']} has no description"
            assert "inputSchema" in tool, f"{tool['name']} has no input schema"


class TestRootOption:
    def test_root_flag_is_accepted_by_the_server(self, tmp_path: Path) -> None:
        """--root pins the repository for a client that spawns from elsewhere."""
        repo = tmp_path / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        responses = _handshake(tmp_path, "--root", str(repo))
        assert 2 in responses
        assert responses[2]["result"]["tools"]
