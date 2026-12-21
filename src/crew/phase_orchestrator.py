#!/usr/bin/env python3
"""phase_orchestrator.py — Wires crew modules into the 6-phase inner loop.

Coordinates BudgetEnvelope, RetryLoop, RunRecorder, review_criteria, and
executor.call_model(phase=...) so the full inner loop runs as one unit.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Optional

from src.crew.budget_envelope import BudgetEnvelope, BudgetExhausted
from src.crew.retry_loop import RetryLoop, PhaseResult, RepairPrompt
from src.crew.run_record import RunRecorder
from src.crew.review_criteria import create_review_result, ReviewResult


PHASES = ["prime", "plan", "implement", "validate", "review", "pr"]


class PhaseOrchestrator:
    """Orchestrates the 6-phase inner loop with budget, retry, and recording."""

    def __init__(
        self,
        transport=None,
        root=None,
        budget: Optional[BudgetEnvelope] = None,
        retry_loop: Optional[RetryLoop] = None,
        recorder: Optional[RunRecorder] = None,
        max_retries: int = 3,
        bead_id: str = "",
        review_parser: Optional[Callable[[str], ReviewResult]] = None,
        **kwargs: Any,
    ):
        self.transport = transport
        self.root = root
        self.budget = budget if budget is not None else BudgetEnvelope()
        self.retry_loop = retry_loop if retry_loop is not None else RetryLoop(max_retries=max_retries)
        self.recorder = recorder if recorder is not None else RunRecorder()
        self.max_retries = max_retries
        self.bead_id = bead_id
        self.review_parser = review_parser
        self.results: dict[str, Any] = {}
        self.repair_prompts: list[RepairPrompt] = []
        self.last_review_result: Optional[ReviewResult] = None
        self._current_phase: Optional[str] = None

    # Back-compat alias
    @property
    def retry(self):
        return self.retry_loop

    def run_phase(
        self,
        phase: str,
        prompt: str,
        *,
        agent_name: str = "coder",
        system_prompt: Optional[str] = None,
        timeout: Optional[int] = None,
        call_model_fn: Optional[Callable] = None,
        estimated_tokens: int = 1000,
        **kwargs: Any,
    ) -> PhaseResult:
        phase = phase.lower()
        self._current_phase = phase
        if call_model_fn is None:
            from src.crew.executor import call_model
            call_model_fn = call_model

        # budget check before calling
        if not self.budget.check_budget(phase, estimated_tokens):
            raise BudgetExhausted(
                f"Phase '{phase}' budget exceeded before call"
            )

        def _phase_fn():
            start = time.monotonic()
            # Zero the transport's tool counters before the call. The counters
            # are only written by complete_with_tools, so without this a phase
            # that routes elsewhere (A2A, or a plain call) would report the
            # PREVIOUS phase's traffic. A phase that makes no tool calls must
            # report 0, which is the truth.
            if self.transport is not None:
                try:
                    self.transport.last_tool_calls_made = 0
                    self.transport.last_read_tools_used = False
                except AttributeError:
                    pass
            try:
                out = call_model_fn(
                    agent_name,
                    prompt,
                    system_prompt=system_prompt,
                    timeout=timeout,
                    phase=phase,
                    transport=self.transport,
                    root=self.root,
                    **kwargs,
                )
                dur = time.monotonic() - start
                tokens = max(1, len(str(out)) // 4)
                tool_calls = (
                    getattr(self.transport, "last_tool_calls_made", 0)
                    if self.transport is not None else 0
                )
                read_tools_used = (
                    bool(getattr(self.transport, "last_read_tools_used", False))
                    if self.transport is not None else False
                )
                self.budget.charge(phase, tokens)
                self.recorder.record_phase(
                    phase,
                    model_used=getattr(self.transport, "model", "") if self.transport else "",
                    tokens_in=estimated_tokens,
                    tokens_out=tokens,
                    tool_calls=tool_calls,
                    read_tools_used=read_tools_used,
                    success=True,
                    duration_seconds=dur,
                )
                # Review criteria evaluation for the review phase.
                if phase == "review":
                    self.last_review_result = self._evaluate_review(str(out))
                return PhaseResult(
                    phase=phase, success=True, output=out,
                    duration_seconds=dur, tool_calls_made=tool_calls,
                )
            except Exception as exc:
                dur = time.monotonic() - start
                # Capture the traffic the FAILED phase actually made. The
                # counters are read HERE, in the exception path, because a phase
                # that raises mid-transport has still served several tool calls
                # (school-core-as12). Recording 0 understates precisely the runs
                # whose traffic matters most for diagnosis.
                tool_calls = (
                    getattr(self.transport, "last_tool_calls_made", 0)
                    if self.transport is not None else 0
                )
                read_tools_used = (
                    bool(getattr(self.transport, "last_read_tools_used", False))
                    if self.transport is not None else False
                )
                self.recorder.record_phase(
                    phase, success=False, failure_reason=str(exc),
                    duration_seconds=dur,
                    tool_calls=tool_calls,
                    read_tools_used=read_tools_used,
                )
                raise

        result = self.retry_loop.run_phase(phase, _phase_fn)
        # Phase-level retry on transient transport errors (one retry). This
        # keeps a single flaky model call from killing the whole 6-phase loop
        # while still surfacing persistent failures.
        if (not getattr(result, "success", True)
                and isinstance(getattr(result, "error", ""), str)
                and any(tok in result.error.lower()
                        for tok in ("transport", "truncated", "timeout",
                                    "timed out", "502", "503", "504",
                                    "bad gateway", "service unavailable"))):
            result = self.retry_loop.run_phase(phase, _phase_fn)
        self.results[phase] = result
        return result

    def _evaluate_review(self, output: str) -> ReviewResult:
        if self.review_parser is not None:
            try:
                return self.review_parser(output)
            except Exception:
                pass
        low = output.lower()
        # Default to passing unless explicit failure markers are present.
        failed = ("request changes" in low) or ("fail" in low) or ("reject" in low)
        approved = ("approve" in low) or ("pass" in low) or (not failed and len(output.strip()) > 0)
        passed = (not failed) and (approved or len(output.strip()) > 0)
        return create_review_result(
            compiles=passed,
            tests_pass=passed,
            security_clean=True,
            matches_spec=passed,
            style_clean=True,
            new_tests=False,
        )

    def run_with_retry(self, phase, phase_fn, *args, **kwargs):
        return self.retry_loop.run_with_retry(phase, phase_fn, *args, **kwargs)

    def charge_budget(self, phase, tokens):
        return self.budget.charge(phase, tokens)

    def check_budget(self, phase, estimated_tokens=0):
        return self.budget.check_budget(phase, estimated_tokens)

    def record_phase(self, *args, **kwargs):
        return self.recorder.record_phase(*args, **kwargs)

    def finalize_run(self, success=True, escalated=False):
        return self.recorder.finalize_run(success=success, escalated=escalated)

    def start_run(self, bead_id=None):
        bid = bead_id if bead_id is not None else self.bead_id
        self.bead_id = bid
        return self.recorder.start_run(bead_id=bid)

    def build_repair_prompt(self, result, **kwargs):
        rp = self.retry_loop.build_repair_prompt(result, **kwargs)
        self.repair_prompts.append(rp)
        return rp

    def run_all_phases(self, task, *, bead_id=None, agent_name="coder",
                       system_prompt=None, phases=None, loop_back: bool = True):
        if bead_id is not None:
            self.bead_id = bead_id
        self.start_run(bead_id=self.bead_id)
        seq = phases or list(PHASES)
        all_ok = True
        escalated = False
        # Implement retry loop-back for validate/review failures.
        implement_prompt = task if isinstance(task, str) else str(task)
        max_attempts = self.max_retries
        attempt = 0
        while attempt < max_attempts:
            attempt += 1
            self.results = {}
            all_ok = True
            for phase in seq:
                prompt = implement_prompt if phase == "implement" else (task if isinstance(task, str) else str(task))
                # Feed repair prompt into implement on retry.
                if phase == "implement" and attempt > 1 and self.repair_prompts:
                    rp = self.repair_prompts[-1]
                    prompt = implement_prompt + "\n\n" + rp.to_prompt()
                try:
                    res = self.run_phase(phase, prompt, agent_name=agent_name,
                                        system_prompt=system_prompt)
                    if not getattr(res, "success", True):
                        all_ok = False
                        # Validate failure -> build repair prompt, retry implement.
                        if phase == "validate" and loop_back and attempt < max_attempts:
                            self.build_repair_prompt(res)
                            break
                        # Review failure -> loop back to implement.
                        if phase == "review" and loop_back and attempt < max_attempts:
                            if self.last_review_result is not None and not self.last_review_result.passed:
                                self.build_repair_prompt(res)
                                break
                except Exception:
                    all_ok = False
                    if phase in ("validate", "review") and loop_back and attempt < max_attempts:
                        # Build a repair prompt from a synthetic result.
                        synthetic = PhaseResult(phase=phase, success=False, error="phase failed")
                        self.build_repair_prompt(synthetic)
                        break
                    # For other phases, stop.
                    break
            else:
                # Completed all phases without break.
                # Check review passed.
                if self.last_review_result is not None and not self.last_review_result.passed and loop_back and attempt < max_attempts:
                    synthetic = PhaseResult(phase="review", success=False, error="review failed")
                    self.build_repair_prompt(synthetic)
                    all_ok = False
                    continue
                break
            # If we broke out (failure), loop to retry.
            continue
        else:
            escalated = True
            all_ok = False

        self.finalize_run(success=all_ok, escalated=escalated)
        return self.results

    # Alias expected by some callers/tests
    def run_inner_loop(self, *args, **kwargs):
        return self.run_all_phases(*args, **kwargs)


__all__ = ["PhaseOrchestrator", "PHASES"]
