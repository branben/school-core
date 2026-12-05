#!/usr/bin/env python3
"""budget_envelope.py — Token/cost budget enforcement for the inner loop.

Wraps model calls with per-phase and total budget tracking.
Enforces limits: warn at 80%, fail at 100%.

Per-phase budgets (tokens):
  Prime:     5,000
  Plan:     10,000
  Implement: 50,000
  Validate:  5,000
  Review:   10,000
  PR:        5,000
  Total:   100,000 (default)
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional


# Default per-phase token budgets
DEFAULT_PHASE_BUDGETS: dict[str, int] = {
    "prime": 5_000,
    "plan": 10_000,
    "implement": 50_000,
    "validate": 5_000,
    "review": 10_000,
    "pr": 5_000,
}

DEFAULT_TOTAL_BUDGET = 100_000
WARN_THRESHOLD = 0.8


class BudgetExhausted(Exception):
    """Raised when the budget is exhausted."""
    pass


@dataclass
class PhaseBudget:
    """Budget tracking for a single phase."""
    phase: str
    budget_tokens: int
    used_tokens: int = 0
    warned: bool = False

    @property
    def remaining(self) -> int:
        return max(0, self.budget_tokens - self.used_tokens)

    @property
    def utilization(self) -> float:
        if self.budget_tokens == 0:
            return 1.0
        return self.used_tokens / self.budget_tokens

    def to_dict(self) -> dict:
        return {
            "phase": self.phase,
            "budget": self.budget_tokens,
            "used": self.used_tokens,
            "remaining": self.remaining,
            "utilization": round(self.utilization, 3),
        }


@dataclass
class BudgetEnvelope:
    """Wraps model calls with budget tracking and enforcement."""

    phase_budgets: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_PHASE_BUDGETS))
    total_budget: int = DEFAULT_TOTAL_BUDGET
    _phase_usage: dict[str, PhaseBudget] = field(default_factory=dict)
    _total_used: int = 0
    _warnings: list[str] = field(default_factory=list)

    def __post_init__(self):
        for phase, budget in self.phase_budgets.items():
            self._phase_usage[phase] = PhaseBudget(phase=phase, budget_tokens=budget)

    def _ensure_phase(self, phase: str) -> PhaseBudget:
        if phase not in self._phase_usage:
            self._phase_usage[phase] = PhaseBudget(
                phase=phase,
                budget_tokens=self.phase_budgets.get(phase, 5_000),
            )
        return self._phase_usage[phase]

    def charge(self, phase: str, tokens: int) -> None:
        """Charge tokens to a phase and total budget.

        Raises BudgetExhausted if either budget is exceeded.
        Emits a warning (stored) if utilization exceeds WARN_THRESHOLD.
        """
        if tokens < 0:
            raise ValueError("tokens must be non-negative")
        phase_budget = self._ensure_phase(phase)

        # Check phase budget
        if phase_budget.used_tokens + tokens > phase_budget.budget_tokens:
            raise BudgetExhausted(
                f"Phase '{phase}' budget exhausted: "
                f"{phase_budget.used_tokens + tokens} > {phase_budget.budget_tokens}"
            )

        # Check total budget
        if self._total_used + tokens > self.total_budget:
            raise BudgetExhausted(
                f"Total budget exhausted: "
                f"{self._total_used + tokens} > {self.total_budget}"
            )

        phase_budget.used_tokens += tokens
        self._total_used += tokens

        # Warn at threshold (phase level)
        if not phase_budget.warned and phase_budget.utilization >= WARN_THRESHOLD:
            msg = (
                f"WARNING: Phase '{phase}' at {phase_budget.utilization:.0%} "
                f"of budget ({phase_budget.used_tokens}/{phase_budget.budget_tokens})"
            )
            self._warnings.append(msg)
            phase_budget.warned = True

        # Warn at threshold (total level)
        if (self.total_utilization >= WARN_THRESHOLD
                and not any("total" in w.lower() for w in self._warnings)):
            msg = (
                f"WARNING: Total budget at {self.total_utilization:.0%} "
                f"({self._total_used}/{self.total_budget})"
            )
            self._warnings.append(msg)

        if self.total_utilization >= WARN_THRESHOLD and not any(
            "total" in w.lower() for w in self._warnings[-1:]
        ):
            pass  # Only warn once per phase for total

    def check_budget(self, phase: str, estimated_tokens: int = 0) -> bool:
        """Check if a charge would fit without actually charging."""
        phase_budget = self._ensure_phase(phase)
        if phase_budget.used_tokens + estimated_tokens > phase_budget.budget_tokens:
            return False
        if self._total_used + estimated_tokens > self.total_budget:
            return False
        return True

    @property
    def total_used(self) -> int:
        return self._total_used

    @property
    def total_remaining(self) -> int:
        return max(0, self.total_budget - self._total_used)

    @property
    def total_utilization(self) -> float:
        if self.total_budget == 0:
            return 1.0
        return self._total_used / self.total_budget

    @property
    def warnings(self) -> list[str]:
        return list(self._warnings)

    def wrap_call(
        self,
        phase: str,
        call_fn: Callable[..., Any],
        *args: Any,
        token_estimator: Optional[Callable[[Any], int]] = None,
        **kwargs: Any,
    ) -> Any:
        """Wrap a model call with budget tracking.

        call_fn is invoked, and its result is charged to the budget.
        token_estimator estimates tokens from the result (default: len/4).
        """
        if token_estimator is None:
            token_estimator = lambda r: len(str(r)) // 4 if r else 0

        result = call_fn(*args, **kwargs)
        tokens = token_estimator(result)
        self.charge(phase, tokens)
        return result

    def summary(self) -> dict:
        """Return a summary of budget usage."""
        return {
            "total_budget": self.total_budget,
            "total_used": self._total_used,
            "total_remaining": self.total_remaining,
            "total_utilization": round(self.total_utilization, 3),
            "phases": {
                name: pb.to_dict() for name, pb in self._phase_usage.items()
            },
            "warnings": self._warnings,
        }

    def reset(self) -> None:
        """Reset all budget tracking."""
        self._phase_usage.clear()
        self._total_used = 0
        self._warnings.clear()
        for phase, budget in self.phase_budgets.items():
            self._phase_usage[phase] = PhaseBudget(phase=phase, budget_tokens=budget)