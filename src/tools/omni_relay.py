"""OmniRoute-backed transport for the task-scoped model relay.

This is the missing bridge. `model_relay.RelayTransport` is a one-function
capability -- `__call__(operation, payload) -> bytes` -- and until now nothing
implemented it, so the relay could be tested with a stub but never run.

What this module adds, and why each part is load-bearing:

  * The endpoint and the model are pinned at construction. There is no URL,
    method, or model parameter on the request path, so the guest cannot steer
    inference at an arbitrary target or swap in a different model. That is the
    no-SSRF property the relay contract promises.
  * The upstream credential lives only in this object. It is never placed in
    the request body, never in `repr`, and never in the evidence snapshot.
  * Every fault raises `TransportError`. The relay turns any exception into
    `ModelRelayBlocked`, so raising here is what keeps the path fail-closed.

Three upstream behaviours are treated as FAULTS, not answers, because each one
silently masquerades as a successful inference:

  * an empty body behind HTTP 200 (observed from the Longcat route)
  * `finish_reason: length` -- a truncated answer is not a complete one
  * `finish_reason: tool_calls` with no content -- the model wanted to read the
    repo and was not served. Returning b"" here is what made a healthy free
    model look incapable during qualification.

Live-network use goes through `tests/test_omni_relay_live.py` (opt-in). The
tests in `tests/test_omni_relay.py` are hermetic.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any

# Imported at the top, not re-exported from the bottom: `complete_with_tools`
# is a method on this class and calls into the registry, so the name has to
# resolve at class-definition time on Python 3.9.
from src.tools.omni_relay_tools import (  # noqa: E402
    ToolError,
    ToolRegistry,
    build_tool_request,
    TOOL_DEFINITIONS,
    extract_tool_targets,
)
from src.crew.tool_metrics import ToolCallMetrics  # noqa: E402

__all__ = [
    "OmniRouteTransport",
    "TransportError",
    "build_completion_request",
    "ToolError",
    "ToolRegistry",
    "build_tool_request",
    "TOOL_DEFINITIONS",
]

#: Operations the relay may ask the upstream for. Anything else is refused
#: before a socket is opened, so the operation surface stays as narrow as the
#: capability contract requires.
ALLOWED_OPERATIONS = frozenset({"complete"})

#: Header names whose values are replaced in any evidence or debug output.
_SECRET_KEYS = frozenset({
    "authorization", "api_key", "apikey", "x-api-key", "token", "access_token",
})


class TransportError(Exception):
    """The upstream could not be used. Always fatal; never a fallback.

    `model_relay.TaskScopedModelRelay` converts any exception into
    `ModelRelayBlocked`, so raising here is what keeps the path fail-closed
    instead of handing the guest an empty or truncated answer.
    """


#: Substrings marking a credential inside free text. `_redact` scrubs by key
#: NAME, which does nothing for a secret an upstream echoed inside a message
#: string ("bad key sk-abc123"). These patterns catch that case.
_SECRET_VALUE_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)\b(?:bearer|api[_-]?key|token)\s*[:=]?\s*[A-Za-z0-9_\-]{12,}"),
)


def _scrub_value(text: str) -> str:
    """Redact credential-shaped substrings inside a free-text value."""
    if not isinstance(text, str):
        return text
    out = text
    for pattern in _SECRET_VALUE_PATTERNS:
        out = pattern.sub("[REDACTED]", out)
    return out


def _redact(obj: Any) -> Any:
    """Return a copy of `obj` with credentials removed.

    Two layers, because either alone is insufficient:

      * by KEY NAME -- catches `{"authorization": "Bearer sk-..."}`, the shape
        we control when building a request.
      * by VALUE SHAPE -- catches a secret an UPSTREAM echoed back inside a
        message string. That text is not ours, so key-name matching misses it,
        and it lands in exception messages that get logged.

    Payload content is left intact: it is the task's own data, not a
    credential.
    """
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(k, str) and k.lower() in _SECRET_KEYS:
                out[k] = "[REDACTED]"
            else:
                out[k] = _redact(v)
        return out
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    if isinstance(obj, str):
        return _scrub_value(obj)
    return obj


# --- fleet health reporting -------------------------------------------------
# A real call already pays for the knowledge that a model died upstream, so it
# records that fact for `scripts/fleet_model_probe.py` to read. The probe's 6h
# TTL is a guess; this is evidence. Nothing here may affect the call's outcome.
#
# Same markers as the probe script. Duplicated deliberately: importing a
# `scripts/` module from a production import path would couple the relay to the
# repo layout, and the relay is meant to be droppable. The tests below pin the
# behaviour of this copy; if the probe's markers change, its own tests should be
# re-run against these strings.
_RETIREMENT_MARKERS = (
    "free period has ended",
    "model has been retired",
    "model is deprecated",
    "no longer available",
    "unavailable for free",
    "model not found",
    "not_found",
    "model does not exist",
    "unknown model",
)

_TRANSIENT_MARKERS = (
    "rate limit",
    "too many requests",
    "429",
    "out of credits",
    "per-model billing",
    "quota",
    "insufficient",
    "overloaded",
    "timeout",
    "timed out",
    "temporarily unavailable",
    "didn't answer",
    "service unavailable",
    "503",
    "internal server error",
    "bad gateway",
)

_FLEET_LEDGER_PATH = os.path.expanduser("~/.hermes/fleet/model-probe.json")

# Bound so a long upstream message cannot bloat a long-lived file.
_LEDGER_DETAIL_LIMIT = 400


def _classify_upstream_failure(text: str) -> str:
    """`retired` | `transient` | `unknown`.

    Retirement is checked first on purpose: a body can carry both a quota
    message and a retirement notice, and only one of those means the model is
    never coming back.
    """
    low = text.lower()
    if any(marker in low for marker in _RETIREMENT_MARKERS):
        return "retired"
    if any(marker in low for marker in _TRANSIENT_MARKERS):
        return "transient"
    return "unknown"


def _report_model_failure(model: str, detail: str) -> None:
    """Record an observed retirement in the fleet ledger. Best-effort.

    Only a `retired` verdict writes. A transient fault is deliberately dropped:
    writing it would mark a healthy model dead for a full TTL on the strength
    of one rate limit.

    Never raises. This is observability on a production path -- a crash here
    would turn a successful inference into a failed one, which is the exact
    inversion this module exists to prevent.
    """
    try:
        if _classify_upstream_failure(detail) != "retired":
            return
        # Sanitize again before disk: the ledger outlives the request, and
        # `_redact` was applied to the body, not necessarily to this string.
        safe = _scrub_value(str(detail))
        entry = {
            "verdict": "retired",
            "detail": safe[:_LEDGER_DETAIL_LIMIT],
            "checked_at": time.time(),
            "source": "observed",
        }
        try:
            with open(_FLEET_LEDGER_PATH, encoding="utf-8") as fh:
                cache = json.load(fh)
            if not isinstance(cache, dict):
                cache = {}
        except (OSError, ValueError):
            cache = {}
        cache[model] = entry
        os.makedirs(os.path.dirname(_FLEET_LEDGER_PATH), exist_ok=True)
        with open(_FLEET_LEDGER_PATH, "w", encoding="utf-8") as fh:
            json.dump(cache, fh, indent=2, sort_keys=True)
    except Exception:  # noqa: BLE001 — observability must never break a call
        pass


def _first_choice(parsed: dict[str, Any]) -> dict[str, Any]:
    """Pull choice[0] out of a parsed response, or raise.

    One implementation of the shape checks, shared by the single-completion
    path and the tool loop, so the two cannot drift on what counts as a
    malformed upstream.
    """
    choices = parsed.get("choices")
    if not isinstance(choices, list) or not choices:
        raise TransportError("upstream response carried no choices")
    choice = choices[0]
    if not isinstance(choice, dict):
        raise TransportError("upstream choice was malformed")
    return choice


def build_completion_request(
    *, operation: str, prompt: str, model: str, max_tokens: int = 4000,
) -> dict[str, Any]:
    """Build the upstream request body.

    Split out so the shape can be tested without a socket. The model is an
    explicit argument so the caller cannot smuggle one in through the payload,
    and the transport always passes its own pinned value.
    """
    if operation not in ALLOWED_OPERATIONS:
        raise TransportError(f"operation not permitted: {operation!r}")
    if not isinstance(prompt, str) or not prompt.strip():
        raise TransportError("prompt must be a non-empty string")
    if not isinstance(model, str) or not model.strip():
        raise TransportError("model must be a non-empty string")
    return {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": int(max_tokens),
        "temperature": 0.0,
    }


def _is_tool_error(content: str) -> bool:
    """True when a tool result is an error, not a successful result.

    Tool failures reach the loop in two shapes:
      * a readable string prefixed ``[tool error]`` (a refused/failed call), and
      * ordinary JSON carrying ``"success": false`` — e.g. ``apply_patch`` when
        the patch cannot apply. Missing this second shape (school-core-3ijd) let
        three identical failed patches consume the whole turn budget instead of
        tripping the repeated-failure guard, which is exactly the "tool loop
        exceeded 8 turns without a final answer" symptom this transport is meant
        to prevent.
    """
    stripped = content.lstrip()
    if stripped.startswith("[tool error]"):
        return True
    if stripped.startswith("{"):
        try:
            payload = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            return False
        return isinstance(payload, dict) and payload.get("success") is False
    return False


def _gateway_base_from_env() -> str:
    """The transport's `base_url` for the configured gateway.

    `OMNIROUTE_BASE` is the CREW's variable and it carries an OpenAI-style
    `/v1` suffix (`src/crew/executor.py:15`), because `_omniroute_call` posts
    to `f"{omniroute_base()}/chat/completions"`. THIS transport posts to
    `f"{base_url}/v1/chat/completions"`, so the suffix is stripped exactly
    once -- otherwise the path becomes `/v1/v1/chat/completions`.

    Resolved through the crew's own resolver instead of re-reading the env var
    here: a second reader is how the preflight, the crew and the test guard
    drift onto different hosts (`tests/test_gateway_base_override.py`).
    """
    from src.crew.executor import omniroute_base
    base = omniroute_base()
    return base[:-3] if base.endswith("/v1") else base


#: The per-phase tool-turn cap this build ships. 8 was measured too small for
#: real work (school-core-8mar); 24 gives a phase room to finish.
DEFAULT_MAX_TOOL_TURNS = 24

#: The environment variable that retunes that cap without a code change.
MAX_TOOL_TURNS_ENV = "OMNIROUTE_MAX_TOOL_TURNS"


def resolve_max_tool_turns() -> int:
    """The per-phase tool-turn cap, read from the environment at CALL time.

    `OMNIROUTE_MAX_TOOL_TURNS` makes the cap a KNOB instead of a constant: the
    8 -> 24 raise is unmeasured, so the next live run has to be able to try a
    different value without a code change and a fresh review.

    The environment only supplies the DEFAULT -- a caller that passes its own
    cap keeps it, so a hermetic test that pins its cap is not moved by an
    operator's environment. An unusable value falls back to the default rather
    than raising: a typo must not crash a crew mid-run.
    """
    raw = os.environ.get(MAX_TOOL_TURNS_ENV, "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            value = 0
        if value >= 1:
            return value
    return DEFAULT_MAX_TOOL_TURNS


class OmniRouteTransport:
    """A `RelayTransport` that calls one pinned OmniRoute endpoint.

    The credential is supplied by the operator (or read from the environment)
    and is never observable from the capability surface.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str = "openrouter/inclusionai/ling-3.0-flash-sante:free",
        base_url: str = "http://localhost:20128",
        timeout: float = 180.0,
        max_tokens: int = 4000,
        max_tool_turns: int = DEFAULT_MAX_TOOL_TURNS,
    ) -> None:
        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must be a non-empty string")
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("base_url must be a non-empty string")
        self._api_key = api_key or ""
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)
        self.max_tokens = int(max_tokens)
        #: Upper bound on tool round-trips per completion. A model that never
        #: emits a final answer must exhaust this and raise, not spin.
        #: 8 was measured too small for real work (school-core-8mar). A live
        #: golden-path run spent 16 tool calls across those 8 turns on the
        #: `prime` phase and 14 on `validate`, still needed tools on the last
        #: turn, and hard-raised "tool loop exceeded 8 turns without a final
        #: answer". The forced-text-only turn cannot rescue a phase that is
        #: still mid-work on turn 8 — it only converts a model that has
        #: stopped asking for tools. 24 gives a real phase room to finish.
        #:
        #: The cap is a KNOB, not a constant: `OMNIROUTE_MAX_TOOL_TURNS`
        #: retunes it, because the headroom above 8 has never been spent --
        #: the run that would have exercised 24 turns trips the
        #: repeated-failure guard first.
        #:
        #: The knob is read at the COMPOSITION BOUNDARY (`from_env`), NOT
        #: here. Reading it here moved EVERY transport whose caller did not
        #: pin a cap, including the offline suite, where
        #: `OMNIROUTE_MAX_TOOL_TURNS=1` shortened a two-turn hermetic tool
        #: loop until it raised (greptile P2, #212). A directly-constructed
        #: transport is explicit code and must be reproducible -- no ambient
        #: variable should be able to change what an offline test exercises.
        self.max_tool_turns = max(1, int(max_tool_turns))
        #: Both are recorded on every call so a substituted model is visible
        #: in evidence rather than hidden behind a friendly route name.
        self.requested_model = model
        self.returned_model: str | None = None
        self.last_usage: dict[str, Any] | None = None
        #: Tool usage tracking for the last complete_with_tools call.
        self.last_tool_calls_made: int = 0
        self.last_read_tools_used: bool = False
        #: Tool names in call order for the last call, one entry per call.
        #: The ORDERED companion to `last_read_tools_used`: a boolean
        #: cannot say a read preceded a write (school-core-1vlj).
        self.last_tools_used: list[str] = []
        self.last_tool_outcomes: list[str] = []
        #: Target paths per call, in call order. One LIST per call, because a
        #: multi-file patch targets several; an empty inner list means the call
        #: named no path (school-core-vkwt).
        self.last_tool_paths: list[list[str]] = []
        #: True when the last call's answer came from the forced-text turn
        #: (the tool budget was spent and the model was asked to answer with
        #: no tools advertised). A rescued answer is still an answer, but it
        #: is not the same as an earned one (school-core-smt3).
        self.last_budget_fallback: bool = False

    def __repr__(self) -> str:
        return (
            f"OmniRouteTransport(model={self.model!r}, "
            f"base_url={self.base_url!r}, "
            f"credential={'set' if self._api_key else 'unset'})"
        )

    @property
    def evidence(self) -> dict[str, Any]:
        """Bounded, redacted usage evidence for a run record."""
        return _redact({
            "requested_model": self.requested_model,
            "returned_model": self.returned_model,
            "base_url": self.base_url,
            "credential": "[REDACTED]" if self._api_key else "unset",
            "usage": self.last_usage,
            "tool_calls_made": self.last_tool_calls_made,
            "read_tools_used": self.last_read_tools_used,
            "tools_used": self.last_tools_used,
            "tool_outcomes": self.last_tool_outcomes,
            "tool_paths": self.last_tool_paths,
        })

    def _open(self, req: urllib.request.Request, timeout: float):
        """Indirection so tests can inject a fake response object."""
        return urllib.request.urlopen(req, timeout=timeout)

    def _exchange(self, body: dict[str, Any]) -> dict[str, Any]:
        """POST one built body upstream and return the parsed response.

        Extracted so the single-completion path and the tool-loop path share
        one HTTP, one error report, and one set of upstream-failure checks.
        Duplicating them is how the two paths would drift.
        """
        req = urllib.request.Request(
            f"{self.base_url}/v1/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._api_key}",
            },
            method="POST",
        )

        try:
            with self._open(req, self.timeout) as resp:
                status = getattr(resp, "status", 200)
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            # Include a redacted snippet of the upstream body: without it a
            # quota exhaustion ("out of credits") and a routing error are
            # indistinguishable, and every failure looks the same. `_redact`
            # guards against a body that echoes a credential back.
            detail = ""
            try:
                raw_err = exc.read()
                if raw_err:
                    parsed_err = json.loads(raw_err)
                    detail = _redact(parsed_err.get("error", parsed_err))
                    detail = json.dumps(detail)[:300]
            except Exception:  # noqa: BLE001 — detail is best-effort
                detail = ""
            suffix = f": {detail}" if detail else ""
            # Report before raising: this call already paid for the knowledge.
            # Never alters the outcome — `_report_model_failure` cannot raise.
            _report_model_failure(self.model, f"upstream HTTP {exc.code}{suffix}")
            raise TransportError(
                f"upstream HTTP {exc.code}{suffix}") from None
        except Exception as exc:  # noqa: BLE001 — every fault is fatal
            raise TransportError(
                f"upstream transport failure: {type(exc).__name__}") from None

        if status >= 400:
            raise TransportError(f"upstream HTTP {status}")

        if not raw:
            # HTTP 200 with no body. Observed from the Longcat route. This is
            # an upstream fault, NOT an inference.
            raise TransportError("upstream returned an empty body")

        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError) as exc:
            raise TransportError("upstream returned malformed JSON") from exc

        return parsed

    def __call__(self, operation: str, payload: bytes) -> bytes:
        """Perform one completion. Any fault raises `TransportError`.

        Unchanged by the tool loop: this path serves NO tools, so a
        `finish=tool_calls` response is still a fault rather than a
        half-finished conversation. Call `complete_with_tools` to serve them.
        """
        if not self._api_key:
            raise TransportError("no upstream credential configured")

        if not isinstance(payload, (bytes, bytearray, memoryview)):
            raise TransportError(
                f"payload must be bytes-like, got {type(payload).__name__}")
        try:
            prompt = bytes(payload).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise TransportError("payload is not valid UTF-8") from exc

        body = build_completion_request(
            operation=operation,
            prompt=prompt,
            model=self.model,          # pinned, never caller-supplied
            max_tokens=self.max_tokens,
        )
        parsed = self._exchange(body)
        choice = _first_choice(parsed)

        finish = choice.get("finish_reason")
        if finish == "length":
            # A truncated answer must never be handed back as if complete.
            raise TransportError("upstream response was truncated (finish=length)")
        if finish == "tool_calls":
            # The model asked for a tool it was not served. Returning b""
            # here is the fail-open that made free models look incapable.
            raise TransportError(
                "upstream requested tools; this transport serves none")

        message = choice.get("message")
        if not isinstance(message, dict):
            raise TransportError("upstream message was malformed")
        content = message.get("content")
        if not isinstance(content, str) or not content:
            raise TransportError("upstream returned no content")

        self.returned_model = parsed.get("model")
        self.last_usage = parsed.get("usage")
        return content.encode("utf-8")

    # -- tool loop -----------------------------------------------------------

    def complete_with_tools(
        self, prompt: str, tools: Any, *, max_turns: int | None = None,
        metrics: ToolCallMetrics | None = None,
        system_prompt: str | None = None,
    ) -> bytes:
        """Run a bounded tool loop on this transport and return the answer.

        This is the honest tool path: the allowlisted schemas go out on the
        wire, the model's `tool_calls` are served by the registry, and the
        results come back as tool-role messages until the model stops.

        Deliberately a separate method rather than an overload of `__call__`.
        `__call__` is the one-function `RelayTransport` capability whose
        contract is "one completion or a fault"; folding a loop into it would
        make a tool-using answer indistinguishable from a plain one, and the
        bytes-returning surface has no place to carry the turn log. `__call__`
        keeps its exact fail-closed behaviour on `finish=tool_calls`, because
        with no registry attached it genuinely serves no tools.

        `tools` is any object exposing `definitions()` and `turn(calls)` --
        `ToolRegistry` in practice. Requiring only that narrow pair keeps the
        loop testable against a fake registry.
        """
        if not self._api_key:
            raise TransportError("no upstream credential configured")
        if not isinstance(prompt, str) or not prompt.strip():
            # Checked before any socket is opened, so a blank prompt costs
            # no quota and proves nothing about the model.
            raise TransportError("prompt must be a non-empty string")
        if tools is None or not hasattr(tools, "definitions"):
            raise TransportError(
                "a tool registry is required for the tool loop")

        limit = int(max_turns if max_turns is not None
                    else self.max_tool_turns)
        if limit < 1:
            raise TransportError("max_turns must be at least 1")

        schemas = tools.definitions()
        messages: list[dict[str, Any]] = []
        if isinstance(system_prompt, str) and system_prompt.strip():
            # The caller's role instructions have to reach the model on THIS
            # path too. The executor holds them in `system_prompt` and puts
            # them in `messages` on the tool-less path; sending only the prompt
            # here silently dropped them, so an ordinary student call lost its
            # role and its output requirements (greptile P1, #212).
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        # Reset tool usage tracking for this call. These fields stay for the
        # `evidence` snapshot, but they are shared by every call on this
        # transport - a reader that needs ITS OWN call's numbers reads
        # `metrics` instead (school-core-fosu). The sequence is REASSIGNED,
        # never cleared in place: a caller that captured the previous call's
        # list must keep its own snapshot (school-core-1vlj).
        self.last_tool_calls_made = 0
        self.last_read_tools_used = False
        self.last_tools_used = []
        self.last_tool_outcomes = []
        self.last_tool_paths = []
        self.last_budget_fallback = False
        if metrics is not None:
            # Claim the sink on ENTRY, not on exit. A call that raises has still
            # made the tool calls it made, and its caller must be able to read
            # them (school-core-as12 / school-core-pffo).
            metrics.recorded = True
            metrics.tool_calls = 0
            metrics.read_tools_used = False
            metrics.tools_used = []
            # Parallel to `tools_used`, and reset for the same reason: a
            # reader that took the sink for a second call must not receive the
            # first call's outcomes (school-core-1vlj).
            metrics.tool_outcomes = []
            # Parallel to `tools_used`, reset for the same reason: a reader
            # that took the sink for a second call must not receive the first
            # call's targets (school-core-vkwt).
            metrics.tool_paths = []
            metrics.budget_fallback = False
            # The model is pinned on this transport, so it is known on ENTRY:
            # a failed phase can name the model that failed (school-core-smt3).
            metrics.model_used = self.model
        # Track tool call history for repeated-failure detection.
        _call_history: dict[str, int] = {}  # "name:args" -> count
        _call_results: dict[str, str] = {}  # "name:args" -> last result

        # The tool budget is `limit` turns. ONE more request is allowed after
        # it, and that request advertises NO tools: the model is asked to
        # answer in plain text instead of asking for another tool. A model
        # that never emits a final text turn used to make us throw away
        # `limit` turns of real work and record the phase as failed; now the
        # same work is asked for as a summary. If it asks for tools anyway,
        # the loop still fails closed with the message it always produced
        # (school-core-smt3).
        for _turn in range(limit + 1):
            last_budget_turn = _turn >= limit
            body = build_tool_request(
                operation="complete",
                prompt=prompt,
                model=self.model,          # pinned, never caller-supplied
                max_tokens=self.max_tokens,
                tools=None if last_budget_turn else schemas,
                messages=messages,
            )
            parsed = self._exchange(body)
            choice = _first_choice(parsed)
            if metrics is not None:
                # Whatever happens next, the sink holds the usage of the LAST
                # exchange that really happened (school-core-smt3).
                metrics.usage = parsed.get("usage")

            finish = choice.get("finish_reason")
            if finish == "length":
                # Truncation mid-loop is exactly as fatal as at the end: a
                # half-finished answer is not an answer.
                raise TransportError(
                    "upstream response was truncated (finish=length)")

            message = choice.get("message")
            if not isinstance(message, dict):
                raise TransportError("upstream message was malformed")

            if finish != "tool_calls":
                content = message.get("content")
                if not isinstance(content, str) or not content:
                    raise TransportError("upstream returned no content")
                self.returned_model = parsed.get("model")
                self.last_usage = parsed.get("usage")
                if last_budget_turn:
                    # This answer came from the FORCED-TEXT turn: the tool
                    # budget was spent and the model was asked to answer with
                    # no tools advertised. It is a real answer, but it was
                    # RESCUED rather than earned - and two independent
                    # reviewers flagged that reporting it as a plain success
                    # hides the failure underneath (school-core-smt3).
                    self.last_budget_fallback = True
                    if metrics is not None:
                        metrics.budget_fallback = True
                return content.encode("utf-8")

            calls = message.get("tool_calls")
            if not isinstance(calls, list) or not calls:
                raise TransportError(
                    "upstream asked for tools but sent none")
            if last_budget_turn:
                # The tools were withdrawn on this turn and the model asked for
                # them anyway. Fail closed, with the message this loop has
                # always produced for an exhausted budget.
                raise TransportError(
                    f"tool loop exceeded {limit} turns without a final answer")
            # Track tool usage for enforcement and metrics. The per-call sink is
            # incremented HERE, so two calls on one transport instance cannot
            # read each other's counts (school-core-fosu).
            self.last_tool_calls_made += len(calls)
            if metrics is not None:
                metrics.tool_calls += len(calls)
            for c in calls:
                fn = c.get("function", {}) if isinstance(c, dict) else {}
                name = fn.get("name", "") if isinstance(fn, dict) else ""
                # Record the name in CALL ORDER, from this same parse. A
                # second parse is how the flag and the sequence would
                # drift, and order is the observable a boolean cannot
                # carry (school-core-1vlj).
                #
                # This runs BEFORE `tools.turn` serves the calls, so what
                # is recorded is what the model REACHED FOR: a call the
                # registry then refuses is still an attempt. "Did it reach
                # for a write before reading" is a question about the
                # attempt.
                #
                # This field is NAME-ONLY: a `read_file` on a path that does
                # not exist appends its name exactly the same as a successful
                # one, so `tools_used` alone cannot certify that a read
                # SUCCEEDED. A gate built on this field alone FAILS OPEN -- it
                # passes a phase that wrote after only a refused read.
                #
                # That gap is closed by the PARALLEL `tool_outcomes` list,
                # appended from the result content below, which is why it
                # exists. The gate that reads the two together is
                # src/crew/read_before_write.py, enforced at BOTH sites that
                # read this evidence -- src/core/director.py's production path
                # and src/crew/phase_orchestrator.py's single record site --
                # so a phase that reached for the pen without a certified read
                # is rejected with a visible reason (school-core-1vlj,
                # school-core-ccoj).
                #
                # One entry per call, so len(tools_used) == tool_calls.
                self.last_tools_used.append(name)
                if metrics is not None:
                    metrics.tools_used.append(name)
                # The TARGETS this call named, extracted from the same parse
                # and appended in the SAME iteration, so the lists stay
                # index-aligned. A call with no path (`search`) appends an
                # empty list rather than skipping the slot -- a skipped slot
                # would shift every later call's evidence (school-core-vkwt).
                targets = extract_tool_targets(
                    name, fn.get("arguments", "") if isinstance(fn, dict) else "")
                self.last_tool_paths.append(targets)
                if metrics is not None:
                    metrics.tool_paths.append(targets)
                if name in ("read_file", "search", "list_dir"):
                    self.last_read_tools_used = True
                    if metrics is not None:
                        metrics.read_tools_used = True
            # The assistant turn that made the calls is part of the
            # conversation. Dropping it leaves the upstream looking at a
            # tool result answering a call it never made.
            messages.append({"role": "assistant", "tool_calls": calls})
            # `turn` validates first, then serves; a refused call comes back
            # as readable error CONTENT so the model can correct itself.
            tool_results = tools.turn(calls)
            # Repeated-failure detection: track identical calls and their results.
            for raw, result_msg in zip(calls, tool_results):
                fn = raw.get("function", {}) if isinstance(raw, dict) else {}
                name = fn.get("name", "") if isinstance(fn, dict) else ""
                args_str = fn.get("arguments", "") if isinstance(fn, dict) else ""
                key = f"{name}:{args_str}"
                result_content = result_msg.get("content", "") if isinstance(result_msg, dict) else ""
                # Track served/refused outcome per call, in call order.
                # "ok" if the call was served successfully, "error" if refused.
                # This list lives on metrics so the run record can read it.
                outcome = "ok" if not _is_tool_error(result_content) else "error"
                if metrics is not None:
                    metrics.tool_outcomes.append(outcome)
                if self.last_tool_outcomes is None:
                    self.last_tool_outcomes = []
                self.last_tool_outcomes.append(outcome)
                if key in _call_history:
                    _call_history[key] += 1
                    # Only a call that FAILED counts as a repeated failure.
                    # Repeating a call that SUCCEEDED (listing the same
                    # directory twice, re-reading a file) is harmless, and
                    # aborting the phase on it misattributes the model's
                    # behaviour as a tool failure. The turn budget
                    # (max_tool_turns) remains the backstop against a real
                    # loop, and it reports the truth: turns exhausted.
                    if (
                        _call_results.get(key) == result_content
                        and _is_tool_error(result_content)
                    ):
                        if _call_history[key] >= 3:
                            raise TransportError(
                                f"repeated tool failure: {name} called "
                                f"{_call_history[key]} times with same result"
                            )
                        # Inject hint into the tool result
                        result_msg["content"] = (
                            result_content + "\n\n[HINT: This call already "
                            "failed. Try a different approach.]"
                        )
                else:
                    _call_history[key] = 1
                _call_results[key] = result_content
            messages.extend(tools.as_messages(tool_results))

        raise TransportError(
            f"tool loop exceeded {limit} turns without a final answer")

    @classmethod
    def from_env(cls, **over: Any) -> "OmniRouteTransport":
        """Build a transport using `OMNIROUTE_API_KEY` from the environment.

        The key is read here and nowhere else, so it never has to be threaded
        through a config file, a command line, or a payload.

        This is a CLASSMETHOD, and that is load-bearing: executor.call_model
        constructs its fallback transport with `OmniRouteTransport.from_env()`
        (src/crew/executor.py:541). While this was only a module-level function
        that attribute did not exist, the call raised `AttributeError`, and the
        surrounding bare `except Exception` swallowed it - so the "or can be
        constructed" branch was DEAD and every such phase silently fell through
        to the tool-less `_omniroute_call` path instead of being served tools.
        """
        key = os.environ.get("OMNIROUTE_API_KEY", "")
        if not key:
            raise TransportError("OMNIROUTE_API_KEY is not set")
        if "base_url" not in over:
            # Same env var, same host as the crew's own request path. Without
            # this the tool path posted to the transport default
            # (`http://localhost:20128`) while `_omniroute_call` posted to
            # `omniroute_base()` -- so with OMNIROUTE_BASE set to a remote or
            # tunnelled gateway the two paths hit different hosts, and a crew
            # with no local gateway failed outright (greptile P1, #212).
            over["base_url"] = _gateway_base_from_env()
        if over.get("timeout") is None:
            # `executor.call_model` forwards ITS OWN `timeout`, whose default is
            # `None` (`src/crew/executor.py:524`). Passed through, `__init__`'s
            # `float(timeout)` raised TypeError, the executor's bare
            # `except Exception: t = None` swallowed it, and EVERY phase call
            # that did not name a timeout silently fell through to the
            # tool-less `_omniroute_call` -- so the tool path this PR exists to
            # deliver was dead for the common caller (school-core-jqaf). A
            # `None` timeout means "no override", exactly like the two knobs
            # below; a real value still wins.
            over.pop("timeout", None)
        if "max_tool_turns" not in over:
            # The cap knob is read HERE, where configuration is composed --
            # see `__init__` for why it is not read at every construction
            # site. An explicit argument still wins.
            over["max_tool_turns"] = resolve_max_tool_turns()
        return cls(api_key=key, **over)


# The read-only tool registry lives in `omni_relay_tools` (it is the largest
# part of this capability and reads better on its own). It is imported at the
# top of this module and re-exported in `__all__` so callers have a single
# import surface.


def from_env(**over: Any) -> OmniRouteTransport:
    """Module-level alias for `OmniRouteTransport.from_env`.

    Kept because callers import the name directly
    (`tests/test_omni_relay_live.py`). The implementation and its rationale live
    on the classmethod, so there is one behaviour, not two.
    """
    return OmniRouteTransport.from_env(**over)
