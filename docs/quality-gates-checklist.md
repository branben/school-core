# Quality gates checklist

The canonical review checklist for school-core. The `code-quality-gates` skill
names it — but that skill lives **outside this repo**, at
`~/.hermes/profiles/lucas/skills/school-core/code-quality-gates/SKILL.md:48`
(`Canonical artifact: docs/quality-gates-checklist.md`), so the citation is not
resolvable from a clone. `config/profiles/student-reviewer/SOUL.md:6` promises
"Apply Fagan Inspection — systematic, checklist-driven review" — a *conceptual*
reference, **not** a citation of this file. Corrected 2026-10-25: an earlier
version claimed SOUL.md cited this artifact. It does not, and neither reference
was read by the reviewer before this file existed.

**How to use it.** A reviewer walks these in order against the diff. A writer walks
them before claiming "the gates passed". Each item is a *question with a checkable
answer* — not advice.

---

## 0. The failures that produce a green gate over broken code

Check these FIRST; everything below is secondary. Each is a mechanism that has
actually shipped a defect with CI green. (An earlier revision of this file said
"the only two mechanisms" — that was an overclaim. There are four.)

**A. Green by absence.** A gate passed because it had *zero coverage of the surface
that changed*, not because the surface was correct.
- Ask: *which* test exercised this code path? Name the file and the scenario.
- If the answer is "the suite is green" without a named test, treat it as untested.
- Python-native tells: a new line carrying `# pragma: no cover`; a failing test
  decorated `@pytest.mark.skip` / `@pytest.mark.xfail`; a `conftest.py` fixture
  that stubs the thing under test; an assertion that asserts nothing.
- Real case (Rust SDK, recorded for contrast): a conformance baseline with
  `server: []` — the extension suite passed because it contained no scenarios for
  the extension.

**B. A gate that CRASHED is recorded as a pass.** The reviewer did not review; the
record says it did.
- Any path that catches an exception and returns a clean result is a candidate.
- Python-native tells: `except Exception: return OK` with no marker; a retry or
  fallback prompt rebuilt inline that drops its context blocks; a `try/except`
  around a gate whose failure branch returns the success value.
- The marker must be machine-readable AND consumed — a flag the *acceptance*
  calculation reads. An unread flag is decoration.
- Real case (school-core): a lens that raised returned `PASS, findings=[],
  parse_failed=False`, and `src/core/acceptance.py::derive_acceptance` computes
  `accepted = ... and not parse_failed`, so an unmarked crash fed an **approving
  vote** for work nobody reviewed. Fixed 2026-10-25; pinned by
  `tests/test_lens_parse_fail_open.py::TestLensCrashIsNotAnApproval`.

**C. Suppression that disables the gate.** The check was correct and was silenced.
- CRITICAL: blanket or module-wide suppressions — `# type: ignore` covering a whole
  module, `# pylint: disable=...` at file scope, `# noqa` **without a reason**.
- CRITICAL: a suppression added in the same PR as the code it hides, when the
  reason is absent or does not name a real gap.
- NOT a defect: a targeted `# noqa` / `# type: ignore` **with a reason** naming a
  real gap, plus a follow-up bead. That is the skill's own documented remedy
  (`code-quality-gates/SKILL.md:313-314`, `:323-326`) — *"the gate going green is
  not the goal."* Check the bead exists.
- Rust SDK case (different repo): `#![allow(dead_code)]` at crate root defeated
  `clippy -D warnings` and hid a dead validator.

**D. A gate that was never wired.** The most common one, and the skill's own first
rule — an earlier revision of this file omitted it.
- **Do not claim a gate ran if it is not wired.** `code-quality-gates/SKILL.md`
  rule 1 and rule 3: as of 2026-10-24 the L0 local gate is **unwired** —
  `.beads/hooks/l0-gate.sh` does not exist and `.beads/hooks/pre-commit` chains
  nothing. Before citing L0 as a reason a commit is safe, re-run the six checks in
  the skill.

---

## 1. Correctness

- [ ] **Every error path is reachable.** Is there a branch that cannot be taken?
- [ ] **A function returning `None` to signal failure is not caught by
      `except Exception`.** If a write of *gate evidence* can return `None`, the
      caller's `except` will not fire and the failure is swallowed. Ask what reads
      that record later.
- [ ] **A constraint read from shared config is applied in EVERY branch** that
      builds the command. A conditional pin is not a pin — grep each branch and
      assert it in each mode.
- [ ] **Silently-dropped arguments.** A model/library that ignores unknown kwargs
      (e.g. pydantic without `populate_by_name`) fails open: print the constructed
      object and confirm the field is what you set, not the inverse.

## 2. Gates and their labels

- [ ] **Gate on the finding's CLASS, not the verdict string.** A fail-closed
      fallback can return `PASS` by design, so a `verdict == "FAIL"` check is
      bypassed by a crash.
- [ ] **A severity LABEL set by the producer must be the label the consumer gates
      on.** Run the producer's real output through the consumer's predicate and
      print it. A mismatch makes the gate unreachable while the suite stays green.
- [ ] **A gate returning `None` is a soft-skip, not a pass.** "No result" and
      "passed" must be distinguishable downstream.
- [ ] **Every claimed defect cites the test that goes RED→GREEN, and the spec line
      it violates.** No test, no commit. A test written *after* the fix and passing
      on arrival proves nothing about the original defect.
      **This is about a claimed DEFECT, not about every changed file.** A docs-only
      or config-only PR needs no test: `scripts/review_gate.py:56-62` (`NO_TEST_NEEDED`)
      exempts `*.md`, `docs/*`, `*.txt`, `*.rst`, `*.yml`, `*.yaml`, `.gitignore`,
      `.gitattributes`, `LICENSE*`, `CHANGELOG*`, `CODEOWNERS`, `*.cfg`, `*.ini`,
      `*.toml`, `*.lock`, `tests/*`, `test/*`, `*_test.py`, `test_*.py`. Asking for
      a test on an exempt change contradicts the gate. (Corrected 2026-10-25: the
      earlier list omitted `.gitattributes`, `LICENSE*`, `CHANGELOG*`, `CODEOWNERS`.)
      Acceptance has its own narrow carve-out: a docs-only change whose verify
      gate skipped with `(discovery)` — the repo declares no verify commands —
      is NOT-APPLICABLE, so it does not veto (`src/core/acceptance.py`).

## 3. Tests

- [ ] **Is this tested?** Changed source has a corresponding changed test.
- [ ] **Does the new test fail without the fix?** Verify RED for the right reason
      before GREEN.
- [ ] **A guard test can PIN the bug it was written to catch.** When a test goes red
      on your fix, read its *comment* before weakening the code: if the comment
      states the intended contract, the assertion is what is wrong.
- [ ] **Assert the ARTIFACT, not a path derived from `__file__`.** A `__file__`-derived
      assertion passes silently when a module happens to sit where the expectation
      lands.

## 4. Before changing a boundary

- [ ] **Before adding a second guard, prove the primary caller's existing gate** —
      read the same value, at a line *before* publication — so the new guard cannot
      newly block a legitimate path. Cite both line numbers.
- [ ] **Grep for tests that assert on the thing you are about to change.** A guard
      test can veto a fix. If a guard forbids it, provide the missing thing instead
      of weakening the code.
- [ ] **Before treating an ignored return value as a gate hole, find the CONSUMER of
      the record.** The fix shape depends on whether anything downstream reads it.

## 5. Hygiene

The mechanical parts are already enforced by a **required** status check
(`review-gate` in `.github/workflows/ci.yml`, which runs
`scripts/review_gate.py`). Do not re-check these by hand — the gate does them and
a red gate blocks merge:

- secrets on added lines (`scripts/review_gate.py:244-252`, `SECRET_PATTERNS`)
- VCS / editor / build junk in the changed-file list (`:254-259`, `JUNK_PATTERNS`)
- trailing whitespace on added code lines (`:261-269`, scoped to `CODE_SUFFIXES`)
- changed source with no changed test (`:271-315`, with the `NO_TEST_NEEDED` carve-out)

What the gate does **not** cover, and what a reviewer must still judge:

- [ ] **Hook scripts are POSIX `sh`, not bash.** Verify with `dash -n` **and**
      `bash -n`. The gate only checks that the file exists.
- [ ] **Hook content goes OUTSIDE the `BEGIN/END BEADS INTEGRATION` markers.** Inside
      them, the next `bd hooks install` silently drops it. The gate cannot see this.
- [ ] **The checklist itself is the reviewer's, not the gate's.** A green
      `review-gate` says the four mechanical checks passed; it says nothing about
      the judgement calls in sections 0-4.

---

## 6. Approval bar (positive, not just negative)

The sections above are negative checks — things that must NOT be present. A review
made only of negative checks cannot approve anything, because a diff with no
findings satisfies every one of them. Approve a change only if it ALSO answers yes
to these:

- [ ] **Does the change make the code better, on balance?** Not "is it flawless" —
      does it improve overall code health? Google's review standard is explicit:
      *approve once the change definitely improves overall code health, even if
      imperfect.* A perfect-looking diff that does not improve anything is not
      approved.
- [ ] **Is the change small enough to review?** A large diff is harder to review
      correctly, and the review is the thing under test. If it is large, say so and
      ask for it to be split — do not approve a diff you cannot actually read.
- [ ] **Is there a stated reason the change is needed?** A diff with no motivating
      problem is a change in search of a justification.
- [ ] **Would you be willing to support this code?** You are agreeing to own its
      failures. If the answer is "not really", that is a finding, not a nit.

## 7. What did NOT change

A diff does not show what it left alone, and the left-alone parts are where
regressions hide. Ask:

- [ ] **What callers of the changed function were NOT updated?** A signature or
      return-shape change with callers left alone fails at runtime, not at review.
- [ ] **What tests were NOT added?** The absence of a test is a claim about coverage.
      Name the path you believe is untested.
- [ ] **What neighbouring code does the same thing differently?** A change that
      diverges from an established pattern in the same file needs a reason.

## 8. Output contract

A finding must be checkable by someone who did not write it:

- [ ] **Cite `file:line`.** "This function is wrong" is not a finding; a line is.
- [ ] **State the mechanism, not the symptom.** "Returns 500" is a symptom; "the
      branch catches the exception and returns the success value" is a mechanism.
- [ ] **Name the test that would go RED without the fix.** If you cannot name one,
      the finding is a preference, not a defect.
- [ ] **Tag anything that was already broken before this diff `pre-existing`.** A
      pre-existing defect is real and worth recording, but it must not block this
      PR — conflating the two is how a fix gets held hostage by unrelated debt.
- [ ] **Separate BLOCKING from NIT.** If everything is BLOCKING, nothing is.

---

## What this checklist does NOT cover

- It is **not** a Rust/Cargo gate. Rust SDK work belongs to `rust-sdk-pr-workflow`.
- It is **not** a substitute for running the gates. A checklist read is not a gate run.
- L0 local (compileall · mypy on contract modules · secret scan) is **NOT wired** as
  of 2026-10-24 — see `docs/review/mechanical-gate.md`. Do not cite it.

## Provenance

Distilled from the `code-quality-gates` skill — primarily rules 9-18, plus rule 1
and rule 3 (a gate that was never wired), rule 20 (write the reader first), and rule
21 (a rebuilt prompt silently drops its blocks). The skill is the source material;
this file is the artifact a reviewer can be pointed at.

Two revisions of this file were wrong and were corrected against the source:
- It claimed "the only two mechanisms" produce a green gate over broken code, and
  omitted the skill's own rule 1 — a gate that was never wired.
- §0B called every same-PR suppression CRITICAL, contradicting the skill's
  prescribed remedy (`# noqa` **with a reason** + a follow-up bead).
- §0 cited a Rust construct (`#![allow(dead_code)]`) in a Python-only repo.

An earlier revision also claimed a lens crash "actively votes to accept" while its
test input had no artifact; the `no_artifact` veto
(`src/review/adversarial_reviewer.py:475-483`) masked the crash and made the test pass on a
FAIL verdict. The claim is true — but only with an artifact present, which is what
the pinned test now uses.

A fourth revision corrected two claims a challenger made against the artifact
itself, both verified against the source:
- §2 said "no test, no commit" without the gate's carve-out. `review_gate.py:56-62`
  (`NO_TEST_NEEDED`) exempts docs and config changes, so a literal reading would
  demand a test the gate explicitly does not require. The line is now scoped to a
  claimed **defect**, with the carve-out named.
- §5 asked the reviewer to check for secrets and junk artifacts by hand. Those are
  mechanical and already enforced by the **required** `review-gate` status check
  (`ci.yml:189-221`; `scripts/review_gate.py:244-315`). Re-checking them by hand is noise;
  §5 now lists them as gate-owned and points at what the gate does NOT cover.

A fifth revision corrected two more claims, both surfaced by the luna-whymage review
of PR #158 and verified against the source:
- The header claimed `SOUL.md` "referenced" this file. `SOUL.md:6` says
  "checklist-driven review" — a conceptual reference, not a citation. Only
  `SKILL.md:48` names the path.
- §2's `NO_TEST_NEEDED` enumeration was incomplete: it omitted `.gitattributes`,
  `LICENSE*`, `CHANGELOG*`, and `CODEOWNERS`, all present in `review_gate.py:57-61`.

Sections 6-8 (approval bar, what did not change, output contract) were added from
a read-based comparison against external review standards — Google's Eng Practices
review standard (approve on overall code health, even if imperfect), Nonnenberg's
top-ten PR review mistakes (a diff does not show what has not changed), and the
general requirement that a finding carry a mechanism and a test rather than a
preference. That comparison was **read, not measured**: it assessed documents, not
school-core's own behaviour.

## 9. Reference-implementation parity for new sidecars/gates

When a PR introduces a new sidecar, compatibility shim, or feature-flagged gate
alongside an existing production implementation, the reviewer MUST diff the new
gate against the reference implementation line-by-line. "Matches the doc" is not
enough — the reference implementation is the behavior the production path already
enforces.

- [ ] **Named reference, not doc-only.** The diff must name the exact file:line in
      the production implementation that the new code is supposed to mirror, and
      prove every branch matches or has an explicit rationale for divergence.
- [ ] **Flag-gate contract.** Any new `isXEnabled()` that reads a flag registered
      as DB-overridable must call `isFeatureFlagEnabled(...)` (or equivalent
      DB-aware resolver). A module-load `process.env` read is a contract gap even
      when the flag's default is `"false"`.
- [ ] **Test the DB-override path.** A test that only exercises `process.env` does
      not prove DB-overridability. Add a test that sets a DB override with env
      unset and asserts the gate reads the override.

Real cases caught by this rule:
- OmniRoute PR #15983: v2's `isMcpV2Enabled()` read only `process.env` while the
  flag was registered as DB-overridable; the dashboard toggle had no effect.
- OmniRoute PR #15983: v2's `withScopeEnforcement` passed only `{ authInfo, sessionId }`
  to `resolveCallerScopeContext`, while v1 (`open-sse/mcp-server/server.ts:186`; its gate is checked at `open-sse/mcp-server/server.ts:196` by `isMcpScopeEnforcementEnabled()`)
  passes the full `extra` including `_meta`. The divergence was not in the doc diff;
  it was found only by reading v1's source line by line.

Sections 6-8 (approval bar, what did not change, output contract) were added from
a read-based comparison against external review standards — Google's Eng Practices
review standard (approve on overall code health, even if imperfect), Nonnenberg's
top-ten PR review mistakes (a diff does not show what has not changed), and the
general requirement that a finding carry a mechanism and a test rather than a
preference. That comparison was **read, not measured**: it assessed documents, not
school-core's own behaviour.
