"""Phase 0 red tests: publication/acceptance integrity gaps (rework: fail closed when unverifiable).

These are RED on the current default path. The legacy publication boundary
(`create_pr_for_issue`) only refuses an EXPLICIT `accepted is False` or a
CRITICAL/HIGH entire finding. It does NOT refuse when:

  * acceptance was never recorded  (the phantom PR bodies read
    "Acceptance: not recorded / CTO n/a / COO n/a"), or
  * the verify gate was SKIPPED / unavailable (issue #139, fail-open).

The safe candidate path (`create_candidate` -> `gate_candidate_publication` ->
`publish_candidate_pr_idempotent`) requires bound verification evidence + an
approval and is idempotent by (candidate_id, head_sha). The legacy default path
bypasses all of that. The proper fix (Phase 1) routes publication through the
candidate gate; these tests pin the fail-closed publication boundary that the
fix must satisfy (whether enforced in this function or by never letting a
no-manifest/unverified task reach it).
"""

from src.bridge.pr_creator import create_pr_for_issue


def _issue(num=901):
    return {"issue_number": num, "title": "Pilot route evidence", "domain": "code-implementation"}


def _task():
    return {"response": "SMOKE: ready", "agent": "coder", "bead": "bookbag-pilot"}


def _review(**over):
    base = {"cto_verdict": "PASS", "coo_verdict": "PASS", "combined_score": 90.0}
    base.update(over)
    return base


def _verify(**over):
    base = {"passed": True, "skipped": False, "ran": 1, "exit_code": 0, "failures": []}
    base.update(over)
    return base


def test_unrecorded_acceptance_refuses_publication():
    """GAP: acceptance never recorded must not publish a PR (phantom PR bodies)."""
    url = create_pr_for_issue(
        issue=_issue(), task_result=_task(), repo="o/r",
        review_evidence=_review(),  # no "accepted" -> never recorded
        verify_result=_verify(), dry_run=True,
    )
    assert url is None, f"published with unrecorded acceptance: {url}"


def test_skipped_verification_refuses_publication():
    """GAP (#139): verify gate skipped/unavailable must fail closed, not publish."""
    url = create_pr_for_issue(
        issue=_issue(), task_result=_task(), repo="o/r",
        review_evidence=_review(accepted=True),
        verify_result=_verify(passed=False, skipped=True, reason="Nix not found"),
        dry_run=True,
    )
    assert url is None, f"published with skipped verification: {url}"


def test_explicit_rejection_still_refuses():
    """Control: explicit rejection still refuses (guard works for the narrow case)."""
    url = create_pr_for_issue(
        issue=_issue(), task_result=_task(), repo="o/r",
        review_evidence=_review(accepted=False),
        verify_result=_verify(), dry_run=True,
    )
    assert url is None
