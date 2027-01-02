"""The read-before-implement rule, enforced by CODE (school-core-1vlj).

The rule is a sentence to the model at `src/crew/phase_prompts.py:110-111`:
"You MUST use at least one read_file or search call before implementing. If
you don't read the code first, your implementation will be rejected."

Until now nothing checked it. `read_tools_used` was recorded and read by
nobody that could reject anything, so a phase could skip inspection entirely
and the run would not notice.

These tests pin the CODE that decides it. The input is the tool-call
sequence, so every test drives it directly -- no model, no gateway, no
network (AC-3).

The two halves:
- the PREDICATE: a pure function over (tools_used, tool_outcomes, tool_paths).
- the GATE: the orchestrator turning a violation into a visible rejection
  (AC-1: rejected by code, visible in the phase result AND the run record).

`tool_paths` was added by school-core-vkwt. Before it, the predicate could
only ask "did it read ANYTHING" -- the strong rule the prompt actually states
("don't use apply_patch without first reading the TARGET FILE",
`phase_prompts.py:107`) was not checkable. The path-scoped cases live in
`tests/test_read_before_write_paths.py`; this file pins the order and outcome
semantics, which are unchanged by it.
"""
from __future__ import annotations

import src.crew.executor as executor
from src.crew.phase_orchestrator import PhaseOrchestrator
from src.crew.phase_prompts import _PHASE_TOOLS
from src.crew.read_before_write import (
    READ_TOOLS,
    WRITE_TOOLS,
    violation,
)
from src.crew.run_record import RunRecorder

#: A path both the read and the write in these tests refer to, so the cases
#: below isolate ORDER and OUTCOME. Path-scoping is tested separately.
F = "src/crew/thing.py"


# --- the predicate ----------------------------------------------------------


def test_a_write_with_no_prior_read_is_a_violation():
    """The rule's plainest case: the model reached for the pen first."""
    assert violation(["apply_patch"], ["ok"], [[F]]) is not None


def test_a_read_before_a_write_is_not_a_violation():
    """The other direction. A check that only ever fires is as useless as one
    that never does (AC-4)."""
    assert violation(["read_file", "apply_patch"], ["ok", "ok"], [[F], [F]]) is None


def test_a_write_before_a_read_is_a_violation():
    """Order is the whole rule. A read AFTER the write does not help."""
    assert violation(["apply_patch", "read_file"], ["ok", "ok"], [[F], [F]]) is not None


def test_a_refused_read_does_not_count_as_inspection():
    """The model reached for a read AND a write, so the boolean said a read
    happened. But the read was REFUSED, so nothing was inspected. A gate that
    reads only `read_tools_used` passes this phase -- exactly the violation it
    exists to catch."""
    assert violation(["read_file", "apply_patch"], ["error", "ok"], [[F], [F]]) is not None


def test_a_served_read_does_count_as_inspection():
    """The mirror of the refusal case."""
    assert violation(["read_file", "apply_patch"], ["ok", "ok"], [[F], [F]]) is None


def test_a_refused_write_still_counts_as_reaching_for_the_pen():
    """What the rule asks is "did it inspect BEFORE it reached for the pen",
    which is about the model's behaviour, not whether the write landed. A
    registry refusal is still a write attempt."""
    assert violation(["apply_patch"], ["error"], [[F]]) is not None


def test_no_tool_calls_is_not_a_violation():
    """Nothing was written, so nothing was violated."""
    assert violation([], [], []) is None


def test_a_missing_outcome_does_not_certify_a_read():
    """No recorded outcome means the read is not CERTIFIED to have succeeded.
    Certifying it anyway would be trusting the absence of evidence."""
    assert violation(["read_file", "apply_patch"], [], [[F], [F]]) is not None


def test_a_truncated_outcome_list_does_not_hide_a_later_write():
    """The zip() trap.

    `zip(["read_file", "apply_patch"], ["error"])` yields ONE pair. A
    predicate built on zip sees the refused read, never reaches the write, and
    reports no violation -- the exact fail-open this gate exists to close. The
    predicate indexes instead of zipping, so a short outcome list cannot move
    the write out of view.
    """
    assert violation(["read_file", "apply_patch"], ["error"], [[F], [F]]) is not None


def test_a_truncated_path_list_does_not_hide_a_later_write():
    """The same trap on the NEW list.

    `tool_paths` is the third parallel list, so it is a third chance to build
    a zip. A short path list must not shift a write out of view any more than
    a short outcome list may.
    """
    assert violation(["read_file", "apply_patch"], ["ok", "ok"], [[F]]) is not None


def test_the_reason_names_the_tool_and_the_position():
    """The reason is what a human reads in the run record. It has to say
    WHICH tool and WHERE, or it is a shrug."""
    reason = violation(["apply_patch", "apply_patch"], ["ok", "ok"], [[F], [F]])
    assert reason is not None
    assert "apply_patch" in reason
    assert "1" in reason  # the first call, 1-indexed for a human


def test_the_gate_knows_every_write_tool_any_phase_advertises():
    """A write tool the gate does not recognise is a write the gate cannot
    catch -- it fails OPEN on exactly the tool it was written for.

    Derived from the phase registry, so a phase that gains a write tool
    breaks this test instead of silently escaping the gate.
    """
    advertised_writes: set[str] = set()
    for tools in _PHASE_TOOLS.values():
        advertised_writes |= (set(tools) - READ_TOOLS)
    assert advertised_writes, "no phase advertises a write tool -- is the registry empty?"
    assert advertised_writes <= WRITE_TOOLS, (
        f"the gate does not know these write tools: {advertised_writes - WRITE_TOOLS}"
    )


# --- the gate: the orchestrator rejects, visibly ----------------------------


class _StubTransport:
    """Stands in for OmniRouteTransport: same counter attributes."""

    def __init__(self, *, tool_calls: int = 0, read_tools: bool = False,
                 tools_used: list[str] | None = None,
                 tool_outcomes: list[str] | None = None,
                 tool_paths: list[list[str]] | None = None) -> None:
        self.model = "stub/model"
        self.last_tool_calls_made = tool_calls
        self.last_read_tools_used = read_tools
        self.last_tools_used = list(tools_used or [])
        self.last_tool_outcomes = list(tool_outcomes or [])
        self.last_tool_paths = [list(p) for p in (tool_paths or [])]


def _seam_making(*, tools_used: list[str], tool_outcomes: list[str],
                 tool_paths: list[list[str]]):
    """A model seam that simulates `complete_with_tools` traffic."""

    def _call(agent_name, prompt, *, transport=None, **kwargs):
        if transport is not None:
            transport.last_tool_calls_made = len(tools_used)
            transport.last_read_tools_used = any(
                n in READ_TOOLS for n in tools_used)
            transport.last_tools_used = list(tools_used)
            transport.last_tool_outcomes = list(tool_outcomes)
            transport.last_tool_paths = [list(p) for p in tool_paths]
        return "Applied the change. " + "x" * 40

    return _call


def _run_implement(tmp_path, monkeypatch, *, tools_used, tool_outcomes,
                   tool_paths):
    transport = _StubTransport(
        tool_calls=len(tools_used),
        read_tools=any(n in READ_TOOLS for n in tools_used),
        tools_used=tools_used,
        tool_outcomes=tool_outcomes,
        tool_paths=tool_paths,
    )
    monkeypatch.setattr(
        executor, "call_model",
        _seam_making(tools_used=tools_used, tool_outcomes=tool_outcomes,
                     tool_paths=tool_paths),
    )
    recorder = RunRecorder(output_dir=tmp_path / "rr")
    orch = PhaseOrchestrator(
        transport=transport, root=tmp_path, bead_id="t", recorder=recorder)
    orch.start_run(bead_id="t")
    result = orch.run_phase("implement", "do the thing")
    return result, recorder


def test_an_implement_phase_that_patched_without_reading_is_rejected(
        tmp_path, monkeypatch):
    """AC-1: rejected by CODE, not by prompt."""
    result, recorder = _run_implement(
        tmp_path, monkeypatch,
        tools_used=["apply_patch"], tool_outcomes=["ok"], tool_paths=[[F]])

    assert result.success is False
    assert result.error, "a rejection with no reason is invisible"
    assert "apply_patch" in result.error


def test_the_rejection_is_visible_in_the_run_record(tmp_path, monkeypatch):
    """AC-1: visible in the phase result AND the run record."""
    _result, recorder = _run_implement(
        tmp_path, monkeypatch,
        tools_used=["apply_patch"], tool_outcomes=["ok"], tool_paths=[[F]])

    assert recorder.current is not None
    phase = recorder.current.phases[-1]
    assert phase.success is False
    assert phase.failure_reason, "the record must say why the phase failed"
    assert "apply_patch" in phase.failure_reason
    # And the evidence of the violation is kept with it.
    assert phase.tools_used == ["apply_patch"]


def test_an_implement_phase_that_read_before_patching_is_not_rejected(
        tmp_path, monkeypatch):
    """AC-4, the other direction. A check that only ever fires is as useless
    as one that never does."""
    result, recorder = _run_implement(
        tmp_path, monkeypatch,
        tools_used=["read_file", "apply_patch"], tool_outcomes=["ok", "ok"],
        tool_paths=[[F], [F]])

    assert result.success is True
    assert recorder.current is not None
    assert recorder.current.phases[-1].success is True


def test_a_phase_that_only_reads_is_not_rejected(tmp_path, monkeypatch):
    """No write, no rule."""
    result, _recorder = _run_implement(
        tmp_path, monkeypatch,
        tools_used=["read_file"], tool_outcomes=["ok"], tool_paths=[[F]])

    assert result.success is True
