"""Tests for scripts/luna_review.py — the reviewer-identity PR review script.

The module under test is loaded by path: `scripts/` is not an importable
package, and the script's behaviour that matters is pure decision logic
(verdict parsing, skip rules, reconcile-before-post), not the gh calls.
"""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "luna_review.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("luna_review", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


luna_review = _load_module()


def test_parse_verdict_reads_a_pass_line():
    assert luna_review.parse_verdict("VERDICT: PASS\nall good") == "PASS"


def test_parse_verdict_reads_a_fail_line():
    assert luna_review.parse_verdict("**VERDICT: FAIL**\n- broken") == "FAIL"


def test_parse_verdict_is_case_insensitive():
    assert luna_review.parse_verdict("verdict: pass") == "PASS"


def test_parse_verdict_is_none_when_the_review_has_no_verdict():
    # A review with no parsable verdict has NO verdict - not an implicit pass.
    assert luna_review.parse_verdict("I read the diff. It looks fine.") == "NONE"


def test_a_pr_authored_by_the_reviewer_is_skipped():
    meta = {"author": {"login": "luna-whymage"}, "state": "OPEN"}
    assert "self-review" in luna_review.skip_reason(meta)


def test_a_closed_pr_is_skipped():
    meta = {"author": {"login": "someone"}, "state": "MERGED"}
    assert "MERGED" in luna_review.skip_reason(meta)


def test_an_open_pr_by_another_author_is_reviewed():
    meta = {"author": {"login": "branben"}, "state": "OPEN"}
    assert luna_review.skip_reason(meta) is None


def test_a_review_for_the_same_head_is_reconciled():
    assert luna_review.already_reviewed(["abc123"], "abc123") is True


def test_a_review_for_an_older_head_is_not_reconciled():
    assert luna_review.already_reviewed(["abc123"], "def456") is False


def test_no_head_sha_is_never_reconciled():
    assert luna_review.already_reviewed(["abc123"], "") is False


def test_the_reviewer_login_is_the_non_author_account():
    # The approval only counts from a non-author collaborator with write access.
    assert luna_review.REVIEWER_LOGIN == "luna-whymage"


def test_a_missing_token_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setattr(luna_review, "TOKEN_PATHS", (tmp_path / "nope",))
    with pytest.raises(SystemExit):
        luna_review.reviewer_token()
