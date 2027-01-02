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
from src.crew.tool_metrics import ToolCallMetrics
from src.crew import read_before_write


PHASES = ["prime", "plan", "implement", "validate", "review", "pr"]


def _model_of(metrics, transport) -> str:
    """The model that served a phase, from the source that actually knows.

    The per-call sink first: `call_model` builds a transport UNDERNEATH this
    orchestrator whenever none was configured, so `self.transport` is None on
    the normal path and reading it alone records a blank model for real,
    traced traffic (school-core-smt3). The transport is the fallback for a
    caller that supplied one; `""` then means "not recorded".
    """
    name = getattr(metrics, "model_used", "") if metrics is not None else ""
    if name:
        return str(name)
    if transport is None:
        return ""
    return str(getattr(transport, "model", "") or "")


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
            # Per-ATTEMPT sink, created here and not outside: a retry must not
            # be able to report the previous attempt's traffic. The transport
            # writes this call's counts into it, so the numbers survive a raise
            # and are visible even when the transport was built underneath us
            # by call_model (school-core-fosu).
            metrics = ToolCallMetrics()
            # Zero the transport's tool counters before the call. The counters
            # are only written by complete_with_tools, so without this a phase
            # that routes elsewhere (A2A, or a plain call) would report the
            # PREVIOUS phase's traffic. A phase that makes no tool calls must
            # report 0, which is the truth.
            if self.transport is not None:
                try:
                    self.transport.last_tool_calls_made = 0
                    self.transport.last_read_tools_used = False
                    # Reassigned, never cleared in place: a run record
                    # that captured the previous phase's sequence holds
                    # its own copy (school-core-1vlj).
                    self.transport.last_tools_used = []
                    # Same reassignment rule, and the same hazard this whole
                    # block exists to close: the outcomes are a PARALLEL list
                    # to the sequence, so a phase that makes no tool calls
                    # must report NO outcomes rather than the previous
                    # phase's (school-core-1vlj).
                    self.transport.last_tool_outcomes = []
                    # `last_usage` is written by the transport on every
                    # exchange and SURVIVES across calls on a reused transport,
                    # so the failure path's fallback below would re-report the
                    # previous phase's token counts for a phase that failed
                    # before the upstream answered -- traffic already counted
                    # once, inflating the run totals (greptile P2, #212).
                    # Cleared here, the fallback reads THIS attempt's usage, or
                    # nothing.
                    self.transport.last_usage = None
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
                    metrics=metrics,
                    **kwargs,
                )
                dur = time.monotonic() - start
                tokens = max(1, len(str(out)) // 4)
                (tool_calls, read_tools_used,
                 tools_used,
                 tool_outcomes) = self._phase_tool_metrics(metrics)
                self.budget.charge(phase, tokens)
                # The read-before-implement rule, enforced HERE instead of in
                # the prompt that states it (phase_prompts.py:110-111). The
                # rule is a sentence to the model, and a sentence is not a
                # gate: nothing rejected a phase that reached for the pen
                # without looking. The input is the recorded call sequence,
                # so this is decidable without a model and without the
                # gateway (school-core-1vlj, AC-3).
                gate_reason = read_before_write.violation(
                    tools_used, tool_outcomes)
                success = gate_reason is None
                self.recorder.record_phase(
                    phase,
                    model_used=_model_of(metrics, self.transport),
                    tokens_in=int((getattr(metrics, "usage", None) or {})
                                  .get("prompt_tokens") or estimated_tokens),
                    tokens_out=tokens,
                    tool_calls=tool_calls,
                    read_tools_used=read_tools_used,
                    tools_used=tools_used,
                    tool_outcomes=tool_outcomes,
                    success=success,
                    failure_reason=gate_reason or "",
                    duration_seconds=dur,
                    budget_fallback=bool(
                        getattr(metrics, "budget_fallback", False)),
                )
                if not success:
                    # ONE construction site, and it knows the truth. The same
                    # reason goes to the phase result and to the run record,
                    # so two artifacts of one event cannot disagree about
                    # whether the rule was broken (school-core-pffo).
                    return PhaseResult(
                        phase=phase, success=False, output=out,
                        error=gate_reason,
                        duration_seconds=dur, tool_calls_made=tool_calls,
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
                # Capture the traffic the FAILED phase actually made. The counts
                # are read HERE, in the exception path, because a phase that
                # raises mid-transport has still served several tool calls
                # (school-core-as12). Recording 0 understates precisely the runs
                # whose traffic matters most for diagnosis.
                (tool_calls, read_tools_used,
                 tools_used,
                 tool_outcomes) = self._phase_tool_metrics(metrics)
                # The failed phase must also say WHICH model failed and what it
                # cost. `model_used` was written only on the success path, so
                # every failure in every run record was blank - and a blank
                # field answers nothing, so the next investigation cross-tabbed
                # "failure" against "has a model name" and learned only that
                # failures are failures (school-core-smt3). The transport knows
                # the usage of its last exchange; use it.
                # The sink is the only source that survives a transport built
                # UNDERNEATH this orchestrator - which is the normal case, so
                # reading `self.transport` alone left the field blank in
                # production as well as in tests.
                # Clear transport last_usage so we read THIS attempt's usage, not a previous phase's
                self.transport.last_usage = None
                usage = (getattr(metrics, "usage", None)
                         or getattr(self.transport, "last_usage", None) or {})
                try:
                    tokens_in = int(usage.get("prompt_tokens")
                                    or estimated_tokens)
                    tokens_out = int(usage.get("completion_tokens") or 0)
                except (AttributeError, TypeError, ValueError):
                    tokens_in, tokens_out = estimated_tokens, 0
                self.recorder.record_phase(
                    phase, success=False, failure_reason=str(exc),
                    duration_seconds=dur,
                    model_used=_model_of(metrics, self.transport),
                    tokens_in=tokens_in,
                    tool_outcomes=tool_outcomes,
                    tokens_out=tokens_out,
                    tool_calls=tool_calls,
                    read_tools_used=read_tools_used,
                    tools_used=tools_used,
                )
                # Build the failed result HERE, where the counters are known,
                # and RETURN it. The retry loop constructs its own failure
                # result (src/crew/retry_loop.py:159-167) with no knowledge of
                # the transport, so it filled tool_calls_made=0 - the record
                # said 14-17 while the result handed to the caller said 0. Two
                # artifacts of ONE event, disagreeing, and nothing compared them
                # (school-core-pffo). One construction site, and it knows the
                # truth. The error string is byte-identical to the one
                # retry_loop builds, so the transient-retry check below and
                # every consumer see no change.
                return PhaseResult(
                    phase=phase, success=False,
                    error=f"{type(exc).__name__}: {exc}",
                    duration_seconds=dur,
                    tool_calls_made=tool_calls,
                )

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

    def _phase_tool_metrics(
        self, metrics: ToolCallMetrics
    ) -> tuple[int, bool, list[str], list[str]]:
        """The tool-call count and call ORDER for the call that just ran.

        The per-call sink wins once a transport has written to it: it is the
        only source that survives both a raising call and a transport this
        orchestrator does not hold. A model seam that never reaches a transport
        - a stub in a test, or an A2A route - leaves the sink unclaimed
        (``recorded`` stays False), and the transport's legacy attribute, zeroed
        before the call, is then the fallback. Keeping both is deliberate: the
        sink is the authoritative reader, the attribute is the back-compat one,
        and ``recorded`` is what distinguishes them.

        The sequence is returned as a COPY. The transport reuses ONE list
        across every call it serves, so handing the live list to a run record
        would let a later phase rewrite an earlier phase's evidence
        (school-core-1vlj).
        """
        if metrics.recorded:
            return (metrics.tool_calls, metrics.read_tools_used,
                    list(metrics.tools_used),
                    list(metrics.tool_outcomes))
        if self.transport is not None:
            last_tool_outcomes = getattr(self.transport, "last_tool_outcomes", None)
            return (
                int(getattr(self.transport, "last_tool_calls_made", 0) or 0),
                bool(getattr(self.transport, "last_read_tools_used", False)),
                list(getattr(self.transport, "last_tools_used", []) or []),
                list(last_tool_outcomes) if last_tool_outcomes is not None else [],
            )
        return 0, False, [], []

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
