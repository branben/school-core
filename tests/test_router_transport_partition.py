"""A role must never be routed to a combo of a different transport.

Measured 2026-12-30 (school-core-txcb): ``select_combo`` explored from the
GLOBAL candidate pool, so a role whose COMBO_MAP value is a chat route could be
handed ``a2a/antigravity`` -- 27/3000 draws (~0.9%).

That combo does not select a *model*; it selects the A2A protocol transport
(``executor.call_model`` branches on ``combo.startswith("a2a/")``), which is a
different call shape: JSON-RPC ``message/send`` returning task artifacts, not a
chat completion. A mismatch therefore fails for reasons that have nothing to do
with the model.

Both directions of the mismatch are wrong, so both are pinned here:

  * a chat role must never be served an ``a2a/`` combo, and
  * an a2a role must never be served a chat combo.

These are behavioural tests against the public API: on the pre-fix code they
fail by ASSERTION, not by ImportError or a missing-argument TypeError.
"""

from __future__ import annotations

import random

import pytest

from src.crew import executor


@pytest.fixture
def router(monkeypatch, tmp_path):
    """A router singleton that is in-memory only and never reads operator state."""
    monkeypatch.setattr(executor, "_ROUTER", None)
    monkeypatch.setattr(executor, "_ROUTER_PATH", str(tmp_path / "exp.json"))
    monkeypatch.setattr(executor, "_LAST_SELECTED_COMBO", {})
    yield executor
    monkeypatch.setattr(executor, "_ROUTER", None)


def _force_explore(monkeypatch, pick):
    """Force the explore branch and choose deterministically from the pool."""
    monkeypatch.setattr(random, "random", lambda: 0.0)  # < exploration_rate
    monkeypatch.setattr(random, "choice", lambda seq: pick(seq))


def _seed(role):
    """Give *role* a recorded outcome so its context is not cold."""
    executor._get_router().record_outcome(
        role, executor.COMBO_MAP[role], success=True, quality=1.0
    )


def test_chat_role_is_never_routed_to_an_a2a_combo(router, monkeypatch):
    """Worst case: the draw takes the LAST candidate in the pool."""
    _force_explore(monkeypatch, lambda seq: seq[-1])
    _seed("coder")

    got = executor.select_combo("coder")

    assert not got.startswith("a2a/"), (
        f"a chat role was routed to the a2a transport: {got!r}"
    )


def test_a2a_role_is_never_routed_to_a_chat_combo(router, monkeypatch):
    """Worst case: the draw takes the FIRST candidate in the pool."""
    _force_explore(monkeypatch, lambda seq: seq[0])
    _seed("openhands")

    got = executor.select_combo("openhands")

    assert got.startswith("a2a/"), (
        f"an a2a role was routed to a chat transport: {got!r}"
    )


def test_every_chat_role_survives_an_exhaustive_draw(router, monkeypatch):
    """For every chat role, no position in the pool may yield an a2a combo."""
    chat_roles = [
        role for role, combo in executor.COMBO_MAP.items()
        if not combo.startswith("a2a/")
    ]
    assert chat_roles, "no chat roles in COMBO_MAP -- this test would be vacuous"

    for role in chat_roles:
        _seed(role)
        for i in range(40):
            _force_explore(monkeypatch, lambda seq, i=i: seq[i % len(seq)])
            got = executor.select_combo(role)
            assert not got.startswith("a2a/"), (
                f"{role} was routed to the a2a transport at draw {i}: {got!r}"
            )


def test_recording_an_ineligible_combo_cannot_earn_value(router):
    """A combo of the wrong transport must not accumulate value for a context."""
    r = executor._get_router()
    r.record_outcome("coder", "a2a/antigravity", success=True, quality=1.0)

    served = {row["combo"] for row in r.summary("coder")}

    assert "a2a/antigravity" not in served, (
        "an ineligible combo earned routing value for a chat role"
    )


def test_router_is_wired_with_a_transport_partition(router):
    """Guard: production wiring must pass the classifier, or the pool is global."""
    assert executor._get_router().transport_of is not None, (
        "the executor built a router with no transport partition -- the "
        "candidate pool is global again (school-core-txcb)"
    )
