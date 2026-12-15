"""Tests for the OpenHands Cloud adapter (src/crew/openhands_cloud.py).

All tests use a scripted in-memory transport: nothing here touches the network.
The response shapes are the ones measured against app.all-hands.dev on
2026-12-15 (see the module docstring for the exact endpoints).

Run: python -m pytest tests/test_crew_openhands_cloud.py -v
"""

from __future__ import annotations

import json

import pytest

from src.crew.openhands_cloud import (
    OpenHandsCloudBlocked,
    OpenHandsCloudClient,
    OpenHandsCloudError,
    OpenHandsCloudRequest,
    openhands_cloud_available,
)


class FakeTransport:
    """Scripted transport: maps (METHOD, path-prefix) -> (status, body).

    Records every call so tests can assert the payload the adapter sends.
    """

    def __init__(self, routes):
        self.routes = routes          # list of (method, path_substring, status, body)
        self.calls = []

    def request(self, method, path, body=None, timeout=60):
        self.calls.append({"method": method, "path": path, "body": body})
        for i, (m, sub, status, resp) in enumerate(self.routes):
            if m == method and sub in path:
                self.routes.pop(i)          # consume, so poll sequences terminate
                if callable(resp):
                    return status, json.dumps(resp(path, body))
                return status, json.dumps(resp)
        raise AssertionError(f"unrouted call: {method} {path}")


def client(routes, *, key="sk-oh-test", **kw):
    return OpenHandsCloudClient(
        api_key=key,
        base_url="https://app.all-hands.dev",
        transport=FakeTransport(routes),
        sleep=lambda _s: None,
        monotonic=lambda: 0.0,
        **kw,
    )


READY_START = [("GET", "start-tasks", 200, [{"status": "READY", "app_conversation_id": "conv-1"}])]
DONE_CONV = [("GET", "app-conversations?ids=", 200, [{
    "id": "conv-1",
    "execution_status": "finished",
    "sandbox_status": "RUNNING",
    "pull_requests": [{"number": 7, "html_url": "https://github.com/o/r/pull/7"}],
    "pr_number": [7],
    "metrics": {"accumulated_cost": 0.0125},
    "conversation_ui_url": "https://app.all-hands.dev/canvas/conversations/conv-1",
}])]
CHANGES = [("GET", "git/changes", 200, [{"status": "UPDATED", "path": "src/crew/foo.py"}])]
START_OK = [("POST", "/api/v1/app-conversations", 200, {"id": "task-1", "status": "WORKING"})]


# ---------------------------------------------------------------- fail-closed

def test_missing_key_fails_closed():
    """No credential must block loudly, never silently no-op."""
    with pytest.raises(OpenHandsCloudBlocked):
        OpenHandsCloudClient(api_key="", transport=FakeTransport([]))


def test_availability_helper_reads_env_only(monkeypatch):
    monkeypatch.delenv("OPENHANDS_API_KEY", raising=False)
    assert openhands_cloud_available() is False
    monkeypatch.setenv("OPENHANDS_API_KEY", "sk-oh-x")
    assert openhands_cloud_available() is True


# ---------------------------------------------------------------- happy path

def test_run_happy_path_reports_diff_and_pr():
    c = client(START_OK + READY_START + DONE_CONV + CHANGES)
    res = c.run(OpenHandsCloudRequest(task="fix the bug", repository="o/r", branch="main"))

    assert res.conversation_id == "conv-1"
    assert res.execution_status == "finished"
    assert [ch["path"] for ch in res.changes] == ["src/crew/foo.py"]
    assert res.pull_requests[0]["number"] == 7
    assert res.cost_usd == pytest.approx(0.0125)
    summary = res.summary()
    assert "conv-1" in summary and "pull/7" in summary


def test_start_payload_shape():
    """The body must carry the task text, repo, branch and a title."""
    c = client(START_OK + READY_START + DONE_CONV + CHANGES)
    c.run(OpenHandsCloudRequest(task="do it", repository="o/r", branch="feature", title="t1"))
    start_call = c.transport.calls[0]
    assert start_call["method"] == "POST"
    assert start_call["path"] == "/api/v1/app-conversations"
    body = start_call["body"]
    if isinstance(body, (str, bytes)):  # real transport serializes; fake does not
        body = json.loads(body)
    assert body["selected_repository"] == "o/r"
    assert body["selected_branch"] == "feature"
    assert body["title"] == "t1"
    assert body["initial_message"]["content"][0]["text"] == "do it"


def test_start_tasks_is_parsed_as_a_list():
    """Measured: /start-tasks?ids= returns a JSON *list*, not an object."""
    c = client(START_OK + READY_START + DONE_CONV + CHANGES)
    res = c.run(OpenHandsCloudRequest(task="t", repository="o/r"))
    assert res.conversation_id == "conv-1"


# ---------------------------------------------------------------- state machine

def test_pending_then_ready_state_machine():
    routes = START_OK + [
        ("GET", "start-tasks", 200, [{"status": "WAITING_FOR_SANDBOX"}]),
        ("GET", "start-tasks", 200, [{"status": "READY", "app_conversation_id": "conv-1"}]),
    ] + DONE_CONV + CHANGES
    c = client(routes)
    res = c.run(OpenHandsCloudRequest(task="t", repository="o/r"))
    assert res.conversation_id == "conv-1"


def test_start_task_error_raises_with_detail():
    routes = START_OK + [("GET", "start-tasks", 200,
                          [{"status": "ERROR", "detail": "repository not connected"}])]
    c = client(routes)
    with pytest.raises(OpenHandsCloudError) as exc:
        c.run(OpenHandsCloudRequest(task="t", repository="o/r"))
    assert "repository not connected" in str(exc.value)


def test_start_timeout_is_fail_closed():
    """A start task that never becomes READY must raise, not hang forever."""
    routes = START_OK + [("GET", "start-tasks", 200, [{"status": "WAITING_FOR_SANDBOX"}])]
    c = client(routes, start_timeout_seconds=0)
    with pytest.raises(OpenHandsCloudError) as exc:
        c.run(OpenHandsCloudRequest(task="t", repository="o/r"))
    assert "timed out" in str(exc.value).lower()


def test_execution_error_status_raises():
    routes = START_OK + READY_START + [
        ("GET", "app-conversations?ids=", 200,
         [{"id": "conv-1", "execution_status": "error", "sandbox_status": "ERROR"}])
    ]
    c = client(routes)
    with pytest.raises(OpenHandsCloudError):
        c.run(OpenHandsCloudRequest(task="t", repository="o/r"))


def test_http_failure_surfaces_status():
    routes = [("POST", "/api/v1/app-conversations", 401, {"detail": "Invalid API key"})]
    c = client(routes)
    with pytest.raises(OpenHandsCloudError) as exc:
        c.run(OpenHandsCloudRequest(task="t", repository="o/r"))
    assert "401" in str(exc.value)


# ---------------------------------------------------------------- review spine

def test_adapter_exposes_no_merge_or_approve_surface():
    """A cloud agent writes code; school-core decides if it ships. The adapter
    must have no way to merge, approve or push."""
    c = client(START_OK)
    for forbidden in ("merge", "approve", "push", "publish", "self_approve"):
        assert not hasattr(c, forbidden), f"adapter must not expose {forbidden}"


def test_result_carries_no_merge_attempt():
    c = client(START_OK + READY_START + DONE_CONV + CHANGES)
    res = c.run(OpenHandsCloudRequest(task="t", repository="o/r"))
    assert res.would_merge is False


# ---------------------------------------------------------------- escalation wiring

def test_director_cloud_fallback_is_off_when_unkeyed(monkeypatch):
    """Off the critical path by default: no key => the cloud step does nothing."""
    from src.core import director
    monkeypatch.delenv("OPENHANDS_API_KEY", raising=False)
    assert director._try_openhands_cloud("prompt", None) is None


def test_director_cloud_fallback_returns_escalation_tuple(monkeypatch):
    from src.core import director

    class _FakeResult:
        def summary(self):
            return "OpenHands Cloud conv-9: finished, PR pull/9"

    class _FakeClient:
        def __init__(self, *args, **kw):  # real client takes api_key positionally
            pass

        def run(self, req):
            return _FakeResult()

    monkeypatch.setenv("OPENHANDS_API_KEY", "sk-oh-test")
    monkeypatch.setattr(director, "OpenHandsCloudClient", _FakeClient, raising=False)
    monkeypatch.setattr(director, "_openhands_cloud_repo", lambda: "o/r", raising=False)
    out = director._try_openhands_cloud("prompt", None)
    assert out is not None
    role, response, error, escalated = out
    assert role == "openhands-cloud"
    assert escalated is True
    assert error is None
    assert "conv-9" in response
