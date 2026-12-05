#!/usr/bin/env python3
"""retry_loop.py — Iteration/retry loop for inner loop phases.

Provides a bounded retry mechanism that feeds phase failure output back to
the implementation phase. Used by the inner loop orchestrator to handle
validation failures, review rejections, and other recoverable errors.

Design:
- Each phase (Prime, Plan, Implement, Validate, Review, PR) can fail.
- On failure, the error is captured as a structured RepairPrompt.
- The RepairPrompt is fed back to Implement (or the relevant phase) for retry.
- After max_retries, the loop escalates (produces partial PR with marker).

Usage:
    from src.crew.retry_loop import RetryLoop, PhaseResult, RepairPrompt

    loop = RetryLoop(max_retries=3)
    result = loop.run_phase("implement", implement_fn, context)
    if not result.success:
        repair = loop.build_repair_prompt(result)
        # feed repair to next implement attempt
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional


@dataclass
class PhaseResult:
    """Result of running a single inner loop phase."""

    phase: str
    success: bool
    output: Any = None
    error: str = ""
    duration_seconds: float = 0.0
    attempt: int = 1
    tool_calls_made: int = 0
    tokens_used: int = 0

    def to_dict(self) -> dict:
        return {
            "phase": self.phase,
            "success": self.success,
            "error": self.error,
            "duration_seconds": round(self.duration_seconds, 2),
            "attempt": self.attempt,
            "tool_calls_made": self.tool_calls_made,
            "tokens_used": self.tokens_used,
        }


@dataclass
class RepairPrompt:
    """Structured repair context fed back to Implement on failure."""

    failed_phase: str
    error_summary: str
    failing_tests: list[str] = field(default_factory=list)
    error_output: str = ""
    previous_diff: str = ""
    attempt_number: int = 1
    max_attempts: int = 3

    def to_prompt(self) -> str:
        """Render as a prompt string for the model."""
        parts = [
            f"## Repair Required (attempt {self.attempt_number}/{self.max_attempts})",
            f"",
            f"The previous implementation failed during the **{self.failed_phase}** phase.",
            f"",
            f"### Error",
            f"```",
            self.error_summary[:2000],
            f"```",
        ]
        if self.failing_tests:
            parts.extend([
                f"",
                f"### Failing Tests",
            ])
            for t in self.failing_tests[:10]:
                parts.append(f"- {t}")
        if self.error_output:
            parts.extend([
                f"",
                f"### Full Error Output",
                f"```",
                self.error_output[:3000],
                f"```",
            ])
        if self.previous_diff:
            parts.extend([
                f"",
                f"### Previous Diff (for reference)",
                f"```diff",
                self.previous_diff[:3000],
                f"```",
            ])
        parts.extend([
            f"",
            f"### Instructions",
            f"Fix the issue described above. Read the relevant code first, then emit a corrected unified diff.",
            f"Do not repeat the same approach if it failed. Try a different strategy.",
        ])
        return "\n".join(parts)

    def to_dict(self) -> dict:
        return {
            "failed_phase": self.failed_phase,
            "error_summary": self.error_summary[:500],
            "failing_tests": self.failing_tests[:10],
            "attempt_number": self.attempt_number,
            "max_attempts": self.max_attempts,
        }


class RetryLoop:
    """Bounded retry loop for inner loop phases.

    Manages retries for a single phase or a chain of phases.
    On failure, builds a RepairPrompt that can be fed back to Implement.
    """

    def __init__(self, max_retries: int = 3, backoff_seconds: float = 0.0):
        self.max_retries = max(1, max_retries)
        self.backoff_seconds = backoff_seconds
        self.history: list[PhaseResult] = []
        self.repair_prompts: list[RepairPrompt] = []

    def run_phase(
        self,
        phase: str,
        phase_fn: Callable[..., PhaseResult],
        *args: Any,
        **kwargs: Any,
    ) -> PhaseResult:
        """Run a phase function and record the result.

        phase_fn should return a PhaseResult or raise an exception.
        """
        start = time.monotonic()
        try:
            result = phase_fn(*args, **kwargs)
            if not isinstance(result, PhaseResult):
                result = PhaseResult(
                    phase=phase,
                    success=True,
                    output=result,
                    duration_seconds=time.monotonic() - start,
                )
            result.phase = phase
            result.duration_seconds = time.monotonic() - start
            self.history.append(result)
            return result
        except Exception as exc:
            result = PhaseResult(
                phase=phase,
                success=False,
                error=f"{type(exc).__name__}: {exc}",
                duration_seconds=time.monotonic() - start,
            )
            self.history.append(result)
            return result

    def should_retry(self, result: PhaseResult) -> bool:
        """Check if a failed phase should be retried."""
        if result.success:
            return False
        # Count how many times this phase has been attempted
        attempts = sum(1 for r in self.history if r.phase == result.phase)
        return attempts < self.max_retries

    def build_repair_prompt(
        self,
        result: PhaseResult,
        *,
        previous_diff: str = "",
        failing_tests: Optional[list[str]] = None,
    ) -> RepairPrompt:
        """Build a RepairPrompt from a failed phase result."""
        # Extract failing test names from error output
        tests = failing_tests or []
        if not tests and result.error:
            # Try to extract test names from error text
            for line in result.error.splitlines():
                if "FAILED" in line or "FAIL" in line:
                    tests.append(line.strip()[:100])

        attempts = sum(1 for r in self.history if r.phase == result.phase)
        prompt = RepairPrompt(
            failed_phase=result.phase,
            error_summary=result.error,
            failing_tests=tests,
            error_output=result.error,
            previous_diff=previous_diff,
            attempt_number=attempts,
            max_attempts=self.max_retries,
        )
        self.repair_prompts.append(prompt)
        return prompt

    def run_with_retry(
        self,
        phase: str,
        phase_fn: Callable[..., PhaseResult],
        repair_fn: Optional[Callable[[RepairPrompt], None]] = None,
        *args: Any,
        **kwargs: Any,
    ) -> PhaseResult:
        """Run a phase with automatic retry on failure.

        If phase_fn returns a failed PhaseResult, builds a RepairPrompt,
        optionally calls repair_fn to apply the repair, and retries.
        """
        last_result = None
        for attempt in range(1, self.max_retries + 1):
            result = self.run_phase(phase, phase_fn, *args, **kwargs)
            last_result = result

            if result.success:
                return result

            if attempt < self.max_retries:
                repair = self.build_repair_prompt(result)
                if repair_fn is not None:
                    repair_fn(repair)
                if self.backoff_seconds > 0:
                    time.sleep(self.backoff_seconds)

        # Escalated: all retries exhausted
        if last_result is not None:
            last_result.error = (
                f"ESCALATED after {self.max_retries} attempts: {last_result.error}"
            )
        return last_result

    def summary(self) -> dict:
        """Return a summary of all phase runs."""
        return {
            "total_phases": len(self.history),
            "successful": sum(1 for r in self.history if r.success),
            "failed": sum(1 for r in self.history if not r.success),
            "retries": len(self.repair_prompts),
            "phases": [r.to_dict() for r in self.history],
        }


def extract_failing_tests(error_output: str) -> list[str]:
    """Extract test names from error output (pytest, jest, etc.)."""
    tests = []
    for line in error_output.splitlines():
        line = line.strip()
        # pytest: "FAILED tests/test_foo.py::test_bar - AssertionError"
        if line.startswith("FAILED "):
            test_name = line.split(" - ")[0].replace("FAILED ", "").strip()
            tests.append(test_name)
        # jest: "✕ test name"
        elif line.startswith("✕ ") or line.startswith("✗ "):
            tests.append(line[2:].strip())
        # generic: lines containing "FAIL" or "Error"
        elif "FAIL" in line and "::" in line:
            tests.append(line.split("::")[-1].strip()[:80])
    return tests[:20]


def format_validation_failure(
    test_output: str,
    *,
    max_lines: int = 50,
) -> str:
    """Format test failure output for inclusion in a repair prompt."""
    lines = test_output.splitlines()
    # Keep the most relevant lines: failures, errors, tracebacks
    relevant = []
    in_traceback = False
    for line in lines:
        if "Traceback" in line or "Error" in line or "FAIL" in line:
            in_traceback = True
        if in_traceback:
            relevant.append(line)
            if len(relevant) >= max_lines:
                break
        elif "passed" in line.lower() or "failed" in line.lower():
            relevant.append(line)
    if not relevant:
        relevant = lines[-max_lines:]
    return "\n".join(relevant[:max_lines])