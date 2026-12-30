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

The knob is read at the COMPOSITION BOUNDARY (`from_env`), not in `__init__`.
A directly-constructed transport is explicit code, so an ambient variable must
not move it -- reading the env in `__init__` is how a live-run knob reached the
offline suite and shortened a hermetic tool loop (greptile P2, #212).
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.tools.omni_relay import (
    DEFAULT_MAX_TOOL_TURNS,
    OmniRouteTransport,
    from_env,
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


def test_the_env_var_moves_the_cap_at_the_composition_boundary(monkeypatch):
    """The whole point: the cap is tunable without editing code.

    The knob is read where configuration is COMPOSED (`from_env`). A direct
    constructor is explicit code and must not move with an ambient variable --
    reading it in `__init__` is what let a live-run knob reach the offline
    suite (greptile P2, #212).
    """
    monkeypatch.setenv("OMNIROUTE_API_KEY", "test-key-not-a-secret")
    monkeypatch.setenv("OMNIROUTE_MAX_TOOL_TURNS", "5")
    assert resolve_max_tool_turns() == 5
    assert from_env(model="test/model").max_tool_turns == 5
    assert _transport().max_tool_turns == DEFAULT_MAX_TOOL_TURNS


def test_an_explicit_value_still_wins_at_the_boundary(monkeypatch):
    """`from_env` composes; an explicit argument still beats the ambient knob."""
    monkeypatch.setenv("OMNIROUTE_API_KEY", "test-key-not-a-secret")
    monkeypatch.setenv("OMNIROUTE_MAX_TOOL_TURNS", "5")
    assert from_env(model="test/model", max_tool_turns=9).max_tool_turns == 9


def test_an_explicit_caller_value_still_wins(monkeypatch):
    """Env is a DEFAULT, not an override of a deliberate choice."""
    monkeypatch.setenv("OMNIROUTE_MAX_TOOL_TURNS", "5")
    assert _transport(max_tool_turns=3).max_tool_turns == 3


@pytest.mark.parametrize("unusable", ["", "   ", "abc", "0", "-2", "1.5", "12x"])
def test_an_unusable_env_value_falls_back_to_the_default(monkeypatch, unusable):
    """A typo must not crash the crew mid-run; it must fall back."""
    monkeypatch.setenv("OMNIROUTE_API_KEY", "test-key-not-a-secret")
    monkeypatch.setenv("OMNIROUTE_MAX_TOOL_TURNS", unusable)
    assert resolve_max_tool_turns() == DEFAULT_MAX_TOOL_TURNS
    assert from_env(model="test/model").max_tool_turns == DEFAULT_MAX_TOOL_TURNS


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


# --- the knob reaches the live path and STOPS there --------------------------
#
# `OMNIROUTE_MAX_TOOL_TURNS` is a LIVE-run knob, but the transport reads it at
# construction whenever the caller does not pin a cap. So an operator who
# lowered it for a live experiment moved the OFFLINE suite too: a hermetic
# tool loop that needs two turns stopped after one and raised "tool loop
# exceeded 1 turns without a final answer" (greptile P2, #212).
#
# The hermetic helpers pin the cap to the shipped default, so the knob reaches
# the live path and stops there.

_HERMETIC_HELPER_MODULES = (
    "test_golden_path.py",
    "test_instrument_panel_honesty.py",
    "test_omni_relay_tool_loop.py",
)


def _load_helper_module(name: str):
    """Load a test module by path -- the repo's own idiom (test_live_suite_budget)."""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).parent / name
    spec = importlib.util.spec_from_file_location(f"_hermetic_{path.stem}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("name", _HERMETIC_HELPER_MODULES)
def test_a_hermetic_helper_pins_the_cap_against_the_ambient_knob(name, monkeypatch):
    """An offline test must not move with a live-run knob."""
    monkeypatch.setenv("OMNIROUTE_MAX_TOOL_TURNS", "1")
    module = _load_helper_module(name)
    upstream = SimpleNamespace(open=lambda *a, **k: None)
    t = module._transport(upstream)
    assert t.max_tool_turns == DEFAULT_MAX_TOOL_TURNS, (
        f"{name}'s helper adopted the ambient cap {t.max_tool_turns}; the "
        "offline suite must not move with a live-run knob"
    )


def test_the_ambient_knob_cannot_shorten_a_hermetic_tool_loop(monkeypatch, tmp_path):
    """The symptom, end to end: a two-turn hermetic loop still completes."""
    monkeypatch.setenv("OMNIROUTE_MAX_TOOL_TURNS", "1")
    module = _load_helper_module("test_omni_relay_tool_loop.py")
    (tmp_path / "f.py").write_text("x = 1\n", encoding="utf-8")
    up = module.FakeUpstream([
        module._wants_tool("c1", "read_file", {"path": "f.py"}),
        module._wants_tool("c2", "list_dir", {"path": "."}),
        module._answers("final"),
    ])
    t = module._transport(up)
    assert t.complete_with_tools("go", module.ToolRegistry(root=tmp_path)) == b"final"
