"""Guard tests for the Serena MCP adapter's timeout contract.

Background (measured 2026-12-12): ``_read_jsonrpc_response`` computed a
deadline but only checked it *between* ``proc.stdout.readline()`` calls.
A server that accepts the request and never answers therefore blocked the
reader forever. Measured: **84.9s** for a single ``find_symbol`` call while
pytest's per-test cap was 60s -- the school-core suite aborted at 87% with
no summary (``/tmp/sc_pytest3.log``, ``/tmp/sc_pytest4.log``).

The adapter's documented contract (module docstring) is "all failures return
``None`` or empty list". So a timeout must surface as ``None``, *promptly*,
and must not leave the child process running.

These tests are the veto-guard for over-eager dropping: a response that
arrives *before* the deadline must still be returned.
"""

import io
import json
import threading
import time

from src.tools import serena_adapter


class _FakeStdin:
    def __init__(self):
        self.written = []

    def write(self, data):
        self.written.append(data)
        return len(data)

    def flush(self):
        pass

    def close(self):
        pass


class _BlockingStdout:
    """stdout whose ``readline()`` never returns.

    Models the measured failure: the MCP server accepted the request and
    never wrote a response.
    """

    def __init__(self):
        self._never = threading.Event()

    def readline(self):
        self._never.wait()
        return ""


class _FakeProc:
    """Minimal ``subprocess.Popen`` stand-in for the adapter."""

    def __init__(self, stdout):
        self.stdin = _FakeStdin()
        self.stdout = stdout
        self.stderr = io.StringIO()
        self.terminated = False
        self.killed = False

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        return 0

    def poll(self):
        return None


def _install_fake_proc(monkeypatch, stdout):
    fake = _FakeProc(stdout)
    monkeypatch.setattr(serena_adapter, "serena_available", lambda: True)
    monkeypatch.setattr(serena_adapter.subprocess, "Popen", lambda *a, **k: fake)
    return fake


def test_timeout_is_enforced_when_the_server_never_answers(monkeypatch):
    """The deadline must be honoured even though readline() blocks."""
    _install_fake_proc(monkeypatch, _BlockingStdout())

    started = time.monotonic()
    result = serena_adapter._call_serena_tool("find_symbol", {}, timeout=1)
    elapsed = time.monotonic() - started

    assert result is None, "a timed-out call must return None, not hang"
    assert elapsed < 6, f"deadline not enforced: blocked for {elapsed:.1f}s"


def test_child_process_is_not_left_running_after_a_timeout(monkeypatch):
    """A timed-out call must shut the MCP server down, not leak it."""
    fake = _install_fake_proc(monkeypatch, _BlockingStdout())

    serena_adapter._call_serena_tool("find_symbol", {}, timeout=1)

    assert fake.terminated or fake.killed, "child left running after timeout"


def test_response_arriving_before_the_deadline_is_kept(monkeypatch):
    """Veto guard: a timely response must NOT be dropped.

    Guards against 'fixing' the hang by discarding every probe result.
    """
    init = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}})
    tool = json.dumps({
        "jsonrpc": "2.0",
        "id": 2,
        "result": {"content": [{"type": "text", "text": json.dumps(
            {"name": "Widget", "file": "a.py", "line": 3},
        )}]},
    })
    _install_fake_proc(monkeypatch, io.StringIO(init + "\n" + tool + "\n"))

    result = serena_adapter._call_serena_tool("find_symbol", {}, timeout=10)

    assert result == {"name": "Widget", "file": "a.py", "line": 3}
