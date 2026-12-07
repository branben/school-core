"""Tests for retry_loop.py — iteration/retry loop for inner loop phases."""

import pytest
from src.crew.retry_loop import (
    RetryLoop,
    PhaseResult,
    RepairPrompt,
    extract_failing_tests,
    format_validation_failure,
)


class TestPhaseResult:
    def test_to_dict(self):
        r = PhaseResult(phase="implement", success=True, output="ok", attempt=1)
        d = r.to_dict()
        assert d["phase"] == "implement"
        assert d["success"] is True
        assert d["attempt"] == 1

    def test_defaults(self):
        r = PhaseResult(phase="validate", success=False)
        assert r.error == ""
        assert r.tool_calls_made == 0


class TestRepairPrompt:
    def test_to_prompt_contains_error(self):
        rp = RepairPrompt(
            failed_phase="validate",
            error_summary="AssertionError: expected 42",
            attempt_number=1,
            max_attempts=3,
        )
        prompt = rp.to_prompt()
        assert "validate" in prompt
        assert "AssertionError" in prompt
        assert "attempt 1/3" in prompt

    def test_to_prompt_with_failing_tests(self):
        rp = RepairPrompt(
            failed_phase="validate",
            error_summary="test failed",
            failing_tests=["test_foo", "test_bar"],
            attempt_number=2,
            max_attempts=3,
        )
        prompt = rp.to_prompt()
        assert "test_foo" in prompt
        assert "test_bar" in prompt

    def test_to_prompt_with_previous_diff(self):
        rp = RepairPrompt(
            failed_phase="validate",
            error_summary="fail",
            previous_diff="- old\n+ new",
            attempt_number=1,
            max_attempts=3,
        )
        prompt = rp.to_prompt()
        assert "old" in prompt
        assert "new" in prompt

    def test_to_dict(self):
        rp = RepairPrompt(
            failed_phase="validate",
            error_summary="err",
            attempt_number=1,
            max_attempts=3,
        )
        d = rp.to_dict()
        assert d["failed_phase"] == "validate"
        assert d["attempt_number"] == 1


class TestRetryLoop:
    def test_run_phase_success(self):
        loop = RetryLoop(max_retries=3)
        result = loop.run_phase("implement", lambda: PhaseResult(
            phase="implement", success=True, output="done"
        ))
        assert result.success is True
        assert len(loop.history) == 1

    def test_run_phase_exception(self):
        loop = RetryLoop(max_retries=3)
        result = loop.run_phase("implement", lambda: (_ for _ in ()).throw(ValueError("boom")))
        assert result.success is False
        assert "ValueError" in result.error

    def test_run_phase_non_phase_result(self):
        loop = RetryLoop(max_retries=3)
        result = loop.run_phase("prime", lambda: "hello")
        assert result.success is True
        assert result.output == "hello"

    def test_should_retry_success(self):
        loop = RetryLoop(max_retries=3)
        result = PhaseResult(phase="validate", success=True)
        assert loop.should_retry(result) is False

    def test_should_retry_failed_under_limit(self):
        loop = RetryLoop(max_retries=3)
        result = PhaseResult(phase="validate", success=False, error="fail")
        loop.history.append(result)
        assert loop.should_retry(result) is True

    def test_should_retry_exhausted(self):
        loop = RetryLoop(max_retries=2)
        for i in range(2):
            r = PhaseResult(phase="validate", success=False, error="fail")
            loop.history.append(r)
        result = PhaseResult(phase="validate", success=False, error="fail")
        assert loop.should_retry(result) is False

    def test_build_repair_prompt(self):
        loop = RetryLoop(max_retries=3)
        result = PhaseResult(phase="validate", success=False, error="AssertionError: expected 42")
        loop.history.append(result)
        repair = loop.build_repair_prompt(result, previous_diff="- old\n+ new")
        assert repair.failed_phase == "validate"
        assert "AssertionError" in repair.error_summary
        assert repair.previous_diff == "- old\n+ new"

    def test_run_with_retry_success_first(self):
        loop = RetryLoop(max_retries=3)
        call_count = {"n": 0}

        def phase_fn():
            call_count["n"] += 1
            return PhaseResult(phase="validate", success=True, output="ok")

        result = loop.run_with_retry("validate", phase_fn)
        assert result.success is True
        assert call_count["n"] == 1

    def test_run_with_retry_success_after_failure(self):
        loop = RetryLoop(max_retries=3)
        call_count = {"n": 0}

        def phase_fn():
            call_count["n"] += 1
            if call_count["n"] == 1:
                return PhaseResult(phase="validate", success=False, error="fail")
            return PhaseResult(phase="validate", success=True, output="ok")

        result = loop.run_with_retry("validate", phase_fn)
        assert result.success is True
        assert call_count["n"] == 2

    def test_run_with_retry_exhausted(self):
        loop = RetryLoop(max_retries=2)
        call_count = {"n": 0}

        def phase_fn():
            call_count["n"] += 1
            return PhaseResult(phase="validate", success=False, error="always fails")

        result = loop.run_with_retry("validate", phase_fn)
        assert result.success is False
        assert "ESCALATED" in result.error
        assert call_count["n"] == 2

    def test_run_with_retry_repair_fn(self):
        loop = RetryLoop(max_retries=2)
        repairs = []

        def phase_fn():
            return PhaseResult(phase="validate", success=False, error="fail")

        def repair_fn(repair):
            repairs.append(repair)

        loop.run_with_retry("validate", phase_fn, repair_fn=repair_fn)
        assert len(repairs) == 1  # only called between retries, not after last

    def test_summary(self):
        loop = RetryLoop(max_retries=3)
        loop.run_phase("prime", lambda: PhaseResult(phase="prime", success=True))
        loop.run_phase("implement", lambda: PhaseResult(phase="implement", success=True))
        s = loop.summary()
        assert s["total_phases"] == 2
        assert s["successful"] == 2
        assert s["failed"] == 0


class TestExtractFailingTests:
    def test_pytest_failed(self):
        output = "FAILED tests/test_foo.py::test_bar - AssertionError\nFAILED tests/test_baz.py::test_qux - ValueError"
        tests = extract_failing_tests(output)
        assert len(tests) == 2
        assert "tests/test_foo.py::test_bar" in tests

    def test_empty(self):
        assert extract_failing_tests("") == []

    def test_jest(self):
        output = "✕ should render correctly\n✕ should handle errors"
        tests = extract_failing_tests(output)
        assert len(tests) == 2


class TestFormatValidationFailure:
    def test_basic(self):
        output = "Traceback (most recent call last):\n  File \"test.py\", line 1\nAssertionError: expected 42"
        result = format_validation_failure(output)
        assert "AssertionError" in result

    def test_empty(self):
        result = format_validation_failure("")
        assert result == ""

    def test_truncation(self):
        lines = [f"line {i}" for i in range(100)]
        output = "Traceback:\n" + "\n".join(lines)
        result = format_validation_failure(output, max_lines=10)
        assert len(result.splitlines()) <= 10