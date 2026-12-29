"""Combo resolution + readiness probing: the coder must reach a live pool.

Regression context (2026-12-15): the coder role was pinned to
``mistral/codestral-latest`` while every mistral credential in OmniRoute was
expired (401). The director's readiness probe swallowed the failure
(``except Exception: return 0.0``), so the coder looked "not ready", the task
escalated to an A2A fallback whose Gemini credential was *also* dead, and a
green CI cycle executed zero issues.

Three things are asserted here:
  1. an operator can pin a role's combo from the environment, and that pin
     beats the ACRouter's learned experience (a dead provider recorded as
     "successful" in a past era must not keep steering routing to it);
  2. the static default for ``coder`` is a pool that actually answers;
  3. the readiness probe gives a live model enough time -- a slow-but-live
     pool must not be indistinguishable from a dead one.
"""
from __future__ import annotations

import os
import urllib.request

import pytest

from src.crew import executor

# Combos proven to return a real completion against the local OmniRoute
# gateway (measured 2026-12-15). Changing the coder default to a pool that is
# not on this list must be a conscious decision, not an accident.
LIVE_CODER_COMBOS = {"openrouter/auto"}


class _RouterPreferringAnotherCombo:
    """Stand-in router whose learned experience points at a DIFFERENT combo."""

    def select_combo(self, agent_name, tool_augmented=False):
        return "learned/experience-combo"


def test_coder_combo_env_override_beats_the_router(monkeypatch):
    """SCHOOL_COMBO_CODER must win over both COMBO_MAP and ACRouter experience.

    The pin is deliberately a value that differs from the static default AND
    from what the router would pick. When this test was first written the pin
    equalled the new COMBO_MAP default, so it passed whether or not the
    override was honoured at all -- a green test that proved nothing.
    """
    pinned = "auto/best-coding"
    assert pinned != executor.COMBO_MAP["coder"], (
        "the pin must differ from the static default or this test proves nothing"
    )
    monkeypatch.setattr(executor, "_get_router", lambda: _RouterPreferringAnotherCombo())
    monkeypatch.setenv("SCHOOL_COMBO_CODER", pinned)
    assert executor.select_combo("coder") == pinned
    assert executor.resolve_combo("coder") == pinned


def test_without_override_the_learned_router_is_consulted(monkeypatch):
    """Counter-test: with no pin, the router's learned choice is used.

    This is the falsifying half -- it fails if the override leaks into the
    unpinned path, which the test above cannot detect on its own.
    """
    monkeypatch.setattr(executor, "_get_router", lambda: _RouterPreferringAnotherCombo())
    monkeypatch.delenv("SCHOOL_COMBO_CODER", raising=False)
    assert executor.select_combo("coder") == "learned/experience-combo"


def test_without_override_the_static_map_is_used(monkeypatch):
    """No env pin -> unchanged behaviour (cold start == static COMBO_MAP)."""
    monkeypatch.delenv("SCHOOL_COMBO_CODER", raising=False)
    assert executor.resolve_combo("coder") == executor.COMBO_MAP["coder"]


def test_unknown_role_has_no_combo(monkeypatch):
    monkeypatch.delenv("SCHOOL_COMBO_NOT_A_ROLE", raising=False)
    assert executor.resolve_combo("not-a-role") is None


def test_static_coder_default_is_a_live_pool():
    """The coder default must be a pool that answers, not the dead mistral one."""
    assert executor.COMBO_MAP["coder"] in LIVE_CODER_COMBOS


def test_readiness_probe_gives_a_live_model_enough_time(monkeypatch):
    """A slow-but-live model must not look like a dead pool.

    Gateway latency on this host was measured at 0.8s-21s under load, and the
    probe used to time out at 10s -- which turned a healthy pool into
    confidence 0.0 -> "coder not ready" -> escalate to a dead A2A fallback.
    """
    from src.core import director

    seen: dict = {}

    def fake_call_model(agent, prompt, timeout=None, **kwargs):
        seen["timeout"] = timeout
        if timeout is None or timeout < 20:
            raise TimeoutError("slow but live model")
        return "8"

    monkeypatch.setattr(director, "call_model", fake_call_model)
    confidence = director._check_readiness("coder", "code-implementation", "medium", "prompt")
    assert confidence == 8.0, "a live model that answers in 25s must not score 0.0"
    assert seen["timeout"] >= 20


def _omniroute_reachable() -> bool:
    try:
        req = urllib.request.Request(
            "http://localhost:20128/v1/models",
            headers={"Authorization": f"Bearer {os.environ.get('OMNIROUTE_API_KEY', '')}"},
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status == 200
    except Exception:
        return False


@pytest.mark.live
@pytest.mark.skipif(not _omniroute_reachable(), reason="OmniRoute not reachable")
def test_coder_combo_completes_against_the_live_gateway():
    """Live proof: the configured coder combo returns a real completion.

    The request is shaped exactly like the production path (``_omniroute_call``
    in src/crew/executor.py: temperature 0.3, max_tokens 4096, non-streaming).
    A small max_tokens would pass on a pool that the real call rejects -- the
    openrouter key can afford ~2130 of the 4096 tokens school-core asks for,
    so a 3-token probe says 200 while the real call says 402.
    """
    combo = executor.resolve_combo("coder")
    body = (
        '{"model":"%s","messages":[{"role":"user","content":"reply with the single word: ok"}],'
        '"temperature":0.3,"max_tokens":4096,"stream":false}' % combo
    ).encode()
    req = urllib.request.Request(
        "http://localhost:20128/v1/chat/completions",
        data=body,
        headers={
            "Authorization": f"Bearer {os.environ.get('OMNIROUTE_API_KEY', '')}",
            "Content-Type": "application/json",
            "User-Agent": "OpenCode/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        assert r.status == 200
        payload = r.read().decode()
    assert "choices" in payload, payload[:400]
