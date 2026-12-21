"""The per-phase tool-call metric must reflect the traffic the phase actually
made.

`PhaseResult.tool_calls_made` and `PhaseRecord.tool_calls` were permanently 0:
`_phase_fn` built the PhaseResult and the recorder entry without ever reading
the transport's counter, so a run record understated its own traffic.

These are hermetic (no network): the model seam is monkeypatched, and the
transport is a stub carrying the same attributes the real
OmniRouteTransport exposes.
"""
from __future__ import annotations

import src.crew.executor as executor
from src.crew.phase_orchestrator import PhaseOrchestrator
from src.crew.run_record import RunRecorder


class _StubTransport:
    """Stands in for OmniRouteTransport: same counter attributes."""

    def __init__(self, *, tool_calls: int = 0, read_tools: bool = False) -> None:
        self.model = "stub/model"
        self.last_tool_calls_made = tool_calls
        self.last_read_tools_used = read_tools


def _fake_call_model_making(*, tool_calls: int, read_tools: bool):
    """A model seam that simulates `complete_with_tools` traffic."""

    def _call(agent_name, prompt, *, transport=None, **kwargs):
        if transport is not None:
            transport.last_tool_calls_made = tool_calls
            transport.last_read_tools_used = read_tools
        return "Applied the change. " + "x" * 40

    return _call


def _fake_call_model_using_no_tools():
    """A model seam that never touches the counter (A2A / plain path)."""

    def _call(agent_name, prompt, **kwargs):
        return "Answered without tools. " + "y" * 40

    return _call


def test_phase_result_carries_tool_calls_made(tmp_path, monkeypatch):
    transport = _StubTransport()
    monkeypatch.setattr(
        executor, "call_model", _fake_call_model_making(tool_calls=3, read_tools=True)
    )
    orch = PhaseOrchestrator(transport=transport, root=tmp_path, bead_id="t")

    res = orch.run_phase("implement", "do the thing")

    assert res.success is True
    assert res.tool_calls_made == 3


def test_run_record_carries_tool_calls(tmp_path, monkeypatch):
    transport = _StubTransport()
    monkeypatch.setattr(
        executor, "call_model", _fake_call_model_making(tool_calls=5, read_tools=True)
    )
    recorder = RunRecorder(output_dir=tmp_path / "rr")
    orch = PhaseOrchestrator(transport=transport, root=tmp_path, bead_id="t", recorder=recorder)
    orch.start_run(bead_id="t")

    orch.run_phase("implement", "do the thing")

    assert recorder.current is not None
    assert len(recorder.current.phases) == 1
    assert recorder.current.phases[0].tool_calls == 5
    assert recorder.current.phases[0].read_tools_used is True


def test_a_phase_that_makes_no_tool_calls_reports_zero_not_a_stale_count(tmp_path, monkeypatch):
    """Guard against the fix introducing a stale-value bug.

    If a phase routes down a path that never calls complete_with_tools (e.g.
    A2A), the counter still holds the PREVIOUS phase's value. The phase must
    report 0, not inherit the prior count.
    """
    transport = _StubTransport(tool_calls=7, read_tools=True)  # stale prior value
    monkeypatch.setattr(executor, "call_model", _fake_call_model_using_no_tools())
    orch = PhaseOrchestrator(transport=transport, root=tmp_path, bead_id="t")

    res = orch.run_phase("prime", "read the repo")

    assert res.success is True
    assert res.tool_calls_made == 0


def test_no_transport_reports_zero(tmp_path, monkeypatch):
    monkeypatch.setattr(
        executor, "call_model", _fake_call_model_making(tool_calls=4, read_tools=True)
    )
    orch = PhaseOrchestrator(transport=None, root=tmp_path, bead_id="t")

    res = orch.run_phase("implement", "do the thing")

    assert res.success is True
    assert res.tool_calls_made == 0
