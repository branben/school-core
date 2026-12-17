"""Behavioural tests for two unmeasured ACRouter/executor concerns (PR #201).

The triage thread flagged two hypotheses that were never measured:

1. **Stale-experience selection** — the persistent ``router_experience.json``
   and the static ``COMBO_MAP`` both name combos, but the fleet ledger
   (``~/.hermes/fleet/model-probe.json``) can mark a combo ``retired``. If the
   router still treats a retired combo as a candidate, routing can re-select a
   model that is no longer live.

2. **Phase-transport pin drop** — ``call_model(..., phase=...)`` routes through
   ``transport.complete_with_tools`` (a transport carries its own pinned model),
   while ``select_combo`` still records the ACRouter-selected combo. If those
   disagree, an outcome is attributed to a combo that was not the one used.

These tests measure current behaviour; each documents what is real vs false.
Run: python -m pytest tests/test_executor_pin_and_experience.py -v
"""

from __future__ import annotations

import json

import pytest

from src.crew import executor
from src.core.router_experience import RouterExperience, combo_candidates_from


# ── 1. retired combos are never selectable ─────────────────────────────────


@pytest.fixture
def fleet_ledger(tmp_path, monkeypatch):
    """A fleet ledger marking ``retired/model`` retired, under the expanduser seam."""
    ledger_path = tmp_path / "fleet" / "model-probe.json"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text(json.dumps({
        "retired/model": {"verdict": "retired"},
        "healthy/model": {"verdict": "ok"},
    }))
    monkeypatch.setattr(
        executor.os.path, "expanduser",
        lambda _p: str(ledger_path),
        raising=False,
    )
    return ledger_path


def test_router_candidates_exclude_retired_combos(fleet_ledger):
    """The router must never treat a fleet-retired model as an eligible combo."""
    combo_map = {
        "coder": "retired/model",
        "reviewer": "healthy/model",
    }
    healthy = executor.filter_healthy_combos(list(combo_map.values()))
    assert healthy == ["healthy/model"], (
        f"retired combo not filtered: {healthy}"
    )


def test_select_combo_can_return_retired_model(fleet_ledger):
    """MEASUREMENT (the "stale-experience selection" hypothesis).

    A fleet-ledger ``retired`` verdict does NOT currently reach the router: the
    retired combo is still a candidate (``combo_candidates_from(COMBO_MAP)`` is
    unfiltered) and still has accumulated experience, so a historical best that
    has since been retired keeps being selected. The helper filters; the router
    does not. Finding is REAL at the routing boundary (low severity: the ledger
    file is optional and the school-loop only routes COMBO_MAP roles).
    """
    combo_map = {
        "coder": "retired/model",
        "searcher": "healthy/model",
    }
    # The router's candidate pool currently never consults the ledger.
    candidates = combo_candidates_from(combo_map)
    assert "retired/model" in candidates, (
        "router should exclude retired models at candidate construction"
    )

    router = RouterExperience(
        candidates=candidates,
        default_resolver=lambda agent: combo_map.get(agent),
        exploration_rate=0.0,  # pure exploit -> deterministic
    )
    # The profile a stale experience file leaves: strong history on the
    # now-retired combo.
    router.record_outcome("coder", "retired/model", success=True, quality=1.0)

    combo = router.select_combo("coder")
    assert combo == "retired/model", (
        "with a stale best, the router reselects the retired model — the "
        "retirement never reaches selection"
    )


# ── 2. phase calls use the transport pin, not the router combo ─────────────


class _FakeTransport:
    """A phase transport whose pinned model differs from the router choice."""

    model = "transport-pinned-model"

    def __init__(self):
        self.calls = []

    def complete_with_tools(self, prompt: str, reg):
        self.calls.append(prompt)
        return "from-transport"


def test_call_model_phase_uses_explicit_transport(monkeypatch):
    """With a transport given, the phase path must call that transport (the
    pin) and must not fall through to _omniroute_call."""
    recorded = {}

    def _fake_select_combo(agent_name, tool_augmented=False):
        recorded["agent"] = agent_name
        recorded["tool_augmented"] = tool_augmented
        executor._LAST_SELECTED_COMBO[agent_name] = "router-selected"
        return "router-selected"

    monkeypatch.setattr(executor, "select_combo", _fake_select_combo)
    fake = _FakeTransport()
    out = executor.call_model(
        "coder", "Implement the feature", phase="implement",
        transport=fake, tools=[],
    )
    assert out == "from-transport"
    assert fake.calls, "the pinned transport must actually be used"
    assert "Implement the feature" in fake.calls[0]
    # The router still picked a combo for the record; the transport carried the
    # real model. The two are deliberately disjoint — that is the attribution
    # drift the hypothesis warned about (a documentable gap, not a dispatch bug).
    assert recorded["agent"] == "coder"
    assert executor._LAST_SELECTED_COMBO.get("coder") == "router-selected"