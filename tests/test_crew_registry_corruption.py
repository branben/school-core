"""N5.1 (worst-day-ever): the crew registry must never be read as empty when it
is corrupt.

Before this contract, ``_load_runs`` returned ``[]`` for BOTH "file absent"
and "file corrupt". Empty is the value that drives admission: no crews in
flight means every fleet worktree slot looks free. So a corrupt registry
silently freed slots that were still occupied, and the next crew was
dispatched into a worktree another crew was already using.

The contract now: absent → ``[]`` (valid); corrupt → quarantine the file to
``crew_runs.json.corrupt-<ts>``, leave a durable ``.corrupt`` marker, and
raise ``CrewRegistryCorrupt`` so dispatch fails closed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.crew.crew_dispatch import (
    CrewRegistryCorrupt,
    _load_runs,
    _quarantine_corrupt_registry,
)


def test_absent_registry_is_valid_and_empty(tmp_path: Path) -> None:
    """Absent is a VALID state — no crews have run yet."""
    target = tmp_path / "crew_runs.json"
    assert _load_runs(target) == []
    assert not list(tmp_path.glob("crew_runs.json.corrupt*"))


def test_valid_registry_loads(tmp_path: Path) -> None:
    target = tmp_path / "crew_runs.json"
    rows = [{"crew_id": "c-1", "status": "running", "fleet_worktree_id": "wt-1"}]
    target.write_text(json.dumps(rows))
    assert _load_runs(target) == rows


def test_corrupt_registry_raises_and_is_quarantined(tmp_path: Path) -> None:
    """A corrupt registry must NOT read as empty — it must fail closed."""
    target = tmp_path / "crew_runs.json"
    target.write_text("{not json at all")

    with pytest.raises(CrewRegistryCorrupt) as excinfo:
        _load_runs(target)

    err = excinfo.value
    assert err.path == target
    assert err.quarantine_path is not None
    # The corrupt bytes are preserved, not destroyed.
    assert err.quarantine_path.exists()
    assert err.quarantine_path.read_text() == "{not json at all"
    # And the corrupt file is no longer at the live path.
    assert not target.exists()


def test_corrupt_registry_keeps_failing_closed_after_quarantine(tmp_path: Path) -> None:
    """Quarantine alone is not enough: the next read would find "no file".

    Without the durable marker the second read returns [] and the system
    over-admits exactly as before. The marker keeps it fail-closed.
    """
    target = tmp_path / "crew_runs.json"
    target.write_text("{not json at all")

    with pytest.raises(CrewRegistryCorrupt):
        _load_runs(target)

    # The live path is gone now — but the state must still not read as empty.
    assert not target.exists()
    with pytest.raises(CrewRegistryCorrupt):
        _load_runs(target)


def test_wrong_shape_registry_is_corrupt_not_empty(tmp_path: Path) -> None:
    """A JSON object where a list is expected is corruption, not an empty list."""
    target = tmp_path / "crew_runs.json"
    target.write_text(json.dumps({"runs": []}))

    with pytest.raises(CrewRegistryCorrupt) as excinfo:
        _load_runs(target)

    assert excinfo.value.quarantine_path is not None
    assert excinfo.value.quarantine_path.exists()


def test_quarantine_helper_names_the_file_with_a_timestamp(tmp_path: Path) -> None:
    target = tmp_path / "crew_runs.json"
    target.write_text("{not json at all")

    quarantine = _quarantine_corrupt_registry(target, "test")

    assert quarantine.name.startswith("crew_runs.json.corrupt-")
    assert quarantine.exists()
    marker = tmp_path / "crew_runs.json.corrupt"
    assert marker.exists()
    assert json.loads(marker.read_text())["reason"] == "test"


def test_fleet_slot_reader_fails_closed_on_corrupt_registry(tmp_path: Path) -> None:
    """The ADMISSION reader must not read a corrupt registry as "no crews in flight".

    ``_occupied_fleet_worktrees`` decides which fleet slots are free. It had its
    own reader that returned an empty set for a corrupt file — the same fail-open
    as ``_load_runs``, which would have freed slots that are still occupied.
    """
    from src.tools.school_scheduler import _occupied_fleet_worktrees

    target = tmp_path / "crew_runs.json"
    target.write_text("{not json at all")

    with pytest.raises(CrewRegistryCorrupt):
        _occupied_fleet_worktrees(target)


def test_fleet_slot_reader_treats_absent_registry_as_empty(tmp_path: Path) -> None:
    """Absent is still a VALID state for the admission reader: no crews have run."""
    from src.tools.school_scheduler import _occupied_fleet_worktrees

    target = tmp_path / "crew_runs.json"

    assert _occupied_fleet_worktrees(target) == set()
