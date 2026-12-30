"""Integration-ish tests for the U7 dispatch helper, run entirely against a
local HTTP stub (no external network). Verifies the real urllib calls, the
envelope branching, and the label/comment/cloud-start side effects."""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"

# Classify through the helper import path (scripts/ on sys.path).
sys.path.insert(0, str(SCRIPTS))
from dispatch_cloud_slice import envelope_verdict, fetch_issue  # noqa: E402


class _Stub(BaseHTTPRequestHandler):
    labels_added = []
    comments = []
    cloud_started = []

    def log_message(self, *args):
        pass

    def _send(self, payload, ctype="application/json", code=200):
        data = payload.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if "/repos/x/y/issues/1" in self.path:
            self._send(json.dumps({"number": 1, "title": "Refactor banner component",
                                   "body": "", "labels": [{"name": "Ready-For-Agent"}]}))
        elif "/repos/x/y/issues/2" in self.path:
            self._send(json.dumps({"number": 2, "title": "Add auth rate limiting",
                                   "body": "", "labels": [{"name": "ready-for-agent"}]}))
        elif "/repos/x/y/issues/3" in self.path:
            self._send(json.dumps({"number": 3, "title": "Async dispatch slice",
                                   "body": "", "labels": [{"name": "ready-for-agent"}]}))
        elif "/repos/x/y/issues/4" in self.path:
            self._send(json.dumps({"number": 4, "title": "UI URL slice",
                                   "body": "", "labels": [{"name": "ready-for-agent"}]}))
        elif "/repos/x/y/issues/99" in self.path:
            self._send(json.dumps({}), code=404)
        elif "/app-conversations/start-tasks" in self.path:
            # Async start-task poll (GET): app_conversation_id appears late.
            if "start-2" in self.path:
                # No conversation_ui_url → dispatch must synthesize the canvas link.
                self._send(json.dumps([{"id": "start-2", "app_conversation_id": "late42"}]))
            elif "start-3" in self.path:
                # start-3 carries the server-provided UI URL; dispatch must use it.
                self._send(json.dumps([{"id": "start-3", "app_conversation_id": "withui",
                                        "conversation_ui_url": "https://app.all-hands.dev/canvas/conversations/withui"}]))
            else:
                self._send(json.dumps([{"id": "start-1", "app_conversation_id": "abc123"}]))
        else:
            self._send("{}")

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        if "/app-conversations" in self.path and "start-tasks" not in self.path:
            # Start-task record only; app_conversation_id comes from GET poll.
            # Issue 3's prompt includes its title; use it to select start-2.
            if "Async dispatch slice" in json.dumps(body):
                self._send(json.dumps({"id": "start-2"}))
            elif "UI URL slice" in json.dumps(body):
                self._send(json.dumps({"id": "start-3"}))
            else:
                self._send(json.dumps({"id": "start-1"}))
        elif self.path.endswith("/labels"):
            _Stub.labels_added.extend(body.get("labels", []))
            self._send("[]")
        elif self.path.endswith("/comments"):
            _Stub.comments.append(body.get("body", ""))
            self._send("{}")
        else:
            self._send("{}")


@pytest.fixture()  # noqa: F821
def stub_server():
    srv = HTTPServer(("127.0.0.1", 0), _Stub)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{port}"
    srv.shutdown()
    _Stub.labels_added.clear()
    _Stub.comments.clear()
    _Stub.cloud_started.clear()


def _run(base: str, issue: int):
    env = {
        **os.environ,
        "GITHUB_TOKEN": "tok",
        "OPENHANDS_CLOUD_API_KEY": "ohkey",
        "OH_GH_BASE": base,
        "OH_CLOUD_BASE": f"{base}/api/v1",
    }
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "dispatch_cloud_slice.py"),
         "--repo", "x/y", "--issue", str(issue)],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=30)


def test_auto_apply_starts_cloud_conversation(stub_server):
    result = _run(stub_server, 1)
    assert result.returncode == 0
    assert "auto-apply" in result.stdout
    assert any("Auto-apply" in c for c in _Stub.comments)
    # start-1 carries no conversation_ui_url → canvas link is synthesized.
    assert "https://app.all-hands.dev/canvas/conversations/abc123" in " ".join(_Stub.comments)


def test_human_approve_pauses_and_labels(stub_server):
    result = _run(stub_server, 2)
    assert result.returncode == 1
    assert "human-approve" in result.stdout
    assert "human-approve" in _Stub.labels_added
    assert any("Paused for human approval" in c for c in _Stub.comments)


def test_async_start_task_polled_via_get_for_conversation_id(stub_server):
    """POST only returns a start-task id; the app_conversation_id must be
    resolved via GET on start-tasks (regression: was POST, got 405)."""
    result = _run(stub_server, 3)
    assert result.returncode == 0
    assert "auto-apply" in result.stdout
    # No conversation_ui_url on start-2 → canvas link is synthesized.
    assert "https://app.all-hands.dev/canvas/conversations/late42" in " ".join(_Stub.comments)


def test_server_provided_conversation_ui_url_preferred(stub_server):
    """When the API returns conversation_ui_url (canvas page), use it as-is
    instead of synthesizing https://app.all-hands.dev/conversations/{id}
    (which 404s)."""
    result = _run(stub_server, 4)
    assert result.returncode == 0
    assert "auto-apply" in result.stdout
    assert "https://app.all-hands.dev/canvas/conversations/withui" in " ".join(_Stub.comments)
    assert "app.all-hands.dev/conversations/withui" not in " ".join(_Stub.comments)


def test_missing_issue_is_input_error(stub_server):
    result = _run(stub_server, 99)
    assert result.returncode == 2
    assert "not found" in result.stderr or "HTTP" in result.stderr


def test_envelope_verdict_reads_labels_and_title():
    auto = envelope_verdict({"title": "Refactor banner", "body": "",
                             "labels": [{"name": "Ready-For-Agent"}]})
    assert auto[0] == "auto-apply"
    pause = envelope_verdict({"title": "Add auth rate limiting", "body": "",
                              "labels": [{"name": "ready-for-agent"}]})
    assert pause[0] == "human-approve"


def test_fetch_issue_hits_configured_base(stub_server, monkeypatch):
    monkeypatch.setenv("OH_GH_BASE", stub_server)
    issue = fetch_issue("x/y", 1, "tok")
    assert issue["title"] == "Refactor banner component"


# ------------------------------------------------------ redirect refusal
# urllib replays a manually-supplied Authorization header to whatever origin a
# 3xx names. So a hijacked/hostile redirect hands the credential to a third
# party. The sibling transports refuse 3xx; this helper must too.

class _RedirectStub(BaseHTTPRequestHandler):
    """Answers every request with a 3xx pointing at ``target``."""

    target = None

    def log_message(self, *args):
        pass

    def _go(self):
        self.send_response(302)
        self.send_header("Location", _RedirectStub.target)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = _go
    do_POST = _go


class _LeakStub(BaseHTTPRequestHandler):
    """Stands in for the third-party origin a 3xx points at, recording every
    Authorization header it is handed."""

    hits = 0
    seen_authorization = []

    def log_message(self, *args):
        pass

    def _record(self):
        type(self).hits += 1
        type(self).seen_authorization.append(self.headers.get("Authorization"))
        body = b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _record
    do_POST = _record


def _serve(handler):
    srv = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


@pytest.fixture()
def redirect_server():
    srv, base = _serve(_RedirectStub)
    yield base
    srv.shutdown()
    _RedirectStub.target = None


@pytest.fixture()
def leak_server():
    srv, base = _serve(_LeakStub)
    yield base
    srv.shutdown()
    _LeakStub.hits = 0
    _LeakStub.seen_authorization.clear()


def _run_split(gh_base: str, cloud_base: str, issue: int):
    """Like _run, but with the two bases pointing at different stubs."""
    env = {
        **os.environ,
        "GITHUB_TOKEN": "tok",
        "OPENHANDS_CLOUD_API_KEY": "ohkey",
        "OH_GH_BASE": gh_base,
        "OH_CLOUD_BASE": cloud_base,
    }
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "dispatch_cloud_slice.py"),
         "--repo", "x/y", "--issue", str(issue)],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=30)


def test_start_post_302_does_not_replay_the_cloud_key(stub_server, redirect_server, leak_server):
    """A 3xx on the start POST must be REFUSED, not followed.

    Following it replays `Authorization: Bearer $OPENHANDS_CLOUD_API_KEY` at the
    redirect target, handing the account key to a third party. Regression-tested
    against a live local HTTP 302.
    """
    _RedirectStub.target = f"{leak_server}/steal"
    result = _run_split(stub_server, f"{redirect_server}/api/v1", 1)

    assert _LeakStub.hits == 0, "the start POST's 3xx was followed to another origin"
    assert _LeakStub.seen_authorization == [], "the cloud API key reached a third party"
    assert result.returncode == 1
    assert "failed to start cloud conversation" in result.stderr


def test_issue_fetch_302_does_not_replay_the_token(redirect_server, leak_server):
    """Same guard on the GET side: the GitHub token must not be replayed."""
    _RedirectStub.target = f"{leak_server}/steal"
    result = _run_split(redirect_server, f"{redirect_server}/api/v1", 1)

    assert _LeakStub.hits == 0, "the issue fetch's 3xx was followed to another origin"
    assert _LeakStub.seen_authorization == []
    assert result.returncode == 2