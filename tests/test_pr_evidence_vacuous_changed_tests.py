"""A PR that changes no source and no test file has no test run to report.

WHY THIS FILE EXISTS
====================

``scripts/pr_evidence.py`` renders one guard per PR:

    **changed tests pass** — FAIL — no test files changed in this PR

That FAIL is not a measurement. When a PR changes neither a file under
``src/`` nor a file under ``tests/`` — a workflow change, a docs change — there
is NO TEST TO RUN, so nothing ran, nothing passed, and nothing failed. The
script reported FAIL anyway, and because ``report.ok()`` is False, ``main()``
exits 1.

Measured 2027-01-01 on PR #226 (one file, ``.github/workflows/ci.yml``):
``scripts/pr_evidence.py 226`` exited 1 while CI, Mutation Testing and context
all PASSed on the same commit. The real problem is the guard already exists at
``scripts/pr_evidence.py:358`` — ``if src_files and not test_files`` — which
fires when SOURCE changed without a test naming it. That is the case that
genuinely warrants a FAIL. The else-branch at :344 applies the same policy to
every PR, including the ones where nothing could have failed.

A guard that reports "failed" when nothing ran trains the reader to ignore
FAIL. This is the same defect class as the sibling
``tests/test_pr_evidence_tri_state.py`` — "a field that can only ever hold one
value reports a fact that is not true" — and it is the tri-state lesson's
other half: not only must PENDING not be reported as FAIL, neither must
NOT-APPLICABLE.

The fix must be narrow. A PR that changes SOURCE without changing a test must
STILL report FAIL; only the vacuous case becomes a pass.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "pr_evidence.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("pr_evidence", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["pr_evidence"] = module
    spec.loader.exec_module(module)
    return module


pr_evidence = _load_module()


def _changed_tests_guard(guards):
    matches = [c for c in guards if c.label == "changed tests pass"]
    assert matches, "the report must carry the 'changed tests pass' guard"
    return matches[0]


class TestVacuousChangedTests:
    """Neither source nor test files changed -> nothing ran -> not a failure."""

    def test_workflow_only_pr_is_not_a_failed_test_run(self):
        """RED before the fix: the guard was False for a PR with no tests."""
        _inner, guards = pr_evidence.inner_loop([".github/workflows/ci.yml"])
        guard = _changed_tests_guard(guards)
        assert guard.ok is not False, (
            "a PR that changed no source and no test file is reported as a "
            "FAILED test run — nothing ran, so nothing failed"
        )

    def test_docs_only_pr_is_not_a_failed_test_run(self):
        _inner, guards = pr_evidence.inner_loop(["README.md", "docs/guide.md"])
        guard = _changed_tests_guard(guards)
        assert guard.ok is not False, (
            "a docs-only PR is reported as a failed test run"
        )

    def test_vacuous_detail_says_nothing_ran(self):
        """The reason must be readable, so nobody mistakes it for a pass of tests."""
        _inner, guards = pr_evidence.inner_loop([".github/workflows/ci.yml"])
        guard = _changed_tests_guard(guards)
        assert "nothing to run" in guard.detail.lower(), (
            f"the guard's detail does not say there was nothing to run: "
            f"{guard.detail!r}"
        )


class TestSourceWithoutTestsStillFails:
    """The fix must not weaken the guard that matters."""

    def test_source_change_without_a_test_still_fails(self, monkeypatch):
        monkeypatch.setattr(pr_evidence, "covering_tests", lambda *a, **kw: [])
        _inner, guards = pr_evidence.inner_loop(["src/crew/executor.py"])
        guard = _changed_tests_guard(guards)
        assert guard.ok is False, (
            "source changed with no test naming it must still report FAIL — "
            "the vacuous case must not swallow the real one"
        )
