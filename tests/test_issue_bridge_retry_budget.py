"""A route block is not transient — the retry budget must park it.

The observed defect (``data/async_bridge_stderr.log``)::

    [issue_bridge] #415: retry budget exhausted but status=blocked — keeping eligible

A route block means the router found no agent above the gate. Two properties
make it unstoppable by a retry budget:

* it is not transient — retrying cannot create a qualified agent;
* the issue stays OPEN and ``fetch_issues`` returns every open issue without
  excluding any label (``src/tools/github_fetcher.py:158``).

So the retry counter is the only thing that can bound the dispatches, and
popping it on exhaustion reset the budget to 1 — the issue was re-dispatched
every cycle, forever, with ``RETRY_LIMIT`` unreachable.

Scope note: this parks ROUTE BLOCKS ONLY. Transient failures keep their
documented counter-clearing semantics, which ``tests/test_issue_bridge.py::
TestRetryOnce`` guards (that suite vetoed a broader first attempt at this fix).
"""
from unittest.mock import patch

import issue_bridge


def _issue(num: int) -> dict:
    return {
        "issue_number": num,
        "title": "No eligible agent",
        "body": "",
        "domain": "debugging",
        "difficulty": "easy",
        "prompt": "test",
        "category": "bug",
        "state": "ready-for-agent",
    }


# The director's route block (src/core/director.py:1508) — the marker added so
# the bridge can tell it apart from the other two "blocked" payloads.
ROUTE_BLOCKED_RESULT = {
    "status": "blocked",
    "domain": "debugging",
    "difficulty": "easy",
    "agent": "student-coder",
    "role_score": 0.0,
    "gate_threshold": 50,
    "blocked_reason": "no_eligible_agent",
}

# The escalation backend's "order placed, being made" state: the backend
# ACCEPTED the work but its result could not be read back. It carries its own
# blocked_reason so the bridge can park it instead of retrying — a retry would
# dispatch a second run for work that already exists.
ACCEPTED_UNRECONCILED_RESULT = {
    "status": "blocked",
    "domain": "debugging",
    "difficulty": "easy",
    "agent": "openhands-cloud",
    "blocked_reason": "escalation_accepted_unreconciled",
    "reason": "start POST outcome unknown",
    "error": "start POST outcome unknown",
    "escalation": True,
    "escalation_backend": "openhands-cloud",
}

PATCHES = [
    patch("issue_bridge.fetch_issues"),
    patch("issue_bridge.notify_issue_alert"),
    patch("issue_bridge._mark_github_issue"),
    patch("src.core.repo_reader.cleanup_stale_caches"),
    patch("src.core.repo_reader.clone_repo"),
    patch("src.core.repo_reader.build_codebase_context"),
    patch("src.core.director.run_task"),
]
PATCH_ARGS = ("mock_task mock_build mock_clone mock_cleanup "
              "mock_mark mock_notify mock_fetch").split()


def _apply(fn):
    for p in reversed(PATCHES):
        fn = p(fn)
    return fn


def _tmp_state(tmp_path, monkeypatch):
    monkeypatch.setattr("issue_bridge.PROCESSED_FILE", tmp_path / "processed.json")
    monkeypatch.setattr("issue_bridge.RETRY_FILE", tmp_path / "retry.json")


class TestRouteBlockedDiscriminator:
    """The marker must separate a route block from the other blocked shapes."""

    def test_director_route_block_is_recognised(self):
        assert issue_bridge._is_route_blocked(ROUTE_BLOCKED_RESULT)

    def test_readiness_block_is_not_a_route_block(self):
        # src/core/director.py:1547 carries a reason but no blocked_reason.
        assert not issue_bridge._is_route_blocked({
            "status": "blocked", "domain": "debugging", "difficulty": "easy",
            "reason": "readiness check failed (confidence=1.0) and A2A "
                      "fallback unavailable",
        })

    def test_crew_mid_work_block_is_not_a_route_block(self):
        # crew_dispatch returns ("blocked", "poll_timeout_mid_work") — the crew
        # is mid-work and the worktree must be preserved. Recoverable, and the
        # crew really did run — not a route block.
        assert not issue_bridge._is_route_blocked(
            {"status": "blocked", "error": "crew blocked: poll_timeout_mid_work"}
        )

    def test_non_dict_is_not_a_route_block(self):
        assert not issue_bridge._is_route_blocked(None)

    def test_accepted_unreconciled_carries_its_own_word(self):
        # A parked block, but NOT a route block: each carries its own word so
        # each gets its own remedy (re-arm a route block; reconcile a run).
        assert issue_bridge._is_accepted_unreconciled(ACCEPTED_UNRECONCILED_RESULT)
        assert not issue_bridge._is_route_blocked(ACCEPTED_UNRECONCILED_RESULT)


class TestRouteBlockIsParked:
    @_apply
    def test_route_block_spends_no_retry_and_is_parked(
        self, mock_task, mock_build, mock_clone, mock_cleanup,
        mock_mark, mock_notify, mock_fetch, tmp_path, monkeypatch, store,
    ):
        _tmp_state(tmp_path, monkeypatch)
        mock_clone.return_value = tmp_path / "repo"
        mock_build.return_value = "context"

        num = 996
        mock_fetch.return_value = [_issue(num)]
        mock_task.return_value = dict(ROUTE_BLOCKED_RESULT)

        issue_bridge.bridge_issues("user/test", store=store)  # attempt
        assert mock_task.call_count == 1
        assert not issue_bridge.is_processed(num), (
            "a route block must stay ELIGIBLE — parked, not burned"
        )

        # The budget is now spent: further cycles must not re-dispatch it.
        issue_bridge.bridge_issues("user/test", store=store)
        issue_bridge.bridge_issues("user/test", store=store)
        assert mock_task.call_count == 1, (
            "a route block must be parked after the budget is spent, not "
            "re-dispatched on every cycle"
        )
        assert not issue_bridge.is_processed(num)

    @_apply
    def test_route_block_borrows_the_crew_word_documents_defect(
        self, mock_task, mock_build, mock_clone, mock_cleanup,
        mock_mark, mock_notify, mock_fetch, tmp_path, monkeypatch, store,
    ):
        """Documents a real vocabulary defect this change does NOT fix.

        The exhaustion branch labels EVERY exhausted issue ``school-failed``
        (issue_bridge.py:3689) and alerts with that status (3691). For a route
        block that is false: no agent ever cleared the gate, so the crew did
        not fail — coverage did. The issue is accused of a failure that never
        happened. If this ever starts asserting anything but "error", the
        mislabel was fixed; drop this test then.
        """
        _tmp_state(tmp_path, monkeypatch)
        mock_clone.return_value = tmp_path / "repo"
        mock_build.return_value = "context"
        mock_fetch.return_value = [_issue(994)]
        mock_task.return_value = dict(ROUTE_BLOCKED_RESULT)

        issue_bridge.bridge_issues("user/test", store=store)

        assert mock_mark.call_args[0][2] == "error"          # ← school-failed
        assert mock_notify.call_args[0][2] == "school-failed"

    @_apply
    def test_transient_failure_keeps_its_documented_retry(
        self, mock_task, mock_build, mock_clone, mock_cleanup,
        mock_mark, mock_notify, mock_fetch, tmp_path, monkeypatch, store,
    ):
        """Parking route blocks must not swallow the retry-once semantics."""
        _tmp_state(tmp_path, monkeypatch)
        mock_clone.return_value = tmp_path / "repo"
        mock_build.return_value = "context"

        num = 995
        mock_fetch.return_value = [_issue(num)]
        mock_task.return_value = {"status": "error", "error": "gateway hiccup"}

        results = issue_bridge.bridge_issues("user/test", store=store)
        assert results[0]["status"] == "retry"
        assert results[0]["retry_attempt"] == 1


class TestAcceptedUnreconciledIsParked:
    """An accepted cloud run already exists — a retry would duplicate it."""

    @_apply
    def test_accepted_unreconciled_run_is_not_retried(
        self, mock_task, mock_build, mock_clone, mock_cleanup,
        mock_mark, mock_notify, mock_fetch, tmp_path, monkeypatch, store,
    ):
        _tmp_state(tmp_path, monkeypatch)
        mock_clone.return_value = tmp_path / "repo"
        mock_build.return_value = "context"

        num = 993
        mock_fetch.return_value = [_issue(num)]
        mock_task.return_value = dict(ACCEPTED_UNRECONCILED_RESULT)

        results = issue_bridge.bridge_issues("user/test", store=store)
        assert results, "the cycle must record a result"
        assert not any(r["status"] == "retry" for r in results), (
            "an accepted-but-unreconciled run must not be retried — the run "
            "already exists and the retry would dispatch it twice"
        )
        assert mock_task.call_count == 1

        # And the next cycle must not re-dispatch it either.
        issue_bridge.bridge_issues("user/test", store=store)
        assert mock_task.call_count == 1
