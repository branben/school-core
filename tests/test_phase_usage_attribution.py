"""A failed phase must report THIS attempt's usage, not the previous phase's.

greptile P2 on PR #212, `src/crew/phase_orchestrator.py:171`: the failure path
read

    usage = getattr(metrics, "usage", None) or self.transport.last_usage or {}

and `last_usage` is written by the transport on every exchange, so on a REUSED
transport it still holds the previous phase's counts. A phase that failed
before the upstream answered left `metrics.usage` empty, so the fallback
re-reported traffic that had already been counted once -- inflating the run's
totals in the record whose whole job is to say what the run cost.

Hermetic: the model seam is monkeypatched and the transport is a stub carrying
the same attributes the real OmniRouteTransport exposes.
"""
from __future__ import annotations

import src.crew.executor as executor
from src.crew.phase_orchestrator import PhaseOrchestrator
from src.crew.run_record import RunRecorder

_STALE_USAGE = {"prompt_tokens": 4321, "completion_tokens": 765}


class _StubTransport:
    """Stands in for OmniRouteTransport: same attributes, plus `last_usage`."""

    def __init__(self, *, last_usage=None) -> None:
        self.model = "stub/model"
        self.last_tool_calls_made = 0
        self.last_read_tools_used = False
        self.last_usage = last_usage


def _dying_call_model():
    """A model seam whose upstream never answers, so nothing writes usage."""

    def _call(agent_name, prompt, **kwargs):
        # Deliberately NOT a "transport"/"timeout"/"502" string: run_phase
        # retries once on those, which would record a second phase and make
        # the assertion below ambiguous.
        raise RuntimeError("upstream closed the connection before answering")

    return _call


def test_failed_phase_reports_its_own_usage_not_the_previous_phases(
        tmp_path, monkeypatch):
    transport = _StubTransport(last_usage=dict(_STALE_USAGE))
    recorder = RunRecorder(output_dir=tmp_path / "rr")
    monkeypatch.setattr(executor, "call_model", _dying_call_model())
    orch = PhaseOrchestrator(
        transport=transport, root=tmp_path, bead_id="t", recorder=recorder)
    orch.start_run(bead_id="t")

    res = orch.run_phase("implement", "do the thing", estimated_tokens=1000)

    assert res.success is False
    assert len(recorder.current.phases) == 1
    rec = recorder.current.phases[0]
    assert rec.tokens_in == 1000, (
        f"the failed phase recorded tokens_in={rec.tokens_in}, which is the "
        f"PREVIOUS phase's usage ({_STALE_USAGE['prompt_tokens']}) reported "
        f"again -- this attempt produced no usage at all")
    assert rec.tokens_out == 0, (
        f"the failed phase recorded tokens_out={rec.tokens_out} from the "
        f"previous phase's usage; this attempt produced no usage at all")
