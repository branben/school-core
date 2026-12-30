"""The tool path must carry the SAME context the tool-less path carries.

Two greptile P1 findings on PR #212, both about the tool path diverging from
the path it replaced:

1. `src/crew/executor.py:657` -- `OmniRouteTransport.from_env(model=combo)`
   passed no `base_url`, so the tool path posted to the transport's default
   (`http://localhost:20128`) while `_omniroute_call` posted to
   `omniroute_base()`. With `OMNIROUTE_BASE` pointing at a remote or tunnelled
   gateway the two paths hit DIFFERENT hosts, and a crew with no local gateway
   failed outright. `OMNIROUTE_BASE` carries an OpenAI-style `/v1` suffix
   (`executor.py:15`) while this transport appends `/v1/chat/completions`, so
   the suffix must be stripped exactly once or the path becomes
   `/v1/v1/chat/completions`.

2. `src/tools/omni_relay.py:663` -- adding the `from_env` classmethod made the
   tool path live for ordinary `call_model` calls, but that path sent only
   `phase_system_text + prompt`. The executor puts the caller's role
   instructions in `system_prompt` (`executor.py:630-632`), so a student call
   lost them. Before the classmethod the call fell through to
   `_omniroute_call`, which sent `messages` -- so making tools work introduced
   this regression.

Hermetic throughout: `_exchange` is the transport's own documented seam, so no
socket is opened and no credential is spent.
"""
from __future__ import annotations

import pytest

from src.crew import executor
from src.tools.omni_relay import OmniRouteTransport
from src.tools.omni_relay_tools import ToolRegistry

_ROLE = "ROLE: reviewer. Answer with a verdict and file:line."


@pytest.fixture
def pinned_combo(monkeypatch):
    """Pin the router draw so `call_model` cannot be routed to the a2a combo.

    `executor.select_combo` is an epsilon-greedy bandit whose candidate pool is
    every value in `COMBO_MAP` -- which includes `a2a/antigravity`. Measured
    over 3000 draws: 27 return it (~0.9%). `_healthy_combo` filters a2a out of
    its ALTERNATIVES but passes an a2a INPUT through unchanged, so a draw of
    `a2a/antigravity` reaches `call_model`'s `combo.startswith("a2a/")` branch
    and calls `_a2a_call`, which calls `_resolve_api_key()`. On any host with
    no `OMNIROUTE_API_KEY` (CI, and any clean checkout) that raises
    `ExecutorError`, so these tests reddened ~1% of runs -- a required check
    (`pytest (py3.11)`) failed on head `04e85dac` for exactly this.

    These tests exercise the phase/tool path, not routing, so the draw is
    pinned to a non-a2a combo. This is DEFENCE IN DEPTH, not the root-cause
    fix: the underlying routing defect -- a chat role can be served by the a2a
    protocol -- is fixed at the source in PR #214.
    """
    monkeypatch.setattr(executor, "select_combo",
                        lambda *a, **k: "auto/best-free")


def _answer(text: str = "done") -> dict:
    return {
        "model": "some/model:free",
        "choices": [
            {"message": {"content": text, "role": "assistant"},
             "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }


def _recording_transport(bodies: list) -> OmniRouteTransport:
    """A transport whose upstream exchange is captured instead of sent."""
    t = OmniRouteTransport(
        api_key="test-key-not-real", model="some/model:free",
        base_url="http://localhost:20128",
    )

    def _exchange(body):
        bodies.append(body)
        return _answer()

    t._exchange = _exchange
    return t


# --- finding 1: the configured gateway base ---------------------------------


def test_from_env_uses_the_configured_gateway_base(monkeypatch):
    monkeypatch.setenv("OMNIROUTE_BASE", "https://tunnel.example.com/v1")
    monkeypatch.setenv("OMNIROUTE_API_KEY", "test-key-not-real")

    t = OmniRouteTransport.from_env(model="auto/best-free")

    # The /v1 suffix belongs to OMNIROUTE_BASE; this transport adds its own.
    assert t.base_url == "https://tunnel.example.com"
    assert f"{t.base_url}/v1/chat/completions" == (
        "https://tunnel.example.com/v1/chat/completions")


def test_from_env_default_base_is_unchanged_when_unset(monkeypatch):
    """Unset env must reproduce the historical default byte-identically."""
    monkeypatch.delenv("OMNIROUTE_BASE", raising=False)
    monkeypatch.setenv("OMNIROUTE_API_KEY", "test-key-not-real")

    t = OmniRouteTransport.from_env(model="auto/best-free")

    assert t.base_url == "http://localhost:20128"


def test_from_env_explicit_base_url_still_wins(monkeypatch):
    """An explicit override is not clobbered by the env resolution."""
    monkeypatch.setenv("OMNIROUTE_BASE", "https://tunnel.example.com/v1")
    monkeypatch.setenv("OMNIROUTE_API_KEY", "test-key-not-real")

    t = OmniRouteTransport.from_env(model="m", base_url="http://127.0.0.1:9")

    assert t.base_url == "http://127.0.0.1:9"


def test_the_tool_path_and_the_fallback_path_share_one_host(monkeypatch):
    """The regression was two paths, two hosts. One resolution, one host."""
    monkeypatch.setenv("OMNIROUTE_BASE", "https://tunnel.example.com/v1")
    monkeypatch.setenv("OMNIROUTE_API_KEY", "test-key-not-real")

    t = OmniRouteTransport.from_env(model="auto/best-free")

    assert executor.omniroute_base().startswith(t.base_url)
    assert t.base_url in executor.omniroute_base()


# --- finding 2: the caller's instructions ----------------------------------


def test_tool_path_sends_the_callers_system_prompt(tmp_path):
    bodies: list = []
    t = _recording_transport(bodies)

    out = t.complete_with_tools(
        "do the thing", ToolRegistry(root=tmp_path), system_prompt=_ROLE)

    assert out == b"done"
    msgs = bodies[0]["messages"]
    assert msgs[0] == {"role": "system", "content": _ROLE}
    assert msgs[1] == {"role": "user", "content": "do the thing"}


def test_tool_path_omits_an_empty_system_prompt(tmp_path):
    """With no instructions the body stays exactly what it was."""
    bodies: list = []
    t = _recording_transport(bodies)

    t.complete_with_tools("go", ToolRegistry(root=tmp_path))

    assert bodies[0]["messages"] == [{"role": "user", "content": "go"}]


def test_call_model_phase_path_forwards_the_system_prompt(monkeypatch,
                                                          pinned_combo):
    """The executor must hand the tool path what it puts in `messages`.

    `system_prompt` already carries the phase prompt (executor.py:565-570
    merges them), so it must travel as a system message and must NOT also be
    prepended to the user turn -- that would send the phase prompt twice.
    """
    seen: dict = {}

    class _T:
        def complete_with_tools(self, prompt, tools, *, max_turns=None,
                                metrics=None, system_prompt=None):
            seen["prompt"] = prompt
            seen["system_prompt"] = system_prompt
            return b"ok"

    out = executor.call_model(
        "reviewer", "do the thing", system_prompt=_ROLE, phase="review",
        transport=_T())

    assert out == "ok"
    assert seen["system_prompt"] is not None, (
        "the tool path was handed no system prompt -- the caller's role "
        "instructions were dropped")
    assert _ROLE in seen["system_prompt"]
    assert seen["prompt"] == "do the thing"


# --- the tool path must survive a default caller ---------------------------


def test_from_env_treats_a_none_timeout_as_not_supplied(monkeypatch):
    """`from_env(timeout=None)` must mean "no override", not a crash.

    `call_model` forwards its own `timeout`, whose default is `None`
    (`executor.py:524`). `from_env` passed it straight into `__init__`, where
    `float(None)` raised TypeError -- so construction failed for every caller
    that did not name a timeout (school-core-jqaf).
    """
    monkeypatch.setenv("OMNIROUTE_API_KEY", "test-key-not-real")

    t = OmniRouteTransport.from_env(model="some/model:free", timeout=None)

    assert t.timeout == 180.0


def test_call_model_phase_path_uses_the_default_timeout(monkeypatch, tmp_path,
                                                        pinned_combo):
    """A caller that omits `timeout` must still reach the TOOL path.

    The bare `except Exception: t = None` around the construction swallowed the
    TypeError and silently fell through to the tool-less `_omniroute_call` --
    the same divergence between the two paths this module exists to prevent.
    """
    monkeypatch.setenv("OMNIROUTE_API_KEY", "test-key-not-real")
    seen = {"tool": 0, "toolless": 0}

    def _cwt(self, *a, **kw):
        seen["tool"] += 1
        return b"tool-path"

    def _toolless(*a, **kw):
        seen["toolless"] += 1
        return _answer("tool-less")

    monkeypatch.setattr(OmniRouteTransport, "complete_with_tools", _cwt)
    monkeypatch.setattr(executor, "_omniroute_call", _toolless)

    out = executor.call_model("coder", "go", phase="prime", root=tmp_path)

    assert seen["tool"] == 1, (
        "the phase path fell through to the tool-less call: from_env was "
        "handed timeout=None and raised")
    assert seen["toolless"] == 0
    assert out == "tool-path"


def test_call_model_phase_path_keeps_an_explicit_timeout(monkeypatch, tmp_path,
                                                         pinned_combo):
    """Explicit wins over the resolved default, and the default still works."""
    monkeypatch.setenv("OMNIROUTE_API_KEY", "test-key-not-real")
    seen: dict = {}

    def _cwt(self, *a, **kw):
        seen["timeout"] = self.timeout
        return b"ok"

    monkeypatch.setattr(OmniRouteTransport, "complete_with_tools", _cwt)
    monkeypatch.setattr(
        executor, "_omniroute_call",
        lambda *a, **kw: _answer("tool-less"))

    executor.call_model("coder", "go", phase="prime", root=tmp_path, timeout=30)
    assert seen.get("timeout") == 30.0

    executor.call_model("coder", "go", phase="prime", root=tmp_path)
    assert seen.get("timeout") == 180.0, (
        "the default caller must get the transport's own default, not crash "
        "into the tool-less path")
