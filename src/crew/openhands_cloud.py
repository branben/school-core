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

import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional, Protocol
from urllib.parse import quote

__all__ = [
    "OpenHandsCloudBlocked",
    "OpenHandsCloudError",
    "OpenHandsCloudRunAccepted",
    "OpenHandsCloudTransportError",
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

# The client-side ORDER NUMBER. OpenHands Cloud has no idempotency field on
# POST /api/v1/app-conversations (measured against the published OpenAPI
# spec, 2026-12-18), but GET /api/v1/app-conversations/search takes an
# OPTIONAL ``title__contains`` filter, and that filter is a true SUBSTRING
# match (live-verified 2026-12-18). So the title is where the order number
# can live -- and that is enough to find a prior run instead of starting a
# second one for work that already exists.
_KEY_MARKER = "sc-"
_SEARCH_LIMIT = 10


class OpenHandsCloudBlocked(RuntimeError):
    """The adapter cannot run because it is not configured (fail closed)."""


class OpenHandsCloudError(RuntimeError):
    """The cloud API was reachable but the request failed or ended badly."""


class OpenHandsCloudTransportError(OpenHandsCloudError):
    """No complete HTTP response arrived (timeout, connection reset).

    This is the AMBIGUOUS failure. Unlike a parsed HTTP status -- where the
    service told us what happened -- a transport failure leaves the start
    POST's outcome UNKNOWN: the request may have reached the service and been
    accepted before the reply was lost. Treating it as "nothing started" makes
    the caller retry on another backend and run the same work twice.
    """


class OpenHandsCloudRunAccepted(OpenHandsCloudError):
    """The backend accepted the work, but the result could not be read back.

    Distinct from ``OpenHandsCloudError`` so callers can tell "nothing
    started" (safe to fall through to another backend) from "work is in
    flight on the cloud" (starting another backend would duplicate it).
    """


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


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Raise on any 3xx so the manually-supplied ``Authorization`` header is
    never replayed to a different origin (UrllibTransport)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)


class UrllibTransport:
    """Real transport: standard-library only, Bearer auth from the key.

    Redirects are deliberately refused, not followed: ``urlopen`` would
    otherwise replay the ``Authorization: Bearer`` header to whatever origin
    the 3xx points at, handing the account key to a third party.
    """

    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._opener = urllib.request.build_opener(_NoRedirectHandler())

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
            with self._opener.open(req, timeout=timeout) as resp:
                return resp.status, resp.read().decode(errors="ignore")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(errors="ignore")
        except urllib.error.URLError as e:
            # No complete response: the request may still have been received.
            raise OpenHandsCloudTransportError(
                f"OpenHands Cloud connection failed: {e.reason}"
            ) from e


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
    # The client-side order number for this unit of work. None derives it
    # from the repository + task; an explicit value wins, so a caller that
    # knows a better identity (an issue number) can bind the number to it.
    # It sits LAST on purpose: inserting it earlier would shift the
    # positional slots of the timeout fields for any existing caller.
    idempotency_key: Optional[str] = None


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

    def proposal_text(self, diffs: Optional[dict] = None, diff_cap: int = 12000) -> str:
        """A reviewable description of the cloud proposal.

        The review spine judges *this* text, so it must carry the actual work
        (changed files, bounded diffs, PR links), not just a status line.
        """
        parts = [self.summary()]
        changed = list(self.changes or [])
        parts.append(
            "changed files ({}):\n{}".format(
                len(changed),
                "\n".join(
                    f"  {ch.get('status', '?')}: {ch.get('path', '')}" for ch in changed
                ),
            )
        )
        if diffs:
            budget = diff_cap
            chunks = []
            for ch in changed:
                diff = (diffs or {}).get(ch.get("path", "")) or ""
                if not diff or budget <= 0:
                    continue
                chunks.append(f"--- {ch.get('path')} ---\n{diff[:budget]}")
                budget -= len(diff)
            if chunks:
                parts.append("diff (bounded):\n" + "\n".join(chunks))
        if self.pull_requests:
            links = [
                pr.get("html_url") or f"#{pr.get('number')}" for pr in self.pull_requests
            ]
            parts.append("pull requests: " + ", ".join(links))
        if self.cost_usd is not None:
            parts.append(f"cost_usd: {self.cost_usd}")
        return "\n".join(parts)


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

    # ---------------------------------------------------------- order number

    def _idempotency_key(self, request: OpenHandsCloudRequest) -> str:
        """The order number for one unit of work.

        The number always carries the REPOSITORY as well as the work, because
        the search endpoint is account-wide and has no repository filter: two
        repositories sharing work text must not share a number, or one issue
        would adopt the other's run. An explicit key wins over the task text,
        so the SAME work always carries the SAME number -- which is what lets
        a retry recognise its own prior run instead of adopting a stranger's.

        The number is always a hash: the title is shown to a third party, so
        it must not carry the work's text.
        """
        raw = f"{request.repository}\x00{request.idempotency_key or request.task}"
        return hashlib.sha256(str(raw).encode("utf-8")).hexdigest()[:16]

    def _title_for(self, request: OpenHandsCloudRequest, key: str) -> str:
        """The conversation title, carrying the order number.

        The number rides in the title because the title is the only field
        the search endpoint can filter on without knowing an id.
        """
        base = request.title or f"school-core: {request.task[:60]}"
        return f"[{_KEY_MARKER}{key}] {base}"

    def _run_timeout(self, request: OpenHandsCloudRequest) -> float:
        return (
            DEFAULT_RUN_TIMEOUT_SECONDS
            if request.run_timeout_seconds is None
            else request.run_timeout_seconds
        )

    def find_runs(self, key: str) -> list[dict]:
        """Conversations whose title carries this order number.

        The search endpoint needs no id -- every parameter is optional
        (measured 2026-12-18) -- which is exactly what a lost reply needs.
        """
        needle = quote(f"{_KEY_MARKER}{key}", safe="")
        try:
            status, body = self._transport.request(
                "GET",
                f"/api/v1/app-conversations/search?title__contains={needle}"
                f"&limit={_SEARCH_LIMIT}",
                None,
                timeout=30,
            )
        except OpenHandsCloudTransportError as e:
            # A search that cannot see anything is NOT proof that nothing ran.
            # Treating it as "no prior run" would start a second run for work
            # that may already be in flight -- the duplicate this whole path
            # exists to prevent -- so fail closed and let the caller fall
            # through to another backend.
            raise OpenHandsCloudError(
                f"conversation search unreachable (transport failure): {e}"
            ) from e
        if status != 200:
            raise OpenHandsCloudError(
                f"conversation search failed (HTTP {status}): {body[:200]}"
            )
        try:
            data = json.loads(body)
        except json.JSONDecodeError as e:
            raise OpenHandsCloudError(f"conversation search: invalid JSON: {e}") from e
        items = data.get("items") if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise OpenHandsCloudError(
                "conversation search returned an unexpected payload "
                f"(expected a list): {str(data)[:200]}"
            )
        return [item for item in items if isinstance(item, dict)]

    def reconcile(self, key: str, run_timeout: float) -> Optional[dict]:
        """Find a prior run for this order number; adopt it when it is ours.

        Returns the start-task shape ``run()`` already understands, or None
        when there is nothing to adopt. The rules, in order:

        * a run that finished in ERROR is not adopted -- a failed attempt is
          a failed attempt, and a fresh attempt is legitimate;
        * a run that finished successfully IS adopted -- the work is done,
          so re-running it would waste the spend and lose the result;
        * a run whose status cannot be read is adopted only while it is
          young enough to still be in flight (newer than the run timeout).
          Otherwise it is a dead run, and adopting a dead run forever would
          park the work with no way out.

        Mirrors the GitHub publication path: reconcile before writing, and
        adopt what the provider already holds.
        """
        candidates = self.find_runs(key)
        if not candidates:
            return None
        candidates.sort(
            key=lambda item: str(item.get("created_at") or ""), reverse=True
        )
        for item in candidates:
            conv_id = str(item.get("id") or "")
            if not conv_id:
                continue
            try:
                state = self.get_conversation(conv_id)
                status = str(state.get("execution_status") or "").lower()
            except OpenHandsCloudError:
                status = ""  # UNKNOWN -- the age rule below decides.
            if status in _EXEC_TERMINAL_BAD:
                continue
            if status not in _EXEC_TERMINAL_OK:
                age = _age_seconds(item.get("created_at"))
                if age is None or age > run_timeout:
                    # An UNREADABLE status is adopted only while it can still
                    # be in flight. A creation time we cannot read is not
                    # proof of that, and adopting such a run on every retry
                    # would park the work with no way out.
                    continue
            return {
                "id": f"reconciled-{conv_id}",
                "status": "READY",
                "app_conversation_id": conv_id,
            }
        return None

    def _recover(self, key: str, run_timeout: float) -> Optional[dict]:
        """Reconcile after an ambiguous write, without masking the ambiguity.

        A failed search here must not replace the REAL problem (the lost
        reply) with a different one, so the failure is swallowed and the
        caller reports the ambiguity it already has.
        """
        try:
            return self.reconcile(key, run_timeout)
        except OpenHandsCloudError:
            return None

    def start(self, request: OpenHandsCloudRequest) -> dict:
        """POST the conversation. Returns the start task (``id`` + ``status``).

        Reconcile BEFORE the write: when a prior run for this order number
        exists it is adopted, rather than starting a second conversation for
        work that already exists.
        """
        key = self._idempotency_key(request)
        run_timeout = self._run_timeout(request)
        content = [{"type": "text", "text": request.task}]
        payload: dict[str, Any] = {
            "initial_message": {"content": content},
            "selected_repository": request.repository,
            "title": self._title_for(request, key),
        }
        if request.branch:
            payload["selected_branch"] = request.branch
        if request.llm_model:
            payload["llm_model"] = request.llm_model
        adopted = self.reconcile(key, run_timeout)
        if adopted is not None:
            return adopted
        try:
            status, body = self._transport.request(
                "POST", "/api/v1/app-conversations", payload, timeout=60
            )
        except OpenHandsCloudTransportError as e:
            # The start POST's outcome is UNKNOWN -- it may have been accepted
            # before the reply was lost. Reconcile before reporting the
            # ambiguity, so work that WAS accepted is adopted rather than
            # left unreachable.
            recovered = self._recover(key, run_timeout)
            if recovered is not None:
                return recovered
            raise OpenHandsCloudRunAccepted(
                f"start POST outcome unknown (transport failure): {e}"
            ) from e
        if status not in (200, 201):
            if 400 <= status < 500:
                # The service answered and refused: definitely NOT accepted,
                # so falling through to another backend is safe.
                raise OpenHandsCloudError(
                    f"OpenHands Cloud start rejected (HTTP {status}): {body[:300]}"
                )
            recovered = self._recover(key, run_timeout)
            if recovered is not None:
                return recovered
            raise OpenHandsCloudRunAccepted(
                f"OpenHands Cloud start outcome unknown (HTTP {status}): {body[:300]}"
            )
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError as e:
            # A 2xx with an unreadable body means the work may be accepted but
            # its handle is lost: ambiguous, not a clean failure.
            recovered = self._recover(key, run_timeout)
            if recovered is not None:
                return recovered
            raise OpenHandsCloudRunAccepted(
                f"OpenHands Cloud start: reply unreadable after acceptance: {e}"
            ) from e
        if not isinstance(parsed, dict):
            # Accepted-but-unreadable: there is no task id to poll, yet the
            # service may have begun work. Ambiguous, never a plain error.
            recovered = self._recover(key, run_timeout)
            if recovered is not None:
                return recovered
            raise OpenHandsCloudRunAccepted(
                f"OpenHands Cloud start: reply was not an object "
                f"({type(parsed).__name__})"
            )
        return parsed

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
        if not isinstance(data, list):
            # Fail closed: a wrong-shaped 200 is a response failure, not an
            # empty success. Reporting "no changes" here would hide the break.
            raise OpenHandsCloudError(
                f"git/changes returned an unexpected payload (expected a list): {str(data)[:200]}"
            )
        return data

    def get_diff(self, conversation_id: str, path: str) -> str:
        """The unified diff for one changed path (empty string when unchanged)."""
        from urllib.parse import quote

        status, body = self._transport.request(
            "GET",
            f"/api/v1/app-conversations/{conversation_id}/git/diff?path={quote(path)}",
            None,
            timeout=30,
        )
        if status != 200:
            raise OpenHandsCloudError(f"git/diff failed (HTTP {status}): {body[:200]}")
        return body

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
        """Start a conversation and block until it finishes, then report.

        Once the API accepts the work, any failure to read the result back is
        raised as ``OpenHandsCloudRunAccepted`` (a subclass of
        ``OpenHandsCloudError``) so the caller can tell "nothing started"
        from "work is in flight on the cloud; do not duplicate it".
        """
        key = self._idempotency_key(request)
        started = self.start(request)
        task_id = started.get("id")
        if not task_id:
            # The service answered 2xx but carried no task id: accepted-but-
            # unreadable, i.e. ambiguous. Do not let the caller duplicate it.
            # The order number can still name the run it accepted.
            recovered = self._recover(key, self._run_timeout(request))
            if recovered is None:
                raise OpenHandsCloudRunAccepted(
                    f"start returned no task id: {json.dumps(started)[:200]}"
                )
            started = recovered
            task_id = started.get("id")

        start_timeout = (
            self._start_timeout
            if request.start_timeout_seconds is None
            else request.start_timeout_seconds
        )
        run_timeout = self._run_timeout(request)
        try:
            conv_id = started.get("app_conversation_id") or self._wait_for_ready(
                str(task_id), start_timeout
            )
            conv = self._wait_for_completion(str(conv_id), run_timeout)
            changes = self.get_changes(str(conv_id))
        except OpenHandsCloudRunAccepted:
            raise
        except OpenHandsCloudError as e:
            raise OpenHandsCloudRunAccepted(str(e)) from e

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


def _age_seconds(created_at: Any) -> Optional[float]:
    """How long ago a conversation was created (None when unparseable)."""
    if not created_at:
        return None
    text = str(created_at).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - when).total_seconds()


def body_default(task: dict) -> str:
    """A short, safe description of a failed start task (never the credential)."""
    return json.dumps({k: v for k, v in task.items() if k != "session_api_key"})[:200]
