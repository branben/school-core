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

from src.crew import executor
from src.tools.omni_relay import OmniRouteTransport
from src.tools.omni_relay_tools import ToolRegistry

_ROLE = "ROLE: reviewer. Answer with a verdict and file:line."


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


def test_call_model_phase_path_forwards_the_system_prompt(monkeypatch):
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
