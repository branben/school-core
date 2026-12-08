"""Wiring tests for ``_execute_student_model``.

Regression guards for the three defects in the efficiency layer (PR #189):

1. Retry was NOT wired: the call used ``RetryLoop.run_phase`` (single attempt,
   returns a failed PhaseResult) instead of ``run_with_retry`` (loops). A
   transient transport failure surfaced as one attempt then a hard error.
2. Budget was NOT enforced: a fresh ``BudgetEnvelope`` per call with
   ``charge()`` wrapped in ``try/except: pass``, so overrun was silently
   ignored and could never accumulate across calls in a run.
3. The ``implement`` phase was HARDCODED for every role: the implement system
   prompt was injected (by this function *and* again by ``call_model``) and
   ``call_model`` was told ``phase="implement"``, which selects the write
   toolset and ``read_only=False`` -- so a searcher/reviewer got the
   "apply a code change" path they must not have.
"""

from __future__ import annotations

import pytest

from src.core.director import _execute_student_model


# ── helpers ────────────────────────────────────────────────────────────────


def _phase_recorder(records, output="ok"):
    """Stub that records the kwargs it receives and returns ``output``.
    Accepts the phase-related kwargs, like the real call_model does."""

    def stub(role, prompt, system_prompt=None, timeout=None, phase=None, root=None):
        records.append(
            {
                "role": role,
                "phase": phase,
                "system_prompt": system_prompt,
                "timeout": timeout,
                "root": root,
            }
        )
        return output

    return stub


def _no_phase_stub(records, output="ok"):
    """Stub that does NOT accept a ``phase`` kwarg (simulates a test stub)."""

    def stub(role, prompt, system_prompt=None):
        records.append({"system_prompt": system_prompt})
        return output

    return stub


# ── 1. retry is actually wired ─────────────────────────────────────────────


def test_retry_retries_transient_failure_then_succeeds():
    calls = {"n": 0}

    def stub(role, prompt, system_prompt=None, timeout=None, phase=None, root=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("transient transport failure")
        return "success-output"

    out = _execute_student_model("coder", "do it", call_model_fn=stub)
    assert out == "success-output"
    assert calls["n"] == 2  # first attempt failed, second (retried) succeeded


def test_retry_gives_up_after_max_attempts():
    calls = {"n": 0}

    def stub(role, prompt, system_prompt=None, timeout=None, phase=None, root=None):
        calls["n"] += 1
        raise ConnectionError("always fails")

    with pytest.raises(RuntimeError):
        _execute_student_model("coder", "do it", call_model_fn=stub)
    # max_retries=2 -> up to 2 attempts, not 1 and not unbounded.
    assert calls["n"] == 2


# ── 2. phase follows the role, no double injection ─────────────────────────


@pytest.mark.parametrize(
    "role,expected",
    [
        ("searcher", "prime"),
        ("reviewer", "review"),
        ("coder", "implement"),
        ("executor", "implement"),
    ],
)
def test_phase_follows_role(role, expected):
    records = []
    _execute_student_model(role, "p", call_model_fn=_phase_recorder(records))
    assert records[-1]["phase"] == expected


def test_no_duplicate_phase_prompt_when_call_model_handles_phase():
    records = []
    _execute_student_model(
        "searcher",
        "p",
        system_prompt="ORIGINAL",
        call_model_fn=_phase_recorder(records),
    )
    # call_model owns phase wiring (it injects the prompt + tool subset), so
    # this function must not prepend a phase prompt itself.
    assert records[-1]["system_prompt"] == "ORIGINAL"


# ── 3. budget is enforced (not swallowed) and shared ───────────────────────


def test_budget_exhaustion_raises_instead_of_being_swallowed():
    from src.crew.budget_envelope import BudgetEnvelope, BudgetExhausted

    budget = BudgetEnvelope(total_budget=100)

    def stub(role, prompt, system_prompt=None, timeout=None, phase=None, root=None):
        return "x" * 1000  # ~250 tokens > total_budget=100

    with pytest.raises(BudgetExhausted):
        _execute_student_model("coder", "p", call_model_fn=stub, budget=budget)


def test_budget_accumulates_across_calls():
    from src.crew.budget_envelope import BudgetEnvelope

    budget = BudgetEnvelope()

    def stub(role, prompt, system_prompt=None, timeout=None, phase=None, root=None):
        return "x" * 400  # ~100 tokens

    _execute_student_model("coder", "p1", call_model_fn=stub, budget=budget)
    _execute_student_model("coder", "p2", call_model_fn=stub, budget=budget)
    # 100 + 100, not reset to 100 each call (would be the fresh-per-call bug).
    assert budget.total_used == 200


# ── 4. fallback: inject the phase prompt when the callable can't take phase ─


def test_fallback_injects_resolved_phase_prompt_without_phase_kwarg():
    from src.crew.phase_prompts import get_phase_prompt

    records = []
    _execute_student_model(
        "searcher",
        "p",
        system_prompt="ORIG",
        call_model_fn=_no_phase_stub(records),
    )
    expected = get_phase_prompt("prime") + "\n\nORIG"
    assert records[-1]["system_prompt"] == expected