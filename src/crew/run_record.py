#!/usr/bin/env python3
"""run_record.py — Observability and telemetry for the inner loop.

Captures per-phase timing, token usage, model selection, tool calls,
retries, and success/failure for each inner loop run.
Emits to JSONL for post-hoc analysis.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Optional


@dataclass
class PhaseRecord:
    """Record for a single phase execution."""
    phase: str
    bead_id: str = ""
    model_used: str = ""
    start_time: float = 0.0
    end_time: float = 0.0
    duration_seconds: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    tool_calls: int = 0
    read_tools_used: bool = False
    #: Tool names in call order for this phase, one entry per tool call.
    #: `read_tools_used` says a read tool was used; this says WHICH tools,
    #: in what order, which is what "did it read before it wrote" needs
    #: (school-core-1vlj).
    tools_used: list[str] = field(default_factory=list)
    #: Outcome per call, in call order: ``"ok"`` or ``"error"``, classified
    #: from the RESULT CONTENT of each call rather than from a served/refused
    #: flag. A refusal arrives as error content, so the two agree on every
    #: refusal path; a served result whose body merely looks like an error
    #: also reads ``"error"`` -- fail-CLOSED for a gate (school-core-1vlj).
    #: One entry per tool call, so ``len(tool_outcomes) == tool_calls``.
    #: Companion to ``tools_used``; together they let a gate distinguish
    #: "read then write" from "write then read" and require the read to have
    #: SUCCEEDED rather than merely happened.
    tool_outcomes: list[str] = field(default_factory=list)
    #: Target PATHS per call, in call order: one list per call, because a
    #: multi-file patch targets several. An inner empty list means the call
    #: named no path (``search``). Companion to ``tools_used``; together they
    #: let a gate ask "did it read the file it then patched" instead of the
    #: weaker "did it read anything" (school-core-vkwt).
    tool_paths: list[list[str]] = field(default_factory=list)
    retries: int = 0
    success: bool = False
    failure_reason: str = ""
    quality_score: float = 0.0
    #: True when the phase succeeded only because the transport asked once
    #: more with no tools advertised, after the tool budget was spent. A
    #: rescued success is not the same as an earned one (school-core-smt3).
    budget_fallback: bool = False

    def to_dict(self) -> dict:
        return asdict(self)

    def to_jsonl(self) -> str:
        return json.dumps(self.to_dict())


@dataclass
class RunRecord:
    """Aggregated record for an entire inner loop run."""
    bead_id: str = ""
    start_time: float = 0.0
    end_time: float = 0.0
    phases: list[PhaseRecord] = field(default_factory=list)
    total_tokens: int = 0
    total_cost_usd: float = 0.0
    success: bool = False
    escalated: bool = False

    def add_phase(self, phase: PhaseRecord) -> None:
        self.phases.append(phase)
        self.total_tokens += phase.tokens_in + phase.tokens_out
        self.total_cost_usd += phase.cost_usd

    def finalize(self, success: bool, escalated: bool = False) -> None:
        self.end_time = time.time()
        self.success = success
        self.escalated = escalated

    def to_dict(self) -> dict:
        return {
            "bead_id": self.bead_id,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "duration_seconds": round(self.end_time - self.start_time, 2),
            "total_tokens": self.total_tokens,
            "total_cost_usd": round(self.total_cost_usd, 4),
            "success": self.success,
            "escalated": self.escalated,
            "phase_count": len(self.phases),
            "phases": [p.to_dict() for p in self.phases],
        }

    def to_jsonl(self) -> str:
        return json.dumps(self.to_dict())


class RunRecorder:
    """Manages run records and JSONL emission."""

    def __init__(self, output_dir: str | Path = "data/run_records"):
        self.output_dir = Path(output_dir)
        self._current: Optional[RunRecord] = None

    def start_run(self, bead_id: str = "") -> RunRecord:
        """Start a new run record."""
        self._current = RunRecord(bead_id=bead_id, start_time=time.time())
        return self._current

    def record_phase(
        self,
        phase: str,
        *,
        model_used: str = "",
        tokens_in: int = 0,
        tokens_out: int = 0,
        cost_usd: float = 0.0,
        tool_calls: int = 0,
        read_tools_used: bool = False,
        tools_used: Optional[list[str]] = None,
        tool_outcomes: Optional[list[str]] = None,
        tool_paths: Optional[list[list[str]]] = None,
        retries: int = 0,
        success: bool = False,
        failure_reason: str = "",
        quality_score: float = 0.0,
        budget_fallback: bool = False,
        duration_seconds: float = 0.0,
    ) -> PhaseRecord:
        """Record a phase execution in the current run."""
        if self._current is None:
            self._current = RunRecord(start_time=time.time())

        record = PhaseRecord(
            phase=phase,
            bead_id=self._current.bead_id,
            model_used=model_used,
            start_time=time.time() - duration_seconds,
            end_time=time.time(),
            duration_seconds=duration_seconds,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=cost_usd,
            tool_calls=tool_calls,
            read_tools_used=read_tools_used,
            # Copied, not aliased: the transport reuses one list across
            # calls, so a record that held the live list would be rewritten
            # by the next phase (school-core-1vlj).
            tools_used=list(tools_used or []),
            tool_outcomes=list(tool_outcomes or []),
            # Copied one level DEEPER than the other two: each inner list is
            # one call's targets, and the sink reuses them across calls
            # (school-core-vkwt).
            tool_paths=[list(p) for p in (tool_paths or [])],
            retries=retries,
            success=success,
            failure_reason=failure_reason,
            quality_score=quality_score,
            budget_fallback=budget_fallback,
        )
        self._current.add_phase(record)
        return record

    def finalize_run(self, success: bool, escalated: bool = False) -> Optional[RunRecord]:
        """Finalize the current run and emit to JSONL."""
        if self._current is None:
            return None
        self._current.finalize(success, escalated)
        self._emit(self._current)
        run = self._current
        self._current = None
        return run

    def _emit(self, record: RunRecord) -> None:
        """Write the run record to a JSONL file."""
        try:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            bead = record.bead_id or "unknown"
            path = self.output_dir / f"{bead}.jsonl"
            with open(path, "a", encoding="utf-8") as f:
                f.write(record.to_jsonl() + "\n")
        except OSError:
            pass  # Best-effort; don't crash the run

    @property
    def current(self) -> Optional[RunRecord]:
        return self._current