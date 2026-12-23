"""A rescued success must be MARKED as rescued (school-core-smt3).

The tool loop now asks ONE more time with no tools advertised, after the tool
budget is spent. A model that answers in text there has produced a real
answer - but it was RESCUED, not earned. Both student-reviewer and phymora
flagged, independently, that recording it as a plain success hides the
failure underneath: the census would read it as an ordinary success and the
crew would never learn that the free route needed rescuing.

So the phase record carries `budget_fallback`. This test drives a REAL
`OmniRouteTransport` whose HTTP seam is stubbed (`_open`), so the counts and
the flag are produced by the production code, not set by hand. No network.
"""
from __future__ import annotations

import json

from src.crew.phase_orchestrator import PhaseOrchestrator
from src.crew.run_record import RunRecorder
from src.tools.omni_relay import OmniRouteTransport
from src.tools.omni_relay_tools import ToolRegistry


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
    (repo / "f.py").write_text("print('hello')\n", encoding="utf-8")
    return repo


def test_budget_fallback_answer_is_recorded_as_rescued(tmp_path):
    """The answer that only exists because the tools were withdrawn is marked."""
    repo = _repo(tmp_path)
    # 8 tool turns spend the budget (max_tool_turns=8). The 9th request
    # carries NO tools and the model answers in text.
    up = _Upstream([_wants_tool(f"c{i}", "read_file", {"path": "f.py"})
                    for i in range(8)] + [_answers("here is the summary")])
    t = _transport(up, max_tool_turns=8)
    recorder = RunRecorder(output_dir=tmp_path / "rr")
    orch = PhaseOrchestrator(transport=t, root=repo, bead_id="t",
                             recorder=recorder)
    orch.start_run(bead_id="t")

    res = orch.run_phase("prime", "read the repo")

    assert res.success is True, (
        "the forced-text turn should still produce an answer: "
        f"{res.error!r}")
    phases = recorder.current.phases
    assert phases, "expected a phase record"
    assert phases[-1].budget_fallback is True, (
        "a rescued success was recorded as a plain success: "
        f"{phases[-1].to_dict()}")

    # The mechanism itself: the last request advertised NO tools, the ones
    # before it did. If this fails, the flag is marking the wrong thing.
    assert len(up.bodies) == 9, f"expected 9 requests, got {len(up.bodies)}"
    assert "tools" in up.bodies[0], "the first turn must offer tools"
    assert "tools" not in up.bodies[-1], (
        "the forced-text turn still advertised tools: "
        f"{up.bodies[-1].get('tools')}")


def test_earned_success_is_not_marked_as_rescued(tmp_path):
    """An answer the model gave on its own turn is NOT a fallback."""
    repo = _repo(tmp_path)
    up = _Upstream([_wants_tool("c1", "read_file", {"path": "f.py"}),
                    _answers("the file says hello")])
    t = _transport(up, max_tool_turns=8)
    recorder = RunRecorder(output_dir=tmp_path / "rr")
    orch = PhaseOrchestrator(transport=t, root=repo, bead_id="t",
                             recorder=recorder)
    orch.start_run(bead_id="t")

    res = orch.run_phase("prime", "read the repo")

    assert res.success is True
    phases = recorder.current.phases
    assert phases[-1].budget_fallback is False, (
        "an earned success was marked as rescued: "
        f"{phases[-1].to_dict()}")


def test_failed_phase_is_not_marked_as_rescued(tmp_path):
    """A phase that failed outright is not a fallback - it is a failure."""
    repo = _repo(tmp_path)
    # 8 tool turns spend the budget; the 9th turn asks for a tool again, so
    # the loop raises and the phase fails.
    up = _Upstream([_wants_tool(f"c{i}", "read_file", {"path": "f.py"})
                    for i in range(9)])
    t = _transport(up, max_tool_turns=8)
    recorder = RunRecorder(output_dir=tmp_path / "rr")
    orch = PhaseOrchestrator(transport=t, root=repo, bead_id="t",
                             recorder=recorder)
    orch.start_run(bead_id="t")

    res = orch.run_phase("prime", "read the repo")

    assert res.success is False
    failed = [p for p in recorder.current.phases if not p.success]
    assert failed, "expected a failed phase record"
    assert failed[-1].budget_fallback is False
    # And the failure still says WHICH model failed - the gap that made the
    # first investigation circular.
    assert failed[-1].model_used == "test-model:free", (
        "the failed phase does not name the model: "
        f"{failed[-1].to_dict()}")
