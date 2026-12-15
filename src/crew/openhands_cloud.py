"""OpenHands Cloud adapter for the crew's escalation path.

An OpenHands Cloud conversation runs the agent in *their* sandbox on *their*
compute; school-core starts it and reads the result back. Keeping the cloud
agent off the critical path is deliberate: it is an escalation backend, used
when the local crew cannot answer, and its work is a *proposal* that the
review spine judges.

Contract
--------
* start a conversation, wait for the sandbox to be ready, wait for the run to
  finish, and report the diff + any pull requests;
* never merge, approve, push or publish -- the adapter exposes no such method,
  and the caller must not gain one. A cloud agent writes code; school-core
  decides whether it ships.
* fail CLOSED when the credential is missing (``OpenHandsCloudBlocked``)
  rather than silently doing nothing.

Measured API shapes (app.all-hands.dev, 2026-12-15)
---------------------------------------------------
    POST /api/v1/app-conversations                    -> {"id": <start task>, "status": "WORKING"}
    GET  /api/v1/app-conversations/start-tasks?ids=.. -> [ {status, app_conversation_id} ]   (a LIST)
    GET  /api/v1/app-conversations?ids=<conv>         -> [ {execution_status, sandbox_status,
                                                            pr_number, pull_requests, metrics} ]
    GET  /api/v1/app-conversations/<conv>/git/changes -> [ {status, path} ]
    GET  /api/v1/app-conversations/<conv>/git/diff?path=<p>
    POST /api/v1/app-conversations/<conv>/send-message

Credentials are env-only (``OPENHANDS_API_KEY``); a key is never a default, is
never logged, and never appears in an exception message.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol

__all__ = [
    "OpenHandsCloudBlocked",
    "OpenHandsCloudError",
    "OpenHandsCloudRequest",
    "OpenHandsCloudResult",
    "OpenHandsCloudTransport",
    "UrllibTransport",
    "OpenHandsCloudClient",
    "openhands_cloud_available",
    "openhands_cloud_repo",
]

DEFAULT_BASE_URL = "https://app.all-hands.dev"
DEFAULT_START_TIMEOUT_SECONDS = 600.0
DEFAULT_RUN_TIMEOUT_SECONDS = 1800.0
DEFAULT_POLL_INTERVAL_SECONDS = 10.0

# Statuses returned by /start-tasks. Anything else is "still working".
_START_TERMINAL_OK = {"READY"}
_START_TERMINAL_BAD = {"ERROR", "FAILED"}
# Statuses on the conversation's execution_status field once the run is over.
_EXEC_TERMINAL_OK = {"finished", "completed", "success"}
_EXEC_TERMINAL_BAD = {"error", "failed", "stopped", "cancelled", "canceled"}


class OpenHandsCloudBlocked(RuntimeError):
    """The adapter cannot run because it is not configured (fail closed)."""


class OpenHandsCloudError(RuntimeError):
    """The cloud API was reachable but the request failed or ended badly."""


def openhands_cloud_available() -> bool:
    """True when an OpenHands Cloud API key is present in the environment."""
    return bool(os.environ.get("OPENHANDS_API_KEY", "").strip())


def openhands_cloud_repo() -> str:
    """The repository a cloud conversation should target.

    ``OPENHANDS_CLOUD_REPO`` wins, then the workflow's ``SCHOOL_REPO``, then a
    sane default. Env-only so an operator can repoint without a code change.
    """
    for key in ("OPENHANDS_CLOUD_REPO", "SCHOOL_REPO"):
        value = os.environ.get(key, "").strip()
        if value:
            return value
    return "branben/school-core"


class OpenHandsCloudTransport(Protocol):
    """Minimal HTTP surface, so tests can script it without a network."""

    def request(
        self, method: str, path: str, body: Optional[dict] = None, timeout: float = 60
    ) -> tuple[int, str]:  # pragma: no cover - protocol
        ...


class UrllibTransport:
    """Real transport: standard-library only, Bearer auth from the key."""

    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")

    def request(
        self, method: str, path: str, body: Optional[dict] = None, timeout: float = 60
    ) -> tuple[int, str]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self._base_url + path,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "school-core/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read().decode(errors="ignore")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(errors="ignore")
        except urllib.error.URLError as e:
            raise OpenHandsCloudError(f"OpenHands Cloud connection failed: {e.reason}") from e


@dataclass
class OpenHandsCloudRequest:
    """One unit of work to hand to a cloud agent."""

    task: str
    repository: str
    branch: Optional[str] = None
    title: Optional[str] = None
    llm_model: Optional[str] = None
    # None means "use the client's configured timeout"; 0 is a real value
    # (used by tests to force an immediate fail-closed timeout).
    start_timeout_seconds: Optional[float] = None
    run_timeout_seconds: Optional[float] = None


@dataclass
class OpenHandsCloudResult:
    """What a finished cloud conversation produced.

    ``would_merge`` is always False: the adapter is a producer of proposals,
    never a merger. It exists so callers cannot mistake an escalation for a
    shipped change.
    """

    conversation_id: str
    execution_status: str
    sandbox_status: str = ""
    changes: list[dict] = field(default_factory=list)
    pull_requests: list[dict] = field(default_factory=list)
    cost_usd: Optional[float] = None
    conversation_ui_url: str = ""
    would_merge: bool = False

    def summary(self) -> str:
        prs = ", ".join(
            pr.get("html_url") or f"#{pr.get('number')}" for pr in self.pull_requests
        ) or "none"
        return (
            f"OpenHands Cloud conversation {self.conversation_id}: "
            f"{self.execution_status}, {len(self.changes)} file(s) changed, "
            f"PR: {prs}"
        )


class OpenHandsCloudClient:
    """Start-and-read client for OpenHands Cloud conversations."""

    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        *,
        transport: Optional[OpenHandsCloudTransport] = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        start_timeout_seconds: float = DEFAULT_START_TIMEOUT_SECONDS,
    ) -> None:
        key = (api_key or "").strip()
        if not key:
            raise OpenHandsCloudBlocked(
                "OPENHANDS_API_KEY is not set; the OpenHands Cloud backend is "
                "unavailable (fail closed)."
            )
        self._transport = transport or UrllibTransport(key, base_url)
        self.transport = self._transport  # public handle for callers/tests
        self._sleep = sleep
        self._monotonic = monotonic
        self._poll_interval = poll_interval_seconds
        self._start_timeout = start_timeout_seconds

    # ------------------------------------------------------------- primitives

    def start(self, request: OpenHandsCloudRequest) -> dict:
        """POST the conversation. Returns the start task (``id`` + ``status``)."""
        content = [{"type": "text", "text": request.task}]
        payload: dict[str, Any] = {
            "initial_message": {"content": content},
            "selected_repository": request.repository,
            "title": request.title or f"school-core: {request.task[:60]}",
        }
        if request.branch:
            payload["selected_branch"] = request.branch
        if request.llm_model:
            payload["llm_model"] = request.llm_model
        status, body = self._transport.request(
            "POST", "/api/v1/app-conversations", payload, timeout=60
        )
        if status not in (200, 201):
            raise OpenHandsCloudError(
                f"OpenHands Cloud start failed (HTTP {status}): {body[:300]}"
            )
        try:
            return json.loads(body)
        except json.JSONDecodeError as e:
            raise OpenHandsCloudError(f"OpenHands Cloud start: invalid JSON: {e}") from e

    def get_start_task(self, task_id: str) -> dict:
        """One poll of a start task. The endpoint returns a JSON *list*."""
        status, body = self._transport.request(
            "GET", f"/api/v1/app-conversations/start-tasks?ids={task_id}", None, timeout=30
        )
        if status != 200:
            raise OpenHandsCloudError(f"start-tasks poll failed (HTTP {status}): {body[:200]}")
        try:
            data = json.loads(body)
        except json.JSONDecodeError as e:
            raise OpenHandsCloudError(f"start-tasks: invalid JSON: {e}") from e
        if isinstance(data, list):
            return data[0] if data else {}
        if isinstance(data, dict):
            items = data.get("items") or data.get("start_tasks")
            if isinstance(items, list) and items:
                return items[0]
            return data
        return {}

    def get_conversation(self, conversation_id: str) -> dict:
        """The conversation's state (status fields, pull requests, metrics)."""
        status, body = self._transport.request(
            "GET", f"/api/v1/app-conversations?ids={conversation_id}", None, timeout=30
        )
        if status != 200:
            raise OpenHandsCloudError(f"conversation read failed (HTTP {status}): {body[:200]}")
        try:
            data = json.loads(body)
        except json.JSONDecodeError as e:
            raise OpenHandsCloudError(f"conversation read: invalid JSON: {e}") from e
        if isinstance(data, list):
            return data[0] if data else {}
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return data["items"][0] if data["items"] else {}
        return data if isinstance(data, dict) else {}

    def get_changes(self, conversation_id: str) -> list[dict]:
        """The list of changed files (``status`` + ``path``)."""
        status, body = self._transport.request(
            "GET", f"/api/v1/app-conversations/{conversation_id}/git/changes", None, timeout=30
        )
        if status != 200:
            raise OpenHandsCloudError(f"git/changes failed (HTTP {status}): {body[:200]}")
        try:
            data = json.loads(body)
        except json.JSONDecodeError as e:
            raise OpenHandsCloudError(f"git/changes: invalid JSON: {e}") from e
        return data if isinstance(data, list) else []

    # ------------------------------------------------------------- state machine

    def _wait_for_ready(self, task_id: str, timeout: float) -> str:
        deadline = self._monotonic() + timeout
        while self._monotonic() < deadline:
            task = self.get_start_task(task_id)
            state = str(task.get("status", "")).upper()
            if state in _START_TERMINAL_OK:
                conv_id = task.get("app_conversation_id")
                if not conv_id:
                    raise OpenHandsCloudError(
                        f"start task {task_id} is READY but carried no conversation id"
                    )
                return str(conv_id)
            if state in _START_TERMINAL_BAD:
                detail = task.get("detail") or task.get("error") or body_default(task)
                raise OpenHandsCloudError(f"start task {task_id} ended {state}: {detail}")
            self._sleep(self._poll_interval)
        raise OpenHandsCloudError(
            f"start task {task_id} timed out after {timeout:g}s (still not READY)"
        )

    def _wait_for_completion(self, conversation_id: str, timeout: float) -> dict:
        deadline = self._monotonic() + timeout
        while self._monotonic() < deadline:
            conv = self.get_conversation(conversation_id)
            state = str(conv.get("execution_status", "")).lower()
            if state in _EXEC_TERMINAL_BAD:
                raise OpenHandsCloudError(
                    f"OpenHands Cloud conversation {conversation_id} ended {state}"
                )
            if state in _EXEC_TERMINAL_OK:
                return conv
            self._sleep(self._poll_interval)
        raise OpenHandsCloudError(
            f"conversation {conversation_id} timed out after {timeout:g}s"
        )

    # ------------------------------------------------------------- entry point

    def run(self, request: OpenHandsCloudRequest) -> OpenHandsCloudResult:
        """Start a conversation and block until it finishes, then report."""
        started = self.start(request)
        task_id = started.get("id")
        if not task_id:
            raise OpenHandsCloudError(f"start returned no task id: {json.dumps(started)[:200]}")

        start_timeout = (
            self._start_timeout
            if request.start_timeout_seconds is None
            else request.start_timeout_seconds
        )
        run_timeout = (
            DEFAULT_RUN_TIMEOUT_SECONDS
            if request.run_timeout_seconds is None
            else request.run_timeout_seconds
        )
        conv_id = started.get("app_conversation_id") or self._wait_for_ready(
            str(task_id), start_timeout
        )
        conv = self._wait_for_completion(str(conv_id), run_timeout)
        changes = self.get_changes(str(conv_id))

        metrics = conv.get("metrics") or {}
        pull_requests = conv.get("pull_requests") or []
        return OpenHandsCloudResult(
            conversation_id=str(conv_id),
            execution_status=str(conv.get("execution_status", "")),
            sandbox_status=str(conv.get("sandbox_status", "")),
            changes=changes,
            pull_requests=pull_requests if isinstance(pull_requests, list) else [],
            cost_usd=metrics.get("accumulated_cost") if isinstance(metrics, dict) else None,
            conversation_ui_url=str(conv.get("conversation_ui_url", "")),
            would_merge=False,
        )


def body_default(task: dict) -> str:
    """A short, safe description of a failed start task (never the credential)."""
    return json.dumps({k: v for k, v in task.items() if k != "session_api_key"})[:200]
