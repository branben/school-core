"""Instrument-panel honesty: the record and the in-memory result must agree.

school-core-pffo: the run RECORD captured a failed phase's tool-call traffic
(14-17) while the PhaseResult returned to the caller for the SAME phase said 0.
Two artifacts of one event disagreed and nothing compared them.

school-core-fosu: the orchestrator read its counters from `self.transport`, so a
phase whose transport was constructed inside `call_model` reported 0; and the
counters were shared mutable fields on the transport, so two interleaved calls
on one instance read each other's numbers.

These tests drive a REAL `OmniRouteTransport` whose HTTP seam is stubbed
(`_open`). The counters are therefore produced by the production counting code,
not set by hand, and no network is touched.
"""
from __future__ import annotations

import json

import pytest

from src.crew.phase_orchestrator import PhaseOrchestrator
from src.crew.run_record import RunRecorder
from src.crew.tool_metrics import ToolCallMetrics
from src.tools.omni_relay import OmniRouteTransport
from src.tools.omni_relay_tools import ToolRegistry


# ---------------------------------------------------------------------------
# A stubbed upstream. The transport's own counting code is untouched.
# ---------------------------------------------------------------------------

class _Upstream:
    """Replays scripted upstream bodies, recording every request body."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.bodies = []

    def open(self, req, timeout=None):
        self.bodies.append(json.loads(bytes(req.data).decode("utf-8")))
        payload = self.responses.pop(0)

        class _Resp:
            status = 200

            def __init__(self, p):
                self._p = p

            def read(self):
                return json.dumps(self._p).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        return _Resp(payload)


def _tool_call(call_id, name, args):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


def _wants_tool(call_id, name, args):
    return {"choices": [{"message": {"content": None,
                                     "tool_calls": [_tool_call(call_id, name, args)]},
                         "finish_reason": "tool_calls"}]}


def _answers(text):
    return {"model": "test-model:free",
            "choices": [{"message": {"content": text}, "finish_reason": "stop"}]}


def _transport(upstream, **over):
    values = {"api_key": "test-key-not-real", "model": "test-model:free",
              "base_url": "http://localhost:20128"}
    values.update(over)
    t = OmniRouteTransport(**values)
    t._open = upstream.open
    return t


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "f.py").write_text("x = 1\n")
    return repo


# ---------------------------------------------------------------------------
# school-core-fosu AC-1: a transport built INSIDE call_model is still counted
# ---------------------------------------------------------------------------

def test_phase_whose_transport_was_built_below_still_records_its_tool_calls(
    tmp_path, monkeypatch
):
    """The orchestrator passed transport=None; call_model built one and served
    tools on it. The phase must still record the traffic it actually made.

    Before the fix the orchestrator read `self.transport` (None) and reported 0.
    """
    repo = _repo(tmp_path)
    up = _Upstream([
        _wants_tool("c1", "read_file", {"path": "f.py"}),
        _answers("read it"),
    ])
    t = _transport(up)
    monkeypatch.setattr(OmniRouteTransport, "from_env", staticmethod(lambda **o: t))

    recorder = RunRecorder(output_dir=tmp_path / "rr")
    orch = PhaseOrchestrator(transport=None, root=repo, bead_id="t", recorder=recorder)
    orch.start_run(bead_id="t")

    res = orch.run_phase("prime", "read the repo")

    assert res.success is True, res.error
    assert res.tool_calls_made > 0, (
        "a phase whose transport was constructed inside call_model reported "
        "0 tool calls for traffic that really happened"
    )
    recs = recorder.current.phases
    assert recs, "no phase record was written"
    assert recs[0].tool_calls == res.tool_calls_made, (
        "the PhaseResult and the run record disagree about the same phase"
    )


# ---------------------------------------------------------------------------
# school-core-pffo: a FAILED phase - one count, two artifacts
# ---------------------------------------------------------------------------

def test_failed_phase_result_and_run_record_agree_on_the_tool_call_count(tmp_path):
    """Comparator, not a presence check: on a failed phase the PhaseResult
    returned to the caller and the phase record in the run record must carry
    the SAME tool-call count.

    The failure is the real one: the transport serves tool calls until its
    turn budget is exhausted, then raises. That is the live shape (8-turn
    exhaustion). The transport counts; nothing is set by hand.
    The turn budget now consumes 9 (8 served + 1 forced-text turn),
    so we script 9 responses per attempt.
    """
    repo = _repo(tmp_path)
    # 9 tool turns: 8 served + 1 forced-text turn that exhausts the budget.
    # The script is doubled because the transport-error retry runs the phase
    # a second time.
    responses = [_wants_tool(f"c{i}", "read_file", {"path": "f.py"}) for i in range(9)] * 2
    t = _transport(_Upstream(responses), max_tool_turns=8)
    recorder = RunRecorder(output_dir=tmp_path / "rr")
    orch = PhaseOrchestrator(transport=t, root=repo, bead_id="t", recorder=recorder)
    orch.start_run(bead_id="t")

    res = orch.run_phase("prime", "read the repo")

    assert res.success is False, "the phase was expected to fail"
    failed = [p for p in recorder.current.phases if not p.success]
    assert failed, "expected at least one failed phase record"
    assert all(p.tool_calls == 8 for p in failed), (
        f"the record lost the traffic the phase made: {[p.tool_calls for p in failed]}"
    )
    assert res.tool_calls_made == failed[-1].tool_calls, (
        "the PhaseResult returned to the caller and the run record disagree "
        f"about the same failed phase: PhaseResult={res.tool_calls_made}, "
        f"record={failed[-1].tool_calls}"
    )


# ---------------------------------------------------------------------------
# school-core-fosu AC-2: two calls, one transport, no shared counts
# ---------------------------------------------------------------------------

def test_interleaved_calls_on_one_transport_do_not_share_counts(tmp_path):
    """A second, nested call runs to completion while the first call is paused
    inside its own transport read. The first call's count must survive.

    The shared fields cannot express this: the nested call resets them on
    entry, so a caller reading them afterwards sees the nested call's number.
    The per-call sink can.
    """
    repo = _repo(tmp_path)
    tools = ToolRegistry(root=repo, read_only=True)
    outer, inner = ToolCallMetrics(), ToolCallMetrics()
    holder: dict = {}

    class _Interleaving:
        def __init__(self):
            self.n_open = 0
            self.answers = [
                _wants_tool("o1", "read_file", {"path": "f.py"}),  # outer turn 1
                _wants_tool("o2", "read_file", {"path": "f.py"}),  # outer turn 2
                _answers("inner done"),                            # the nested call
                _answers("outer done"),                            # outer, final
            ]

        def open(self, req, timeout=None):
            self.n_open += 1
            payload = self.answers.pop(0)
            if self.n_open == 2:
                # The OUTER call has made one tool call and is paused here.
                holder["t"].complete_with_tools("just answer", tools, metrics=inner)

            class _Resp:
                status = 200

                def __init__(self, p):
                    self._p = p

                def read(self):
                    return json.dumps(self._p).encode("utf-8")

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            return _Resp(payload)

    t = _transport(_Interleaving())
    holder["t"] = t

    out = t.complete_with_tools("read twice", tools, metrics=outer)

    assert out == b"outer done"
    assert outer.tool_calls == 2, (
        "the outer call's own count was clobbered by another call on the same "
        f"transport (got {outer.tool_calls}, expected 2)"
    )
    assert inner.tool_calls == 0, (
        f"the nested call reported the outer call's traffic ({inner.tool_calls})"
    )


# ---------------------------------------------------------------------------
# The tri-state: "not measured" is not the same fact as "zero"
# ---------------------------------------------------------------------------

def test_metrics_recorded_flag_separates_zero_from_unmeasured():
    m = ToolCallMetrics()
    assert m.recorded is False, "a fresh sink has not been written to"
    t = _transport(_Upstream([_answers("no tools")]))
    t.complete_with_tools("just answer", ToolRegistry(root=None, read_only=True), metrics=m)
    assert m.recorded is True, "the transport must claim the sink even for 0 calls"
    assert m.tool_calls == 0
