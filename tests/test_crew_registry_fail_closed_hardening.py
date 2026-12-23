"""Regression tests for the crew-registry fail-closed hardening.

These pin the seven defects found in the #206 registry fix, each of which is a
fail-open or an unsafe-write path that the original PR's own tests did NOT cover:

  * school-core-7f27  -- quarantine moved the registry BEFORE writing its marker,
                         leaving a window where a reader sees neither and gets [].
  * school-core-s4uq  -- the marker was written with ``write_text``, which follows
                         a planted symlink and overwrites an arbitrary file.
  * school-core-6lwn  -- a FOURTH reader (issue_bridge) had its own quarantine
                         convention; the two did not satisfy each other.
  * school-core-ed85  -- an ACTIVE record with no worktree id was silently
                         skipped, freeing a slot a live crew still owned.
  * school-core-hvcn  -- a transient OSError was treated as corruption and moved a
                         VALID registry aside.
  * school-core-scsj  -- invalid UTF-8 escaped the corruption path entirely.
  * school-core-3ijd  -- the repeated-failure guard could not see structured
                         ``success: false`` tool results.

Each test fails on the pre-fix code for the stated reason.
"""

from __future__ import annotations

import json
import os
import sys
import textwrap
from pathlib import Path

import pytest

from src.crew import crew_dispatch
from src.crew.crew_dispatch import (
    CrewRegistryCorrupt,
    _load_runs,
    _quarantine_corrupt_registry,
)


# ── school-core-7f27: no window between the move and the marker ───────────────

def test_marker_exists_at_the_instant_the_registry_is_moved(tmp_path, monkeypatch):
    """At the moment the registry leaves its live path the marker MUST already
    exist -- otherwise a concurrent reader sees neither file and gets []."""
    target = tmp_path / "crew_runs.json"
    target.write_text("{not json at all")
    marker = tmp_path / "crew_runs.json.corrupt"

    seen: dict[str, bool] = {}
    real_replace = os.replace

    def spy_replace(src, dst, *args, **kwargs):
        if Path(src) == target:
            seen["marker_present_at_move"] = marker.exists()
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", spy_replace)
    _quarantine_corrupt_registry(target, "test")

    assert seen.get("marker_present_at_move") is True, (
        "the registry was moved aside before its marker existed — a reader in "
        "that gap gets [] (school-core-7f27)"
    )


def test_marker_write_failure_never_exposes_an_empty_registry(tmp_path, monkeypatch):
    """If the marker cannot be written, the read must still NOT return []."""
    target = tmp_path / "crew_runs.json"
    target.write_text("{not json at all")

    def boom(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(crew_dispatch, "_write_marker", boom)

    with pytest.raises(CrewRegistryCorrupt):
        _load_runs(target)


def test_quarantine_isolates_the_registry_bytes(tmp_path):
    target = tmp_path / "crew_runs.json"
    target.write_text("{not json at all")
    quarantine = _quarantine_corrupt_registry(target, "test")
    assert quarantine.read_text() == "{not json at all"
    assert not target.exists()


# ── school-core-s4uq: the marker write must not follow a symlink ──────────────

def test_marker_write_does_not_follow_a_planted_symlink(tmp_path):
    """A symlink at the marker path must not turn a quarantine into an
    arbitrary-file overwrite."""
    victim = tmp_path / "victim.txt"
    victim.write_text("ORIGINAL")

    target = tmp_path / "crew_runs.json"
    target.write_text("{not json at all")
    marker = tmp_path / "crew_runs.json.corrupt"
    marker.symlink_to(victim)

    with pytest.raises(CrewRegistryCorrupt):
        _load_runs(target)

    assert victim.read_text() == "ORIGINAL", (
        "the marker write followed a symlink and overwrote a file outside the "
        "registry directory (school-core-s4uq)"
    )
    # The symlink itself was replaced by the real marker file.
    assert not marker.is_symlink()
    assert json.loads(marker.read_text())["reason"]


# ── school-core-6lwn: one reader, one quarantine convention ───────────────────

def test_issue_bridge_readers_fail_closed_on_corrupt_registry(tmp_path):
    """issue_bridge must route through the SHARED loader and fail closed
    (saturation / active), never 0 / False."""
    import issue_bridge

    target = tmp_path / "crew_runs.json"
    target.write_text("{not json at all")

    assert issue_bridge._crew_active_count(target) == sys.maxsize
    assert issue_bridge._crew_active_issue(target, 408) is True
    # The quarantine used the shared loader's convention.
    assert list(tmp_path.glob("crew_runs.json.corrupt-*"))
    assert not target.exists()


def test_issue_bridge_sees_a_quarantine_done_by_crew_dispatch(tmp_path):
    """The cross-implementation hole: after crew_dispatch quarantines, the
    bridge must NOT read the absence as 'no active crews'."""
    import issue_bridge

    target = tmp_path / "crew_runs.json"
    target.write_text("{not json at all")

    with pytest.raises(CrewRegistryCorrupt):
        _load_runs(target)  # crew_dispatch quarantines it

    assert not target.exists()
    assert issue_bridge._crew_active_count(target) == sys.maxsize
    assert issue_bridge._crew_active_issue(target, 123) is True


def test_orphan_corrupt_sibling_is_still_corrupt(tmp_path):
    """A bare .corrupt-* sibling with NO marker (an older/foreign quarantine)
    must still read as corrupt."""
    target = tmp_path / "crew_runs.json"
    (tmp_path / "crew_runs.json.corrupt-20200101T000000").write_text("junk")
    with pytest.raises(CrewRegistryCorrupt):
        _load_runs(target)


def test_issue_bridge_has_no_second_quarantine_implementation():
    """Exactly one quarantine implementation should exist."""
    import issue_bridge

    assert not hasattr(issue_bridge, "_quarantine_corrupt_registry"), (
        "issue_bridge still carries its own divergent quarantine "
        "(school-core-6lwn)"
    )


# ── school-core-ed85: a malformed record must not free a slot ────────────────

def test_active_record_without_worktree_id_fails_closed(tmp_path):
    from src.tools.school_scheduler import _occupied_fleet_worktrees

    target = tmp_path / "crew_runs.json"
    target.write_text(json.dumps([
        {"crew_id": "c-1", "status": "running", "fleet_worktree_id": None},
    ]))

    with pytest.raises(CrewRegistryCorrupt):
        _occupied_fleet_worktrees(target)


def test_non_object_record_fails_closed(tmp_path):
    from src.tools.school_scheduler import _occupied_fleet_worktrees

    target = tmp_path / "crew_runs.json"
    target.write_text(json.dumps(["not-a-record"]))

    with pytest.raises(CrewRegistryCorrupt):
        _occupied_fleet_worktrees(target)


def test_wellformed_active_record_still_occupies_its_slot(tmp_path):
    from src.tools.school_scheduler import _occupied_fleet_worktrees

    target = tmp_path / "crew_runs.json"
    target.write_text(json.dumps([
        {"crew_id": "c-1", "status": "running", "fleet_worktree_id": "wt-3"},
        {"crew_id": "c-2", "status": "done", "fleet_worktree_id": None},
    ]))

    assert _occupied_fleet_worktrees(target) == {"wt-3"}


# ── school-core-hvcn: a read error is NOT corruption ─────────────────────────

def test_transient_read_error_leaves_the_registry_in_place(tmp_path, monkeypatch):
    target = tmp_path / "crew_runs.json"
    target.write_text(json.dumps([{"crew_id": "c-1", "status": "done"}]))

    real_read_text = Path.read_text

    def flaky_read_text(self, *args, **kwargs):
        if Path(self) == target:
            raise OSError(5, "Input/output error")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky_read_text)

    with pytest.raises(CrewRegistryCorrupt):
        _load_runs(target)

    monkeypatch.undo()
    assert target.exists(), "a valid registry was quarantined by a transient read error"
    assert not list(tmp_path.glob("crew_runs.json.corrupt*"))


# ── school-core-scsj: invalid UTF-8 takes the corruption path ────────────────

def test_invalid_utf8_is_quarantined_not_escaped(tmp_path):
    target = tmp_path / "crew_runs.json"
    target.write_bytes(b"\xff\xfe\x00\x00 this is not utf-8")

    with pytest.raises(CrewRegistryCorrupt) as excinfo:
        _load_runs(target)

    assert excinfo.value.quarantine_path is not None
    assert excinfo.value.quarantine_path.exists()
    assert not target.exists()


# ── school-core-3ijd: structured success:false is a tool error ───────────────

def test_is_tool_error_recognises_structured_failure():
    from src.tools.omni_relay import _is_tool_error

    assert _is_tool_error("[tool error] refused") is True
    assert _is_tool_error('{"success": false, "error": "patch does not apply"}') is True
    assert _is_tool_error('{"success": true, "path": "a.py"}') is False
    assert _is_tool_error("plain text answer") is False
    assert _is_tool_error("{not json") is False


class _FailingPatchTools:
    """A tool registry whose one tool always fails structurally."""

    def definitions(self):
        return [{
            "type": "function",
            "function": {"name": "apply_patch", "parameters": {"type": "object"}},
        }]

    def turn(self, calls):
        return [
            {"role": "tool", "content": '{"success": false, "error": "does not apply"}'}
            for _ in calls
        ]

    def as_messages(self, tool_results):
        return list(tool_results)


def test_three_identical_failed_patches_raise_instead_of_exhausting_turns(monkeypatch):
    from src.tools.omni_relay import OmniRouteTransport, TransportError

    transport = OmniRouteTransport(api_key="x", model="m", max_tokens=16)
    tool_call = {
        "function": {"name": "apply_patch", "arguments": '{"path": "greet.py"}'},
    }
    canned = {
        "choices": [{
            "finish_reason": "tool_calls",
            "message": {"tool_calls": [tool_call]},
        }],
        "model": "m",
    }
    monkeypatch.setattr(transport, "_exchange", lambda body: canned)

    with pytest.raises(TransportError) as excinfo:
        transport.complete_with_tools("fix it", _FailingPatchTools(), max_turns=8)

    assert "repeated tool failure" in str(excinfo.value)


# ── school-core-as12: a failed phase records the traffic it made ─────────────

def test_failed_phase_records_its_tool_calls(tmp_path):
    from src.crew.phase_orchestrator import PhaseOrchestrator

    class _FakeTransport:
        model = "fake"

        def __init__(self):
            self.last_tool_calls_made = 0
            self.last_read_tools_used = False

    transport = _FakeTransport()

    def boom(*args, **kwargs):
        transport.last_tool_calls_made = 5
        transport.last_read_tools_used = True
        raise RuntimeError("transport call failed")

    orch = PhaseOrchestrator(transport=transport, root=tmp_path, bead_id="as12")
    orch.start_run(bead_id="as12")
    # The retry loop may swallow the raise and return a failed PhaseResult; we
    # only care that the failure was RECORDED with its traffic intact.
    try:
        orch.run_phase("implement", "do it", agent_name="coder", call_model_fn=boom)
    except Exception:
        pass

    current = orch.recorder.current
    assert current is not None
    failed = [p for p in current.phases if not p.success]
    assert failed, "expected at least one failed phase record"
    assert all(p.tool_calls > 0 for p in failed), (
        "a phase that failed mid-transport recorded tool_calls=0, understating "
        f"its traffic (school-core-as12): {[p.tool_calls for p in failed]}"
    )


# ── school-core-8mar: a skip is not a pass ───────────────────────────────────

def test_live_all_skip_run_is_vacuous():
    import importlib.util

    conftest_path = Path(__file__).resolve().parent / "conftest.py"
    spec = importlib.util.spec_from_file_location("_school_conftest", conftest_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module._live_run_is_vacuous("live", {"skipped": [1, 2]}) is True
    assert module._live_run_is_vacuous("live", {"passed": [1]}) is False
    assert module._live_run_is_vacuous("live", {"failed": [1]}) is False
    assert module._live_run_is_vacuous("not live", {"skipped": [1]}) is False
    assert module._live_run_is_vacuous("live", {}) is False


def test_live_all_skip_subprocess_exits_non_zero(tmp_path):
    """End-to-end: pytest honours the hook -- an all-skip live run is non-zero."""
    import subprocess

    pkg_root = Path(__file__).resolve().parent.parent
    isolated = tmp_path / "isolated"
    isolated.mkdir()
    (isolated / "conftest.py").write_text(
        (pkg_root / "tests" / "conftest.py").read_text()
    )
    (isolated / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    live: live tests\n"
    )
    (isolated / "test_all_skip.py").write_text(textwrap.dedent(
        """
        import pytest

        pytestmark = pytest.mark.live


        def test_a():
            pytest.skip("gateway down")


        def test_b():
            pytest.skip("gateway down")
        """
    ))

    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-m", "live", "-q", "test_all_skip.py"],
        cwd=str(isolated),
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(pkg_root)},
    )

    combined = run.stdout + run.stderr
    assert run.returncode != 0, (
        "an all-skip live run reported success (school-core-8mar)\n" + combined
    )
    assert "skip is not a pass" in combined, combined


def test_live_full_value_is_opt_in_and_the_module_default_is_empty():
    """school-core-8mar: the full-value live test must be OPT-IN.

    Its own docstring says it "is skipped unless OMNIROUTE_PAID_MODEL is set to a
    model slug" -- but the module defaulted to a free slug, so selecting `-m live`
    silently started a six-phase model run on a non-deterministic free route (the
    documented flakiness source: finish=length, 8-turn exhaustion). Both Sourcery
    (P2) and Greptile (P2) independently flagged the same default. Load the module
    with the env var unset and assert its default is empty.
    """
    import importlib.util
    from pathlib import Path

    env_backup = os.environ.pop("OMNIROUTE_PAID_MODEL", None)
    try:
        spec = importlib.util.spec_from_file_location(
            "_live_golden_path_opt_in_probe",
            Path(__file__).with_name("test_live_golden_path.py"),
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert mod._PAID_MODEL == "", (
            "the full-value live test is not opt-in: with OMNIROUTE_PAID_MODEL "
            "unset its default must be empty so that selecting `-m live` does not "
            "start a six-phase run on the flaky free route (school-core-8mar); "
            f"got {mod._PAID_MODEL!r}"
        )
    finally:
        if env_backup is not None:
            os.environ["OMNIROUTE_PAID_MODEL"] = env_backup


# ── school-core-sbxx: the cross-device quarantine fallback ───────────────────

def test_quarantine_cross_device_fallback_keeps_marker_and_bytes(tmp_path, monkeypatch):
    """school-core-sbxx AC-1/AC-2: the copy+unlink fallback still quarantines.

    ``os.replace`` raises ``OSError`` when the registry and its quarantine land
    on different filesystems. AC-2 of school-core-7f27 ("a failure to move the
    registry still leaves the marker in place") was previously satisfied only by
    construction: the branch was ``# pragma: no cover`` and no test drove it.

    Three facts must hold together, and each is a different failure mode:
      (a) the marker exists - the fail-closed state survives the failed MOVE;
      (b) the registry bytes survive in the quarantine - corruption is
          quarantined, not destroyed;
      (c) ``_load_runs`` still raises ``CrewRegistryCorrupt`` - a quarantine
          fault must never be swallowed into an empty fleet.

    Only the registry's own rename is failed. The marker write also uses
    ``os.replace`` (tmp -> marker) and must keep working, otherwise the test
    would be proving the wrong branch.
    """
    from src.crew import crew_dispatch as cd

    registry = tmp_path / "crew_runs.json"
    original = b"{ this is not json"
    registry.write_bytes(original)
    real_replace = os.replace

    def _cross_device(src, dst, *a, **kw):
        if Path(src) == registry:
            raise OSError(18, "Cross-device link")
        return real_replace(src, dst, *a, **kw)

    monkeypatch.setattr(os, "replace", _cross_device)

    with pytest.raises(cd.CrewRegistryCorrupt):
        cd._load_runs(registry)

    marker = registry.with_name(f"{registry.name}.corrupt")
    assert marker.exists(), (
        "a failed MOVE lost the marker: the fail-closed state did not survive "
        "the cross-device fallback (school-core-7f27 AC-2 / sbxx AC-1)"
    )
    quarantined = sorted(tmp_path.glob(f"{registry.name}.corrupt-*"))
    assert quarantined, (
        "the registry bytes were preserved nowhere: the fallback copied the "
        "registry but left no quarantine file"
    )
    assert quarantined[-1].read_bytes() == original, (
        "the quarantine does not carry the registry's original bytes"
    )
    assert not registry.exists(), (
        "the corrupt registry is still in place after the fallback unlinked it"
    )
