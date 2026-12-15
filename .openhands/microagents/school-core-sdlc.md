---
name: school-core-sdlc
description: House SDLC contract for any agent working in this repo (OpenHands, Claude Code, Codex, or the school-core crew).
triggers:
  - sdlc
  - school-core
  - bead
  - pull request
  - implement
  - review
---

# School Core SDLC contract

You are working in `branben/school-core`. **You are not the judge.** School Core's review
spine (two-judge review + verify gate) decides whether your PR ships. Do not self-approve,
and do not weaken a gate to make your own work look green.

## 1. Work a bead, not a vibe

- Every change starts from a bead id. `bd show <id>` — if `bd` is not on PATH, the issue text
  you were handed carries the same contract.
- The bead's `## Acceptance Criteria` is the contract. Bugs also need
  `## Steps to Reproduce`.
- A task with no bead id is not ready to start. Say so instead of inventing scope.

## 2. Branching

- Name the branch after the bead so branch and PR body agree:
  `fix/<bead-id>-<slug>` (e.g. `fix/school-core-3e5w-pr-publisher-fail-open`).
- Never commit the `orca` submodule pointer. It is pre-existing dirt; leave it alone.
- Never force-push. No `--force` against any remote.

## 3. TDD, in this order

- Failing test FIRST, and watch it fail **for the right reason** (RED), then make it pass
  (GREEN). A test that passes before your fix proves nothing.
- New source files need tests: `.venv/bin/python scripts/check_tdd.py` enforces this.
- Match the surrounding style. No new dependency without a stated reason.

## 4. Verify with the command that matters

```
.venv/bin/python -m pytest -q -m "not live" --durations=20 -n auto
```

- `nix develop` is the maintainer's box; the sandbox uses the venv built by
  `.openhands/setup.sh`.
- Tests marked `live` are deliberately excluded from the normal suite. Do not re-enable
  them, and never deselect your own new test to get green.
- If the suite hangs, re-run with `--timeout=120` and report the hang. Do not deselect
  broadly to hide it.

## 5. The PR body carries the evidence

In this order:

1. Bead id.
2. What changed, in one sentence.
3. **Measured** evidence: the command you ran and its real output (counts, exit code).
   A claim you did not execute does not belong in this section.
4. What this change explicitly does **not** fix.
5. The commit SHA.

## 6. Respect what the loop already decided

- The coder role is pinned to a provider that was probed live. Do not re-pin a role to a
  provider you have not measured. Measure with a production-shaped request
  (`max_tokens: 4096`, temperature 0.3) — a small-token probe hides 402s and expired pools.
- Dead providers are recorded in `~/.hermes/fleet/model-probe.json`. Treat that file as
  evidence, not folklore.
- `REVIEW_RUN_VERIFY_GATE` stays enabled. If a gate blocks your fix, provide the missing
  thing; do not weaken the gate.

## 7. Escalate, don't stall

- If you cannot finish, leave the bead open and open a PR that states exactly what is
  blocked and what the next agent must do. A blocked bead with evidence beats a silent
  no-op, and beats a fake green.
