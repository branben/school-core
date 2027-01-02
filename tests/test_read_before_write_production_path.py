"""The gate must fire on the path that actually executes phases (school-core-ccoj).

PR #230 wired the read-before-write predicate into
``PhaseOrchestrator.run_phase`` -- and nothing in production constructs a
``PhaseOrchestrator``. Production reaches ``apply_patch`` through
``src/core/director.py``'s ``_execute_student_model``, which recorded its
phase with ``success=True`` HARDCODED and ``tools_used`` / ``tool_outcomes``
never passed at all.

A gate that only fires on a test-only path is green in CI and absent in the
world. These tests drive the PRODUCTION entry point, in both directions:
a write before any read must be rejected, and a read before a write must
be accepted.
"""
from __future__ import annotations

import pytest

from src.core import director
from src.crew.run_record import RunRecorder


#: What each tool targeted in the stub sequence.
_PATH_FOR_TOOL = {
    "read_file": ["src/app.py"],
    "list_dir": ["src"],
    "search": [],
    "apply_patch": ["src/app.py"],
}


def _stub_call_model(sequence, paths=None):
    """A model seam that ACCEPTS the per-call sink and fills it in.

    The sink (``ToolCallMetrics``) is how a caller that did not build the
    transport learns what traffic happened -- the same mechanism
    ``PhaseOrchestrator`` uses. A stub that ignored it would leave the
    production path with no evidence at all, which is the bug being fixed.
    """
    def _call_model(agent_name, prompt, system_prompt=None, timeout=None,
                    phase=None, root=None, metrics=None):
        if metrics is not None:
            metrics.recorded = True
            metrics.tool_calls = len(sequence)
            metrics.tools_used = list(sequence)
            metrics.tool_outcomes = ["ok"] * len(sequence)
            # The read and the write name the SAME file, so a read can
            # certify the write that follows it. Without this the gate has a
            # sequence it cannot resolve a target for and fails closed on a
            # fixture that meant to describe a legitimate phase.
            metrics.tool_paths = (
                [list(p) for p in paths] if paths is not None
                else [list(_PATH_FOR_TOOL.get(t, [])) for t in sequence])
            metrics.read_tools_used = any(
                t in ("read_file", "search", "list_dir") for t in sequence)
        return "the model finished"
    return _call_model


def _run(tmp_path, sequence, phase="implement", paths=None):
    recorder = RunRecorder(output_dir=tmp_path / "rr")
    recorder.start_run(bead_id="ccoj")
    return recorder, director._execute_student_model(
        "coder", "do the thing",
        call_model_fn=_stub_call_model(sequence, paths=paths),
        run_recorder=recorder,
        root=tmp_path,
        phase=phase,
    )


# --- the rejection -------------------------------------------------------

def test_a_write_before_any_read_is_rejected_on_the_production_path(tmp_path):
    """The model reached for the pen without looking first."""
    recorder = RunRecorder(output_dir=tmp_path / "rr")
    recorder.start_run(bead_id="ccoj")

    with pytest.raises(RuntimeError) as exc:
        director._execute_student_model(
            "coder", "do the thing",
            call_model_fn=_stub_call_model(["apply_patch"]),
            run_recorder=recorder,
            root=tmp_path,
            phase="implement",
        )

    reason = str(exc.value)
    assert "apply_patch" in reason, reason

    rec = recorder.current.phases[0]
    assert rec.success is False
    assert rec.failure_reason
    assert "apply_patch" in rec.failure_reason


def test_the_production_record_carries_the_tool_evidence(tmp_path):
    """The record must carry what happened, not just that it happened.

    Before this, the production site passed neither field, so a phase
    recorded ``success=True`` while carrying no tool evidence at all.
    """
    recorder, _ = _run(tmp_path, ["read_file", "apply_patch"])
    rec = recorder.current.phases[0]
    assert rec.tools_used == ["read_file", "apply_patch"]
    assert rec.tool_outcomes == ["ok", "ok"]
    assert rec.tool_calls == 2
    # The PATH evidence must reach the record too -- it is what makes the
    # sequence decidable at all (school-core-vkwt).
    assert rec.tool_paths == [["src/app.py"], ["src/app.py"]]


# --- the acceptance ------------------------------------------------------

def test_a_read_then_a_write_is_accepted_on_the_production_path(tmp_path):
    """Read first, then write: the rule is satisfied, so the phase runs."""
    recorder, output = _run(tmp_path, ["read_file", "apply_patch"])
    assert output == "the model finished"

    rec = recorder.current.phases[0]
    assert rec.success is True
    assert rec.failure_reason == ""


def test_a_phase_that_made_no_tool_calls_is_not_a_violation(tmp_path):
    """No tools served means no write happened. That is a clean success,
    not a missing observation -- and the record must say which."""
    recorder, output = _run(tmp_path, [])
    assert output == "the model finished"
    rec = recorder.current.phases[0]
    assert rec.success is True
    assert rec.tools_used == []


def test_a_read_only_phase_is_not_rejected_for_reaching_for_a_write(tmp_path):
    """Only a phase that can actually write is gated.

    ``apply_patch`` is advertised for ``implement`` only
    (``phase_prompts._PHASE_TOOLS``). In a read-only phase the registry
    REFUSES the call, so nothing can land -- rejecting the phase there
    would punish an attempt that was never a risk.
    """
    recorder, output = _run(
        tmp_path, ["apply_patch"], phase="review")
    assert output == "the model finished"
    rec = recorder.current.phases[0]
    assert rec.success is True
    assert rec.failure_reason == ""


def test_the_gate_reads_the_sequence_and_not_the_counts(tmp_path):
    """Same counts, same read flag, different order -- only the ORDER says
    whether the model looked before it acted."""
    recorder = RunRecorder(output_dir=tmp_path / "rr")
    recorder.start_run(bead_id="ccoj")

    with pytest.raises(RuntimeError):
        director._execute_student_model(
            "coder", "do the thing",
            call_model_fn=_stub_call_model(["apply_patch", "read_file"]),
            run_recorder=recorder,
            root=tmp_path,
            phase="implement",
        )

    rec = recorder.current.phases[0]
    assert rec.success is False
    assert rec.read_tools_used is True
    assert rec.tools_used == ["apply_patch", "read_file"]


# --- path scoping: WHICH file was read, not just that one was (vkwt) -----


def test_reading_a_different_file_does_not_certify_the_write(tmp_path):
    """The rule is "read the file you are about to change", not "read anything".

    Before this, ONE read of ANY file certified every write that followed --
    a single ``list_dir(".")`` satisfied the rule for the whole run. A read in
    an unrelated directory must not license patching a file never opened.

    Note the boundary this does NOT test: a read of a SIBLING in the same
    directory DOES certify, because a file being created cannot be read at
    all (it does not exist yet). See
    ``test_read_before_write_paths.py::test_reading_a_neighbour_in_the_same_directory_is_accepted``.
    """
    recorder = RunRecorder(output_dir=tmp_path / "rr")
    recorder.start_run(bead_id="vkwt")

    with pytest.raises(RuntimeError) as exc:
        director._execute_student_model(
            "coder", "do the thing",
            call_model_fn=_stub_call_model(
                ["read_file", "apply_patch"],
                paths=[["tests/other.py"], ["src/app.py"]]),
            run_recorder=recorder,
            root=tmp_path,
            phase="implement",
        )

    reason = str(exc.value)
    assert "src/app.py" in reason, reason

    rec = recorder.current.phases[0]
    assert rec.success is False
    assert rec.tool_paths == [["tests/other.py"], ["src/app.py"]]


def test_listing_the_repo_root_certifies_a_top_level_write(tmp_path):
    """The root IS a directory, so ``list_dir(".")`` names it and can certify
    a top-level file. Normalising the root to "" made that impossible: the
    gate rejected a phase for a reason its own fail-closed guard invented.
    """
    recorder, output = _run(
        tmp_path, ["list_dir", "apply_patch"], paths=[["."], ["setup.py"]])
    assert output == "the model finished"

    rec = recorder.current.phases[0]
    assert rec.success is True
    assert rec.failure_reason == ""
