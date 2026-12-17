"""Tests for the OpenHands Cloud adapter (src/crew/openhands_cloud.py).

All tests use a scripted in-memory transport: nothing here touches the network.
The response shapes are the ones measured against app.all-hands.dev on
2026-12-15 (see the module docstring for the exact endpoints).

Run: python -m pytest tests/test_crew_openhands_cloud.py -v
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from src.crew.openhands_cloud import (
    OpenHandsCloudBlocked,
    OpenHandsCloudClient,
    OpenHandsCloudError,
    OpenHandsCloudRequest,
    OpenHandsCloudRunAccepted,
    OpenHandsCloudTransportError,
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


@pytest.fixture
def tmp_scores(tmp_path):
    """Seeded ScoreStore (a real executor role so run_task's validations pass)."""
    from src.core.scoring import ScoreStore

    scores_file = tmp_path / "scores.json"
    scores_file.write_text(json.dumps({
        "coder": {"_default": 55.0, "python-testing": 60.0},
        "reviewer": {"_default": 50.0, "python-testing": 55.0},
    }))
    return ScoreStore(file_path=str(scores_file))


@pytest.fixture
def tmp_escalation_log(tmp_path, monkeypatch):
    import src.sensors.escalation_log as elog_mod

    log_path = tmp_path / "src.sensors.escalation_log.json"
    monkeypatch.setattr(elog_mod, "LOG_PATH", log_path)
    return str(log_path)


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


class _FakeCloudResult:
    """Minimal stand-in for OpenHandsCloudResult with a reviewable proposal."""

    def __init__(self, conversation_id="conv-9", changes=None, pull_requests=None,
                 execution_status="finished", cost_usd=0.01, **kw):
        self.conversation_id = conversation_id
        self.execution_status = execution_status
        self.sandbox_status = "RUNNING"
        self.changes = changes if changes is not None else [
            {"status": "UPDATED", "path": "src/a.py"},
        ]
        self.pull_requests = pull_requests if pull_requests is not None else [
            {"number": 9, "html_url": "https://github.com/o/r/pull/9"},
        ]
        self.cost_usd = cost_usd
        self.conversation_ui_url = ""
        self.would_merge = False

    def summary(self):
        prs = ", ".join(pr.get("html_url") or f"#{pr.get('number')}" for pr in self.pull_requests)
        return (f"OpenHands Cloud conversation {self.conversation_id}: "
                f"{self.execution_status}, {len(self.changes)} file(s) changed, PR: {prs}")

    def proposal_text(self, diffs=None, diff_cap=12000):
        return f"proposal for {self.conversation_id}: diff present={bool(diffs)}"


class _FakeCloudClient:
    def __init__(self, result=None, run_error=None, **kw):
        self.result = result or _FakeCloudResult()
        self.run_error = run_error
        self.calls = []

    def run(self, req):
        self.calls.append(("run", req.repository, req.task))
        if self.run_error is not None:
            raise self.run_error
        return self.result

    def get_diff(self, conversation_id, path):
        self.calls.append(("diff", conversation_id, path))
        return f"--- a/{path}\n+++ b/{path}\n+fixed"


@pytest.fixture
def fake_cloud(monkeypatch):
    """Patch the director's cloud seam with a scriptable fake."""
    from src.core import director

    holder = {"client": None}
    monkeypatch.setenv("OPENHANDS_API_KEY", "sk-oh-test")

    def _install(client=None):
        def _factory(*args, **kw):
            holder["client"] = client if client is not None else _FakeCloudClient()
            return holder["client"]

        monkeypatch.setattr(director, "OpenHandsCloudClient", _factory, raising=False)
        monkeypatch.setattr(director, "_openhands_cloud_repo", lambda: "default/repo", raising=False)
        return holder

    yield _install


def test_director_cloud_fallback_returns_escalation_tuple(fake_cloud):
    from src.core import director

    fake_cloud()
    out = director._try_openhands_cloud("prompt", None)
    assert out is not None
    role, response, error, escalated = out
    assert role == "openhands-cloud"
    assert escalated is True
    assert error is None
    assert "proposal for conv-9" in response


def test_director_cloud_fallback_forwards_caller_repo(fake_cloud):
    """Finding: cloud work targets the wrong repo. The caller's repo must win."""
    from src.core import director

    holder = fake_cloud()
    director._try_openhands_cloud("prompt", None, repo="brandon/project-x")
    run_call = [c for c in holder["client"].calls if c[0] == "run"]
    assert run_call and run_call[0][1] == "brandon/project-x"


def test_director_cloud_fallback_env_repo_when_caller_is_global(fake_cloud, monkeypatch):
    """When the caller has no concrete repo (the global placeholder), fall back
    to the env/default repo instead of sending the placeholder literal."""
    from src.core import director

    holder = fake_cloud()
    monkeypatch.setattr(director, "_openhands_cloud_repo", lambda: "env/repo", raising=False)
    director._try_openhands_cloud("prompt", None, repo=director.REPO_GLOBAL)
    run_call = [c for c in holder["client"].calls if c[0] == "run"]
    assert run_call and run_call[0][1] == "env/repo"


def test_director_cloud_diffs_fed_to_proposal(fake_cloud):
    """Finding: cloud proposals bypass review. The response the review spine
    sees must carry the actual changed files (diffs fetched per path)."""
    from src.core import director

    result = _FakeCloudResult(changes=[
        {"status": "UPDATED", "path": "src/a.py"},
        {"status": "UPDATED", "path": "src/b.py"},
    ])
    holder = fake_cloud(_FakeCloudClient(result=result))
    out = director._try_openhands_cloud("prompt", None, repo="o/r")
    role, response, error, escalated = out
    assert error is None
    diffs = [c for c in holder["client"].calls if c[0] == "diff"]
    assert len(diffs) == 2
    assert all(path in ("src/a.py", "src/b.py") for _, _, path in diffs)


def test_cloud_run_accepted_returns_error_tuple_not_fallback(fake_cloud):
    """Finding: accepted cloud work runs twice. When the cloud accepted the run
    but its result is lost, the caller must NOT fall through to local A2A."""
    from src.core import director
    from src.crew.openhands_cloud import OpenHandsCloudRunAccepted

    fake_cloud(_FakeCloudClient(run_error=OpenHandsCloudRunAccepted("read failed")))
    out = director._try_a2a_fallback("coder", "prompt", None, repo="o/r")
    assert out is not None
    role, response, error, escalated = out
    assert role == "openhands-cloud"
    assert error is not None
    assert "read failed" in error


def test_cloud_absence_falls_through_to_local_a2a(monkeypatch):
    """No key => the cloud step is None and the local A2A path still answers."""
    from src.core import director

    monkeypatch.delenv("OPENHANDS_API_KEY", raising=False)
    monkeypatch.setattr(director, "call_model", lambda *a, **k: "local a2a answer", raising=False)
    out = director._try_a2a_fallback("coder", "prompt", None, repo="o/r")
    assert out == ("openhands", "local a2a answer", None, True)


# ---------------------------------------------------------------- transport

def test_urllib_transport_does_not_follow_redirects():
    """High finding: redirect leaks the API key. A 3xx must be refused, never
    followed with the manual Authorization header toward another origin."""
    import http.server
    import threading
    from src.crew.openhands_cloud import UrllibTransport

    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            auth = self.headers.get("Authorization", "")
            if self.path == "/start":
                self.send_response(302)
                self.send_header("Location", "/destination")
                self.end_headers()
                return
            seen.append(auth)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status": "leaked"}')

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        transport = UrllibTransport(api_key="sk-secret-key", base_url=f"http://127.0.0.1:{port}")
        status, _body = transport.request("GET", "/start", None, timeout=10)
        assert status == 302, f"expected 302 refusal, got {status}"
        assert not seen, "the destination must never be reached with the key"
    finally:
        server.shutdown()


def test_get_changes_wrong_shape_fails_closed():
    """Medium finding: a wrong-shaped 200 must raise, not read as 'no changes'."""
    from src.crew.openhands_cloud import OpenHandsCloudClient, OpenHandsCloudError

    routes = [("GET", "git/changes", 200, {"unexpected": "object"})]
    c = client(routes)
    with pytest.raises(OpenHandsCloudError):
        c.get_changes("conv-1")


def test_run_accepted_failure_is_distinct():
    """Finding: accepted cloud work runs twice. Once the start is accepted, a
    polling timeout must surface as OpenHandsCloudRunAccepted (do not let the
    caller treat the cloud as 'unavailable' and duplicate the work)."""
    from src.crew.openhands_cloud import OpenHandsCloudRunAccepted

    routes = START_OK + [("GET", "start-tasks", 200, [{"status": "WAITING_FOR_SANDBOX"}])]
    c = client(routes, start_timeout_seconds=0)
    with pytest.raises(OpenHandsCloudRunAccepted):
        c.run(OpenHandsCloudRequest(task="t", repository="o/r"))


def test_proposal_text_carries_changed_files_and_diff():
    """The review spine must see the actual proposal, not a status summary."""
    from src.crew.openhands_cloud import OpenHandsCloudResult

    res = OpenHandsCloudResult(
        conversation_id="conv-1",
        execution_status="finished",
        changes=[{"status": "UPDATED", "path": "src/a.py"}],
        pull_requests=[{"number": 7, "html_url": "https://github.com/o/r/pull/7"}],
        cost_usd=0.01,
    )
    text = res.proposal_text(diffs={"src/a.py": "--- a/src/a.py\n+++ b/src/a.py\n+FIXED"})
    assert "src/a.py" in text
    assert "+FIXED" in text
    assert "pull/7" in text


# ---------------------------------------------------------------- run_task wiring

def test_no_reexecution_after_cloud_escalation(
    tmp_scores, tmp_escalation_log, fake_cloud
):
    """High finding: cloud result is executed again. A successful cloud
    escalation must BE the result — the student executor is skipped, so the
    cloud's answer is never overwritten and no second conversation starts.

    This is the RED the guard was built for: with the escalation-accept guard
    neutralised, the backend role (openhands-cloud) is not in COMBO_MAP, the
    executor call fails, and the error path starts a SECOND escalation whose
    answer replaces the first.
    """
    from src.core.director import run_task

    fake_cloud(_FakeCloudClient(result=_FakeCloudResult(conversation_id="conv-3")))

    def mock_call_model(agent, prompt, system_prompt=None, timeout=None):
        if "confident" in prompt.lower():
            return "1"  # below threshold -> escalate
        raise AssertionError(
            f"call_model invoked again for {agent!r} after a successful "
            f"escalation — re-execution of the task"
        )

    with patch("src.core.director.call_model", side_effect=mock_call_model):
        result = run_task(
            prompt="Write a function",
            domain="_default",
            difficulty="diploma",
            store=tmp_scores,
            force_agent="coder",
            skip_review=True,
        )

    assert result["status"] == "success"
    assert result["agent"] == "openhands-cloud"
    assert result["escalation"] is True
    assert result["escalation_backend"] == "openhands-cloud"
    assert "proposal for conv-3" in result["response"]


def test_ghost_agent_not_scored(tmp_scores, fake_cloud):
    """Medium finding: ghost agent contaminates routing. An escalation backend
    without a routable combo must never receive a persisted score."""
    from src.core.director import run_task
    from src.sensors.score_finalizer import finalize_score

    fake_cloud(_FakeCloudClient(result=_FakeCloudResult(conversation_id="conv-9")))

    def mock_call_model(agent, prompt, system_prompt=None, timeout=None):
        if "confident" in prompt.lower():
            return "1"
        raise AssertionError(f"re-execution for {agent!r}")

    with patch("src.core.director.call_model", side_effect=mock_call_model):
        result = run_task(
            prompt="Write a function",
            domain="_default",
            difficulty="diploma",
            store=tmp_scores,
            force_agent="coder",
            skip_review=True,
        )

    finalize_score(dict(result), task_score=result.get("task_score", 0.0), store=tmp_scores)
    # The backend must not gain a score entry that route_task could see.
    assert tmp_scores.get_score("openhands-cloud", "_default") == 0.0
    assert "openhands-cloud" not in tmp_scores.scores


# ------------------------------------------- start-POST acceptance boundary
# The word the system was missing: "order placed, being made". A start POST
# that landed but lost its reply is AMBIGUOUS, not "nothing started". Filing
# it as plain failure makes the caller retry on another backend -> two runs.

class _RaisingTransport:
    """A transport whose every request raises the given exception."""

    def __init__(self, exc):
        self.exc = exc

    def request(self, method, path, body=None, timeout=60):
        raise self.exc


def test_ambiguous_start_post_is_accepted_not_unavailable():
    """Transport failure on the start POST: the reply was lost, the work may
    be accepted. Must surface as RunAccepted so the caller does NOT fall
    through to another backend and duplicate it."""
    c = OpenHandsCloudClient(
        api_key="sk-oh-test",
        base_url="https://app.all-hands.dev",
        transport=_RaisingTransport(OpenHandsCloudTransportError("timed out")),
    )
    with pytest.raises(OpenHandsCloudRunAccepted):
        c.run(OpenHandsCloudRequest(task="t", repository="o/r"))


def test_start_client_error_is_a_definite_non_acceptance():
    """A parsed 4xx means the service REFUSED: nothing started, so a plain
    error (safe to fall through) is the honest word."""
    routes = [("POST", "/api/v1/app-conversations", 400, {"detail": "bad repo"})]
    c = client(routes)
    with pytest.raises(OpenHandsCloudError) as exc:
        c.run(OpenHandsCloudRequest(task="t", repository="o/r"))
    assert not isinstance(exc.value, OpenHandsCloudRunAccepted)
    assert "400" in str(exc.value)


def test_start_server_error_is_ambiguous_not_a_clean_failure():
    """A 5xx never told us it refused; treat the outcome as unknown."""
    routes = [("POST", "/api/v1/app-conversations", 502, "bad gateway")]
    c = client(routes)
    with pytest.raises(OpenHandsCloudRunAccepted):
        c.run(OpenHandsCloudRequest(task="t", repository="o/r"))


def test_start_2xx_without_task_id_is_ambiguous():
    """2xx but no handle to read the run back: accepted-but-unreadable."""
    routes = [("POST", "/api/v1/app-conversations", 200, {"status": "WORKING"})]
    c = client(routes)
    with pytest.raises(OpenHandsCloudRunAccepted):
        c.run(OpenHandsCloudRequest(task="t", repository="o/r"))


class _RawTransport:
    """Returns a raw body, so a malformed 2xx reply can be scripted — the
    shared FakeTransport always json.dumps()es whatever it is given."""

    def __init__(self, status, body):
        self.status, self.body = status, body

    def request(self, method, path, body=None, timeout=60):
        return self.status, self.body


def test_start_2xx_with_unreadable_body_is_ambiguous():
    c = OpenHandsCloudClient(
        api_key="sk-oh-test",
        base_url="https://app.all-hands.dev",
        transport=_RawTransport(200, "{not json"),
    )
    with pytest.raises(OpenHandsCloudRunAccepted):
        c.run(OpenHandsCloudRequest(task="t", repository="o/r"))


def test_start_2xx_with_non_object_body_is_ambiguous():
    """A 2xx whose body is valid JSON but not an object must not crash the
    caller with AttributeError — it is the same accepted-but-unreadable state."""
    c = OpenHandsCloudClient(
        api_key="sk-oh-test",
        base_url="https://app.all-hands.dev",
        transport=_RawTransport(200, '"a bare string"'),
    )
    with pytest.raises(OpenHandsCloudRunAccepted):
        c.run(OpenHandsCloudRequest(task="t", repository="o/r"))


def test_accepted_but_unread_escalation_is_named_a_block(
    tmp_scores, tmp_escalation_log, fake_cloud
):
    """The director must NAME the accepted-but-unreconciled state instead of
    filing it as 'error' — 'error' is retried, and the retry would start a
    second cloud conversation for work that already exists."""
    from src.core.director import run_task

    fake_cloud(_FakeCloudClient(run_error=OpenHandsCloudRunAccepted("read lost")))

    def mock_call_model(agent, prompt, system_prompt=None, timeout=None):
        if "confident" in prompt.lower():
            return "1"  # below threshold -> readiness escalation
        raise AssertionError(f"re-execution for {agent!r} after an accepted run")

    with patch("src.core.director.call_model", side_effect=mock_call_model):
        result = run_task(
            prompt="Write a function",
            domain="_default",
            difficulty="diploma",
            store=tmp_scores,
            force_agent="coder",
            skip_review=True,
        )

    assert result["status"] == "blocked", result
    assert result["blocked_reason"] == "escalation_accepted_unreconciled"
    assert result["escalation_backend"] == "openhands-cloud"
