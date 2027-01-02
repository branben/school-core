"""The per-phase tool-call metric must reflect the traffic the phase actually
made.

`PhaseResult.tool_calls_made` and `PhaseRecord.tool_calls` were permanently 0:
`_phase_fn` built the PhaseResult and the recorder entry without ever reading
the transport's counter, so a run record understated its own traffic.

These are hermetic (no network): the model seam is monkeypatched, and the
transport is a stub carrying the same attributes the real
OmniRouteTransport exposes.

`tools_used` is the ORDERED companion to the two counts: a boolean can say a
read tool was used but not that it was used BEFORE a write, and order is the
question "did it inspect before it acted" asks (school-core-1vlj).
"""
from __future__ import annotations

import src.crew.executor as executor
from src.crew.phase_orchestrator import PhaseOrchestrator
from src.crew.run_record import RunRecorder


#: What each tool targeted, so a fixture that names tools also names what
#: they touched. `search` names no path -- its arguments have none -- and the
#: read and the write deliberately share ONE file, which is exactly what lets
#: a read certify the write that follows it (school-core-vkwt).
_PATH_FOR_TOOL = {
    "read_file": ["src/app.py"],
    "list_dir": ["src"],
    "search": [],
    "apply_patch": ["src/app.py"],
}


def _resolve_paths(explicit, tools_used):
    """Per-call targets, defaulted from the tool names when not supplied.

    A fixture that sets `tools_used` but no paths would leave the gate with a
    sequence it cannot resolve a target for, which fails CLOSED -- the phase
    is rejected for a reason the fixture never intended to create.
    """
    if explicit is not None:
        return [list(p) for p in explicit]
    return [list(_PATH_FOR_TOOL.get(t, [])) for t in (tools_used or [])]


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
        self.last_tool_paths = _resolve_paths(tool_paths, tools_used)


def _fake_call_model_making(*, tool_calls: int, read_tools: bool,
                            tools_used: list[str] | None = None,
                            tool_outcomes: list[str] | None = None,
                            tool_paths: list[list[str]] | None = None):
    """A model seam that simulates `complete_with_tools` traffic."""

    def _call(agent_name, prompt, *, transport=None, **kwargs):
        if transport is not None:
            transport.last_tool_calls_made = tool_calls
            transport.last_read_tools_used = read_tools
            transport.last_tools_used = list(tools_used or [])
            transport.last_tool_outcomes = list(tool_outcomes or [])
            transport.last_tool_paths = _resolve_paths(tool_paths, tools_used)
        return "Applied the change. " + "x" * 40

    return _call


def _fake_call_model_using_no_tools():
    """A model seam that never touches the counter (A2A / plain path)."""

    def _call(agent_name, prompt, **kwargs):
        return "Answered without tools. " + "y" * 40

    return _call


def _fake_call_model_filling_the_sink(*, tool_calls: int, read_tools: bool,
                                      tools_used: list[str] | None = None,
                                      tool_outcomes: list[str] | None = None,
                                      tool_paths: list[list[str]] | None = None):
    """A seam that claims and fills the SINK, the way a real transport does.

    A real `complete_with_tools` claims the sink on entry, which is what
    makes `metrics.recorded` True and the sink authoritative. The other
    seams here only set the transport's legacy attributes, so without this
    one the sink branch of `_phase_tool_metrics` is never executed.
    """

    def _call(agent_name, prompt, *, transport=None, metrics=None, **kwargs):
        if metrics is not None:
            metrics.recorded = True
            metrics.tool_calls = tool_calls
            metrics.read_tools_used = read_tools
            metrics.tools_used = list(tools_used or [])
            metrics.tool_outcomes = list(tool_outcomes or [])
            metrics.tool_paths = _resolve_paths(tool_paths, tools_used)
        return "Applied the change. " + "x" * 40

    return _call


def _fake_call_model_raising_after_traffic(*, tool_calls: int, read_tools: bool,
                                           tools_used: list[str] | None = None,
                                           tool_outcomes: list[str] | None = None,
                                           tool_paths: list[list[str]] | None = None):
    """A seam that serves traffic and then fails, like a mid-stream 500."""

    def _call(agent_name, prompt, *, transport=None, metrics=None, **kwargs):
        if transport is not None:
            transport.last_tool_calls_made = tool_calls
            transport.last_read_tools_used = read_tools
            transport.last_tools_used = list(tools_used or [])
            transport.last_tool_outcomes = list(tool_outcomes or [])
            transport.last_tool_paths = _resolve_paths(tool_paths, tools_used)
        raise ValueError("the model returned unusable output")

    return _call


def test_the_sink_is_the_authoritative_reader_not_the_transport(tmp_path, monkeypatch):
    """`_phase_tool_metrics` documents the sink as the source that wins once a
    transport has written to it, with the transport's attributes as the
    back-compat fallback. Nothing pinned that: every other test here writes
    only the attributes, so the sink branch could be scrambled or emptied with
    the suite still green.
    """
    transport = _StubTransport(
        tool_calls=9, read_tools=False,
        tools_used=["stale"], tool_outcomes=["ok"],  # a DIFFERENT story
    )
    monkeypatch.setattr(
        executor, "call_model",
        _fake_call_model_filling_the_sink(
            tool_calls=2, read_tools=True,
            tools_used=["read_file", "apply_patch"],
            tool_outcomes=["ok", "ok"]),
    )
    recorder = RunRecorder(output_dir=tmp_path / "rr")
    orch = PhaseOrchestrator(
        transport=transport, root=tmp_path, bead_id="t", recorder=recorder)
    orch.start_run(bead_id="t")

    orch.run_phase("implement", "do the thing")

    assert recorder.current is not None
    phase = recorder.current.phases[0]
    # The SINK's story, not the transport's stale one.
    assert phase.tool_calls == 2
    assert phase.tools_used == ["read_file", "apply_patch"]
    assert phase.tool_outcomes == ["ok", "ok"]
    # ...and the PATHS too, not the transport's single "stale" target.
    assert phase.tool_paths == [["src/app.py"], ["src/app.py"]]


def test_a_failed_phase_records_the_outcomes_it_did_make(tmp_path, monkeypatch):
    """The failure path re-reads the metrics inside the `except`, so a phase
    that served calls before failing reports that traffic (school-core-as12).
    Nothing pinned the OUTCOMES there: the whole failure branch could drop
    them and every other test here would stay green.
    """
    transport = _StubTransport()
    monkeypatch.setattr(
        executor, "call_model",
        _fake_call_model_raising_after_traffic(
            tool_calls=2, read_tools=False,
            tools_used=["apply_patch", "read_file"],
            tool_outcomes=["error", "ok"]),
    )
    recorder = RunRecorder(output_dir=tmp_path / "rr")
    orch = PhaseOrchestrator(
        transport=transport, root=tmp_path, bead_id="t", recorder=recorder)
    orch.start_run(bead_id="t")

    res = orch.run_phase("implement", "do the thing")

    assert res.success is False
    assert recorder.current is not None
    phase = recorder.current.phases[-1]
    assert phase.tool_outcomes == ["error", "ok"]
    assert len(phase.tool_outcomes) == phase.tool_calls == 2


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


def test_a_phase_that_makes_no_tool_calls_reports_no_outcomes_either(
        tmp_path, monkeypatch):
    """The stale-value guard, extended to the outcome field.

    The block at phase_orchestrator.py:109-127 zeroes the transport's tool
    counters before every phase call, precisely so a phase that routes
    elsewhere (A2A, a plain call) cannot report the PREVIOUS phase's traffic.
    A field that block does not zero reports the previous phase's traffic --
    a record naming an outcome for a call the phase never made.
    """
    transport = _StubTransport(
        tool_calls=7, read_tools=True,
        tools_used=["read_file", "apply_patch"],
        tool_outcomes=["ok", "error"],  # stale prior phase's outcomes
    )
    monkeypatch.setattr(executor, "call_model", _fake_call_model_using_no_tools())
    recorder = RunRecorder(output_dir=tmp_path / "rr")
    orch = PhaseOrchestrator(
        transport=transport, root=tmp_path, bead_id="t", recorder=recorder)
    orch.start_run(bead_id="t")

    res = orch.run_phase("prime", "read the repo")

    assert res.success is True
    assert res.tool_calls_made == 0
    assert recorder.current is not None
    phase = recorder.current.phases[0]
    assert phase.tool_outcomes == []
    assert len(phase.tool_outcomes) == phase.tool_calls


def test_no_transport_reports_zero(tmp_path, monkeypatch):
    monkeypatch.setattr(
        executor, "call_model", _fake_call_model_making(tool_calls=4, read_tools=True)
    )
    orch = PhaseOrchestrator(transport=None, root=tmp_path, bead_id="t")

    res = orch.run_phase("implement", "do the thing")

    assert res.success is True
    assert res.tool_calls_made == 0


# --- the tool-call SEQUENCE, not just the counts (school-core-1vlj) --------


def test_run_record_carries_the_tool_call_sequence_in_order(tmp_path, monkeypatch):
    """The record must name the tools the phase called, in the order it
    called them. `tool_calls == 2` and `read_tools_used is True` cannot
    distinguish a read-then-write from a write-then-read, and the rule
    "read before you implement" is exactly that distinction."""
    transport = _StubTransport()
    monkeypatch.setattr(
        executor,
        "call_model",
        _fake_call_model_making(
            tool_calls=2, read_tools=True,
            tools_used=["read_file", "apply_patch"],
        ),
    )
    recorder = RunRecorder(output_dir=tmp_path / "rr")
    orch = PhaseOrchestrator(
        transport=transport, root=tmp_path, bead_id="t", recorder=recorder)
    orch.start_run(bead_id="t")

    orch.run_phase("implement", "do the thing")

    assert recorder.current.phases[0].tools_used == ["read_file", "apply_patch"]


def test_a_write_first_sequence_is_a_different_record_than_a_read_first_one(
        tmp_path, monkeypatch):
    """Same counts, same read flag, different order -- and the record must
    tell them apart. This is the whole point of carrying the sequence: if
    these two produce an identical record, the field adds nothing.

    Outcomes are supplied so this pins the two sequences as the gate reads
    them: the read-first one is ACCEPTED, the write-first one is REJECTED.
    Leaving `tool_outcomes` unset made both of them records of rejected
    phases (an uncertified read is not inspection), so the test described a
    success while pinning a rejection, and could not detect a regression in
    the accept path for a read-first sequence.
    """
    def _record_for(sequence):
        outcomes = ["ok"] * len(sequence)
        transport = _StubTransport(
            tool_calls=len(sequence), read_tools="read_file" in sequence,
            tools_used=sequence, tool_outcomes=outcomes)
        monkeypatch.setattr(
            executor,
            "call_model",
            _fake_call_model_making(
                tool_calls=len(sequence), read_tools="read_file" in sequence,
                tools_used=sequence, tool_outcomes=outcomes),
        )
        recorder = RunRecorder(output_dir=tmp_path / f"rr-{len(sequence)}")
        orch = PhaseOrchestrator(
            transport=transport, root=tmp_path, bead_id="t", recorder=recorder)
        orch.start_run(bead_id="t")
        orch.run_phase("implement", "do the thing")
        return recorder.current.phases[0]

    read_first = _record_for(["read_file", "apply_patch"])
    write_first = _record_for(["apply_patch", "read_file"])

    # The two counts agree; only the sequence differs.
    assert read_first.tool_calls == write_first.tool_calls == 2
    assert read_first.read_tools_used == write_first.read_tools_used is True
    assert read_first.tools_used != write_first.tools_used
    # ...and the sequence is what decides the gate, in both directions.
    assert read_first.success is True
    assert write_first.success is False


def test_a_phase_that_makes_no_tool_calls_reports_an_empty_sequence(
        tmp_path, monkeypatch):
    """Same stale-value guard as the count: a phase that never reached a
    transport must report an empty sequence, not the previous phase's."""
    transport = _StubTransport(
        tool_calls=7, read_tools=True, tools_used=["read_file"])
    monkeypatch.setattr(executor, "call_model", _fake_call_model_using_no_tools())
    recorder = RunRecorder(output_dir=tmp_path / "rr")
    orch = PhaseOrchestrator(
        transport=transport, root=tmp_path, bead_id="t", recorder=recorder)
    orch.start_run(bead_id="t")

    res = orch.run_phase("prime", "read the repo")

    assert res.success is True
    assert recorder.current.phases[0].tools_used == []


def test_the_record_holds_a_snapshot_not_the_live_list(tmp_path):
    """The transport reuses ONE list across calls. If the record aliased it,
    a later phase would silently rewrite an earlier phase's evidence."""
    recorder = RunRecorder(output_dir=tmp_path / "rr")
    recorder.start_run(bead_id="t")
    live = ["read_file"]

    record = recorder.record_phase("implement", tools_used=live)

    live.append("apply_patch")
    assert record.tools_used == ["read_file"]


# --- the tool-call OUTCOMES: served or refused (school-core-1vlj) ---------


def _read_before_write(tools_used, tool_outcomes):
    """The gate's predicate, written once so the tests can share it.

    A read counts only if it SUCCEEDED, and it must come BEFORE the write.

    Two semantics are named here on purpose, because a gate has to pick one:

    - A FAILED WRITE still counts as a write. The question is "did it inspect
      before it reached for the pen" -- the model's behaviour, not whether the
      write landed. A gate that instead wants "was anything actually modified"
      also reads the outcome at the write's index; that is a different
      predicate, not this one.
    - The two lists must be the SAME LENGTH. ``zip`` truncates silently, so a
      short outcome list shifts every index after the gap and can turn a
      refused read into a served one. Assert rather than truncate.
    """
    assert len(tool_outcomes) == len(tools_used), (
        f"outcomes are not aligned with the call sequence: "
        f"{tools_used!r} vs {tool_outcomes!r}")
    read_at = None
    for i, (name, outcome) in enumerate(zip(tools_used, tool_outcomes)):
        if name in ("read_file", "search", "list_dir") and outcome == "ok":
            read_at = i
            break
    write_at = None
    for i, name in enumerate(tools_used):
        if name == "apply_patch":
            write_at = i
            break
    if write_at is None:
        return read_at is not None
    return read_at is not None and read_at < write_at


def _record_for(sequence, outcomes, tmp_path, monkeypatch):
    transport = _StubTransport()
    monkeypatch.setattr(
        executor,
        "call_model",
        _fake_call_model_making(
            tool_calls=len(sequence),
            read_tools=any(n in ("read_file", "search", "list_dir")
                           for n in sequence),
            tools_used=sequence,
            tool_outcomes=outcomes,
        ),
    )
    recorder = RunRecorder(output_dir=tmp_path / "rr")
    orch = PhaseOrchestrator(
        transport=transport, root=tmp_path, bead_id="t", recorder=recorder)
    orch.start_run(bead_id="t")
    orch.run_phase("implement", "do the thing")
    return recorder.current.phases[0]


def test_the_record_carries_the_outcome_sequence(tmp_path, monkeypatch):
    """The served/refused outcome of every call, in call order."""
    phase = _record_for(["read_file", "apply_patch"], ["ok", "ok"],
                         tmp_path, monkeypatch)
    assert phase.tool_outcomes == ["ok", "ok"]
    assert len(phase.tool_outcomes) == phase.tool_calls == 2


def test_a_refused_read_does_not_satisfy_read_before_write(tmp_path, monkeypatch):
    """The gate's sentence, made checkable.

    The model reached for a read tool AND a write tool, so the boolean says
    a read happened. But the read was REFUSED, so nothing was inspected.
    A gate that reads only `read_tools_used` passes this phase -- which is
    exactly the violation it exists to catch. The outcome field is what makes
    such a gate POSSIBLE. Note the scope: the gate itself does not exist in
    src/ yet, so this test certifies the REPRESENTATION, not an enforcement.
    """
    phase = _record_for(["read_file", "apply_patch"], ["error", "ok"],
                         tmp_path, monkeypatch)

    assert phase.read_tools_used is True
    assert phase.tool_outcomes == ["error", "ok"]
    assert _read_before_write(phase.tools_used, phase.tool_outcomes) is False


def test_a_successful_read_before_the_write_satisfies_read_before_write(
        tmp_path, monkeypatch):
    """The other direction, so the predicate cannot pass everything."""
    phase = _record_for(["read_file", "apply_patch"], ["ok", "ok"],
                         tmp_path, monkeypatch)
    assert _read_before_write(phase.tools_used, phase.tool_outcomes) is True


def test_a_write_before_the_read_does_not_satisfy_read_before_write(
        tmp_path, monkeypatch):
    """Order still matters: a successful read AFTER the write is too late.

    `is False` alone is ALSO the verdict when the outcome list is empty, so
    the recorded outcomes are asserted first. Without that this test cannot
    tell "outcomes recorded" from "outcomes dropped" -- it stayed green under
    every mutation that emptied or scrambled the list.
    """
    phase = _record_for(["apply_patch", "read_file"], ["ok", "ok"],
                         tmp_path, monkeypatch)

    assert phase.tool_outcomes == ["ok", "ok"]
    assert _read_before_write(phase.tools_used, phase.tool_outcomes) is False


def test_the_outcome_record_holds_a_snapshot_not_the_live_list(tmp_path):
    """Same aliasing guard as the sequence: the transport reuses ONE list."""
    recorder = RunRecorder(output_dir=tmp_path / "rr")
    recorder.start_run(bead_id="t")
    live = ["ok"]

    record = recorder.record_phase("implement", tool_outcomes=live)

    live.append("error")
    assert record.tool_outcomes == ["ok"]
