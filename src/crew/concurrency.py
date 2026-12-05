#!/usr/bin/env python3
"""concurrency.py — Concurrency model for parallel inner loops.

Manages multiple concurrent inner loop executions with resource
limits and isolation.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from concurrent.futures import ThreadPoolExecutor, as_completed


@dataclass
class LoopSlot:
    """A slot for a concurrent inner loop execution."""
    slot_id: str
    bead_id: str
    status: str = "pending"  # pending, running, completed, failed
    result: Any = None
    error: str = ""


class ConcurrencyManager:
    """Manages concurrent inner loop executions."""

    def __init__(self, max_concurrent: int = 3):
        self.max_concurrent = max_concurrent
        self._slots: dict[str, LoopSlot] = {}
        self._lock = threading.Lock()
        self._executor: Optional[ThreadPoolExecutor] = None

    def submit(
        self,
        bead_id: str,
        run_fn: Callable[[str], Any],
        slot_id: str | None = None,
    ) -> str:
        """Submit a bead for concurrent execution.

        Returns the slot_id.
        """
        if slot_id is None:
            slot_id = f"slot-{bead_id}-{len(self._slots)}"

        slot = LoopSlot(slot_id=slot_id, bead_id=bead_id)
        with self._lock:
            self._slots[slot_id] = slot

        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=self.max_concurrent)

        def _run():
            slot.status = "running"
            try:
                slot.result = run_fn(bead_id)
                slot.status = "completed"
            except Exception as e:
                slot.status = "failed"
                slot.error = str(e)

        self._executor.submit(_run)
        return slot_id

    def get_status(self, slot_id: str) -> Optional[LoopSlot]:
        """Get the status of a slot."""
        with self._lock:
            return self._slots.get(slot_id)

    def wait_all(self, timeout: float | None = None) -> list[LoopSlot]:
        """Wait for all submitted slots to complete."""
        if self._executor:
            self._executor.shutdown(wait=True)
            self._executor = None
        with self._lock:
            return list(self._slots.values())

    def active_count(self) -> int:
        """Number of currently running slots."""
        with self._lock:
            return sum(1 for s in self._slots.values() if s.status == "running")

    def completed_count(self) -> int:
        """Number of completed slots."""
        with self._lock:
            return sum(1 for s in self._slots.values() if s.status == "completed")

    def failed_count(self) -> int:
        """Number of failed slots."""
        with self._lock:
            return sum(1 for s in self._slots.values() if s.status == "failed")