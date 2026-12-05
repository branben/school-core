#!/usr/bin/env python3
"""review_criteria.py — Review phase done criteria and quality scoring.

Defines what constitutes a successful review and how to score it.
Used by the inner loop Review phase to decide pass/fail.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional


@dataclass
class ReviewCheck:
    """A single review checklist item."""
    name: str
    weight: float
    passed: bool = False
    details: str = ""

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "weight": self.weight,
            "passed": self.passed,
            "details": self.details[:200],
        }


@dataclass
class ReviewResult:
    """Result of a code review with quality scoring."""
    checks: list[ReviewCheck] = field(default_factory=list)
    review_comments: list[str] = field(default_factory=list)

    @property
    def quality_score(self) -> float:
        """Weighted average of check results."""
        if not self.checks:
            return 0.0
        total_weight = sum(c.weight for c in self.checks)
        if total_weight == 0:
            return 0.0
        passed_weight = sum(c.weight for c in self.checks if c.passed)
        return passed_weight / total_weight

    @property
    def passed(self) -> bool:
        return self.quality_score >= 0.8

    def to_dict(self) -> dict:
        return {
            "quality_score": round(self.quality_score, 3),
            "passed": self.passed,
            "checks": [c.to_dict() for c in self.checks],
            "review_comments": self.review_comments[:20],
        }

    def summary(self) -> str:
        status = "PASS" if self.passed else "FAIL"
        return (
            f"Review: {status} (score={self.quality_score:.2f})\n"
            + "\n".join(
                f"  [{'x' if c.passed else ' '}] {c.name} (w={c.weight})"
                + (f" — {c.details}" if c.details else "")
                for c in self.checks
            )
        )


# Default review checklist with weights
DEFAULT_CHECKS = [
    ("compiles", 0.15, "Code compiles without errors"),
    ("tests_pass", 0.25, "All existing tests pass"),
    ("new_tests", 0.15, "New tests added for new functionality"),
    ("security_clean", 0.20, "No security issues (injection, secrets, etc.)"),
    ("matches_spec", 0.15, "Change matches the SPEC acceptance criteria"),
    ("style_clean", 0.10, "No style/lint violations"),
]


def create_review_result(
    *,
    compiles: bool = False,
    tests_pass: bool = False,
    new_tests: bool = False,
    security_clean: bool = True,
    matches_spec: bool = False,
    style_clean: bool = True,
    comments: Optional[list[str]] = None,
) -> ReviewResult:
    """Create a ReviewResult from individual check outcomes."""
    result = ReviewResult(review_comments=comments or [])
    for name, weight, _ in DEFAULT_CHECKS:
        passed = {
            "compiles": compiles,
            "tests_pass": tests_pass,
            "new_tests": new_tests,
            "security_clean": security_clean,
            "matches_spec": matches_spec,
            "style_clean": style_clean,
        }.get(name, False)
        result.checks.append(ReviewCheck(name=name, weight=weight, passed=passed))
    return result


def run_review_checks(
    *,
    compile_fn: Optional[Callable[[], bool]] = None,
    test_fn: Optional[Callable[[], bool]] = None,
    security_fn: Optional[Callable[[], bool]] = None,
    spec_matcher: Optional[Callable[[], bool]] = None,
    lint_fn: Optional[Callable[[], bool]] = None,
    has_new_tests: bool = False,
) -> ReviewResult:
    """Run review checks using provided check functions.

    Each function returns True if the check passes.
    Missing functions default to True (skip check).
    """
    compiles = compile_fn() if compile_fn else True
    tests_pass = test_fn() if test_fn else True
    security_clean = security_fn() if security_fn else True
    matches_spec = spec_matcher() if spec_matcher else True
    style_clean = lint_fn() if lint_fn else True

    return create_review_result(
        compiles=compiles,
        tests_pass=tests_pass,
        new_tests=has_new_tests,
        security_clean=security_clean,
        matches_spec=matches_spec,
        style_clean=style_clean,
    )