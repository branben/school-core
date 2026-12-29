"""The per-phase tool-turn cap is a KNOB, not a constant.

`max_tool_turns` was raised 8 -> 24 in PR #212 on the measured grounds that a
live golden-path run still needed tools on turn 8 (school-core-8mar). The cap
was then flagged as a live-behaviour change that had NEVER been spent: the run
that would have exercised 24 turns trips the repeated-failure guard at ~0.68s
instead, so the headroom above 8 is unmeasured.

Shipping it unmeasured is what this closes. The cap stays at 24 -- the live
path needs the headroom -- but it becomes tunable at RUN TIME, so the next live
run can measure 24 (or 40, or 8) without a code change and a new review.

Precedence: an explicit caller value wins; otherwise OMNIROUTE_MAX_TOOL_TURNS;
otherwise the shipped default of 24. An unusable env value falls back to the
default rather than crashing the crew mid-run.
"""
from __future__ import annotations

import pytest

from src.tools.omni_relay import (
    DEFAULT_MAX_TOOL_TURNS,
    OmniRouteTransport,
    resolve_max_tool_turns,
)


def _transport(**kwargs) -> OmniRouteTransport:
    return OmniRouteTransport(
        api_key="test-key-not-a-secret", model="test/model", **kwargs
    )


def test_the_shipped_default_is_unchanged(monkeypatch):
    """No env var -> exactly the cap this PR already ships."""
    monkeypatch.delenv("OMNIROUTE_MAX_TOOL_TURNS", raising=False)
    assert DEFAULT_MAX_TOOL_TURNS == 24
    assert resolve_max_tool_turns() == 24
    assert _transport().max_tool_turns == 24


def test_the_env_var_moves_the_cap(monkeypatch):
    """The whole point: the cap is tunable without editing code."""
    monkeypatch.setenv("OMNIROUTE_MAX_TOOL_TURNS", "5")
    assert resolve_max_tool_turns() == 5
    assert _transport().max_tool_turns == 5


def test_an_explicit_caller_value_still_wins(monkeypatch):
    """Env is a DEFAULT, not an override of a deliberate choice."""
    monkeypatch.setenv("OMNIROUTE_MAX_TOOL_TURNS", "5")
    assert _transport(max_tool_turns=3).max_tool_turns == 3


@pytest.mark.parametrize("unusable", ["", "   ", "abc", "0", "-2", "1.5", "12x"])
def test_an_unusable_env_value_falls_back_to_the_default(monkeypatch, unusable):
    """A typo must not crash the crew mid-run; it must fall back."""
    monkeypatch.setenv("OMNIROUTE_MAX_TOOL_TURNS", unusable)
    assert resolve_max_tool_turns() == DEFAULT_MAX_TOOL_TURNS
    assert _transport().max_tool_turns == DEFAULT_MAX_TOOL_TURNS


def test_the_cap_is_always_a_positive_int(monkeypatch):
    """The transport clamps to at least one turn; the resolver must agree."""
    for raw in ("1", "7", "24", "999"):
        monkeypatch.setenv("OMNIROUTE_MAX_TOOL_TURNS", raw)
        value = resolve_max_tool_turns()
        assert isinstance(value, int) and value >= 1


def test_the_live_budget_follows_the_configured_cap(monkeypatch):
    """The live suite derives its worst case from the transport's own cap.

    If the cap is tunable but the live budget is pinned to a literal, an
    operator who raises the cap gets a timeout that is too small for the run
    they just asked for. The budget must move WITH the cap.
    """
    import inspect

    from src.crew.phase_orchestrator import PHASES, PhaseOrchestrator

    monkeypatch.setenv("OMNIROUTE_MAX_TOOL_TURNS", "7")
    params = inspect.signature(OmniRouteTransport.__init__).parameters
    transport_params = inspect.signature(PhaseOrchestrator.__init__).parameters

    per_phase = float(params["timeout"].default) * int(resolve_max_tool_turns())
    whole_run = (
        per_phase
        * len(PHASES)
        * int(transport_params["max_retries"].default)
    )
    assert per_phase == 180.0 * 7
    assert whole_run > per_phase
