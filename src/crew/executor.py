import json
import os
import uuid
from pathlib import Path
import urllib.request
import urllib.error
from typing import Optional

# Re-export PhaseOrchestrator for callers that expect it in executor.
try:
    from src.crew.phase_orchestrator import PhaseOrchestrator  # noqa: F401
except Exception:  # pragma: no cover
    PhaseOrchestrator = None  # type: ignore

OMNIROUTE_BASE = "http://localhost:20128/v1"
A2A_BASE = "http://localhost:20128/a2a"


def _resolve_base(env_name: str, default: str) -> str:
    """The configured base for a gateway transport.

    Env-overridable so a gateway that is NOT on this host works: a container
    cannot see the operator's localhost, and a tunnelled gateway has a public
    URL. Unset or blank keeps the historical default byte-identical.
    """
    raw = (os.environ.get(env_name) or "").strip()
    return raw.rstrip("/") if raw else default


def omniroute_base() -> str:
    """The OpenAI-compatible base the crew calls (default: local gateway)."""
    return _resolve_base("OMNIROUTE_BASE", OMNIROUTE_BASE)


def a2a_base() -> str:
    """The A2A base the crew falls back to (default: local gateway)."""
    return _resolve_base("A2A_BASE", A2A_BASE)
# Env-only credential. There is deliberately NO baked-in fallback: a default
# key in source would leak to anyone with the repository (one shipped here
# before and had to be rotated). Fail loudly at use time when unset.
API_KEY = os.environ.get("OMNIROUTE_API_KEY", "").strip()

COMBO_MAP = {
    # Specialized roles — each role has a specific tool domain and model assignment.
    # Roles replace the old fungible "student" agents. Domain determines role;
    # score determines whether the role is qualified for the task difficulty.
    "searcher": "auto/best-free",
    "executor": "auto/best-free",
    "reviewer": "auto/best-free",
    "browser": "auto/best-free",
    # Free routes that answer a TOOL-CALL request (measured 2026-12-22).
    # They are candidates, not defaults: the router's epsilon-greedy bandit
    # explores/exploits them and their outcomes get RECORDED - which is
    # impossible for a combo outside this pool (record_outcome drops unknown
    # combos). Listed first so that, when a combo retires, the point-of-use
    # fallback prefers a known-live route over a retired one.
    "auto/best-coding": "auto/best-coding",
    "openrouter/auto": "openrouter/auto",
    "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b": "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b",
    "nvidia/nvidia/nemotron-3-ultra-550b-a55b": "nvidia/nvidia/nemotron-3-ultra-550b-a55b",
    "nvidia/poolside/laguna-xs-2.1": "nvidia/poolside/laguna-xs-2.1",
    "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b": "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b",
    "groq/qwen3.8-27b": "groq/qwen3.8-27b",
    "agy/gemini-3.5-flash-high": "agy/gemini-3.5-flash-high",
    "agy/claude-sonnet-4-6": "agy/claude-sonnet-4-6",
    "mistral/mistral-small-latest": "mistral/mistral-small-latest",
    "coder": "mistral/codestral-latest",
    # A2A fallback (agent-to-agent protocol)
    "openhands": "a2a/antigravity",
    "a2a-agent": "a2a/antigravity",
}

#: The pool the crew falls back to when every other candidate is retired.
#: It is a POOL, not a slug: it fans out across providers, so one dead
#: connection inside it is one failure, not the whole route (school-core-smt3).
SAFE_DEFAULT_COMBO = "auto/best-free"

#: Where the fleet health ledger lives. Overridable so tests are hermetic and
#: never read the operator's real home directory.
LEDGER_PATH_ENV = "MODEL_PROBE_LEDGER"
DEFAULT_LEDGER_PATH = "~/.hermes/fleet/model-probe.json"


def _ledger_path() -> str:
    return os.path.expanduser(
        os.environ.get(LEDGER_PATH_ENV) or DEFAULT_LEDGER_PATH)


def _load_ledger() -> dict:
    """The fleet health ledger, or {} when it is missing or unreadable.

    An absent ledger means "we know nothing", which is NOT the same as
    "everything is broken" - so it must not remove candidates.
    """
    try:
        path = _ledger_path()
        if not os.path.exists(path):
            return {}
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _is_retired(combo: str, ledger: dict) -> bool:
    entry = ledger.get(combo)
    return isinstance(entry, dict) and entry.get("verdict") == "retired"


def filter_healthy_combos(combos: list[str]) -> list[str]:
    """Filter out combos known to be retired/unhealthy.

    Reads the fleet ledger (`MODEL_PROBE_LEDGER`, default
    `~/.hermes/fleet/model-probe.json`). With no ledger, or an empty one, the
    input is returned unchanged: not knowing is not the same as knowing a
    candidate is broken.

    When EVERY candidate is retired, the retired list is NOT returned - that
    would send traffic to known-dead credentials. The pool fallback is used
    instead, because a pool fans out across providers instead of pinning one
    expired key.
    """
    ledger = _load_ledger()
    if not ledger:
        return combos
    healthy = [c for c in combos if not _is_retired(c, ledger)]
    if healthy:
        return healthy
    if not _is_retired(SAFE_DEFAULT_COMBO, ledger):
        return [SAFE_DEFAULT_COMBO]
    return combos


def _healthy_combo(combo: str) -> str:
    """The combo to actually serve: never a retired one when a live one exists.

    `select_combo` keeps its contract (it returns what the router chose, and
    the router's experience stays recorded against that choice). This is the
    check at the point of USE - the combo that leaves the building. A retired
    slug answers 401, and it was reachable because the router's candidate
    pool is every value in COMBO_MAP (school-core-smt3).
    """
    ledger = _load_ledger()
    if not ledger or not _is_retired(combo, ledger):
        return combo
    try:
        from src.core.router_experience import combo_candidates_from
        candidates = combo_candidates_from(COMBO_MAP)
    except Exception:
        candidates = []
    alternatives = [c for c in candidates
                    if c != combo
                    and not c.startswith("a2a/")
                    and not _is_retired(c, ledger)]
    if alternatives:
        return alternatives[0]
    if not _is_retired(SAFE_DEFAULT_COMBO, ledger):
        return SAFE_DEFAULT_COMBO
    return combo


# LoRA adapter keys are dynamically resolved at call_model time.
# When agent_name starts with "lora-", the suffix is the domain
# (e.g. "lora-python-testing"), and call_model prepends an adapter
# activation prefix to the system prompt. The actual model used
# for inference is the base model (COMBO_MAP["coder"]).
_LORA_PREFIX = "lora-"

# ── ACRouter: outcome-feedback routing (arXiv:2606.22902) ──────────────────
# Combo selection is treated as an experience-gathering agent. Instead of a
# fixed COMBO_MAP lookup, call_model consults a persistent epsilon-greedy
# bandit (RouterExperience) that learns which combo actually works per role.
# The director records each routing outcome (success + review quality) from
# run_task via record_routing_outcome(); the router uses that to bias future
# selections while still exploring. Until a role has any experience, the
# static COMBO_MAP remains the cold-start default.
import os as _os

_ROUTER_PATH = _os.environ.get("ROUTER_EXPERIENCE_PATH")
if _ROUTER_PATH == "":
    _ROUTER_PATH = None  # in-memory only (used by tests)
elif _ROUTER_PATH is None:
    _ROUTER_PATH = str(Path(__file__).parent.parent.parent / "data" / "router_experience.json")

_ROUTER = None
_LAST_SELECTED_COMBO: dict = {}  # agent_name -> combo actually used (per call)
_LAST_TOOL_AUGMENTED: dict = {}  # agent_name -> whether tools were available


def _get_router():
    """Lazily construct the shared ACRouter singleton (module-level)."""
    global _ROUTER
    if _ROUTER is None:
        from src.core.router_experience import RouterExperience, combo_candidates_from

        _ROUTER = RouterExperience(
            candidates=combo_candidates_from(COMBO_MAP),
            default_resolver=lambda agent: COMBO_MAP.get(agent),
            file_path=_ROUTER_PATH,
            exploration_rate=float(_os.environ.get("ROUTER_EXPLORATION_RATE", "0.15")),
            protocol_of=combo_protocol,
        )
    return _ROUTER


def select_combo(agent_name: str, tool_augmented: bool = False) -> str:
    """ACRouter entry point: pick the combo for *agent_name*.

    Falls back to the static COMBO_MAP when there is no experience for the
    role yet. Remembers the chosen combo so the outcome can be recorded
    against the exact combo that was used.

    Args:
        tool_augmented: Whether tools are available in this run. Uses a
            separate experience track so blind and tool-augmented data
            don't contaminate each other.
    """
    combo = _get_router().select_combo(agent_name, tool_augmented=tool_augmented)
    _LAST_SELECTED_COMBO[agent_name] = combo
    # Track whether this selection was tool-augmented for outcome recording.
    _LAST_TOOL_AUGMENTED[agent_name] = tool_augmented
    return combo


def invalidate_router_experience(tool_augmented: Optional[bool] = None) -> int:
    """Invalidate ACRouter experience records.

    Call this when tools are first wired to clear stale blind-run experience.
    Returns the number of contexts invalidated.
    """
    return _get_router().invalidate(tool_augmented=tool_augmented)


def record_routing_outcome(
    agent_name: str, success: bool, quality: float = 1.0,
    tool_augmented: Optional[bool] = None,
) -> None:
    """Record the outcome of routing *agent_name* (used by the director).

    Records against the combo that select_combo() last chose for this agent.
    Quality is in [0, 1] (e.g. normalized review score).

    Args:
        tool_augmented: Whether tools were available. If None, uses the
            value from the last select_combo call for this agent.
    """
    combo = _LAST_SELECTED_COMBO.get(agent_name) or COMBO_MAP.get(agent_name)
    if combo is None:
        return
    if tool_augmented is None:
        tool_augmented = _LAST_TOOL_AUGMENTED.get(agent_name, False)
    _get_router().record_outcome(
        agent_name, combo, success=success, quality=quality,
        tool_augmented=tool_augmented,
    )


def _resolve_lora_adapter(agent_name: str) -> Optional[str]:
    """If *agent_name* starts with ``lora-``, extract the domain.

    Returns the domain name (e.g. ``"python-testing"``) or ``None``
    if the name is not a LoRA adapter key.
    """
    if agent_name.startswith(_LORA_PREFIX):
        return agent_name[len(_LORA_PREFIX):]
    return None

# Domain → Role mapping. When a task comes in with a given domain,
# the director routes it to the specialized role that handles that domain.
DOMAIN_ROLE_MAP = {
    "code-search": "searcher",
    "debugging": "searcher",
    "python-testing": "coder",
    "python-coding": "coder",
    "code-implementation": "coder",
    "code-review": "reviewer",
    "adversarial-review": "reviewer",
    "git-operations": "executor",
    "terminal": "executor",
    "web-automation": "browser",
    "_default": "coder",
}


def get_role_for_domain(domain: str) -> str:
    """Map a task domain to the specialized role that handles it."""
    return DOMAIN_ROLE_MAP.get(domain, DOMAIN_ROLE_MAP["_default"])


class ExecutorError(Exception):
    pass


def _resolve_api_key() -> str:
    """Return the configured OmniRoute API key, failing if it is unset.

    Raises ExecutorError when OMNIROUTE_API_KEY is missing so callers never
    silently send an empty Authorization header.
    """
    if not API_KEY:
        raise ExecutorError(
            "OMNIROUTE_API_KEY is not set. Set it in your environment "
            "(see .env.example) before calling model endpoints."
        )
    return API_KEY


A2A = "a2a"


def combo_protocol(combo: str) -> str:
    """The protocol class of *combo* (school-core-txcb).

    The router partitions its candidate pool by this so a role is never served
    a combo of a different protocol. A mismatch is not a model choice -- it is
    a different call shape: protocol, payload, credential. An ``a2a/`` combo
    dispatches to the A2A protocol (see ``call_model``); everything
    else is an OpenAI-compatible chat completion.
    """
    return A2A if combo.startswith(f"{A2A}/") else "chat"


def _omniroute_call(combo: str, messages: list, timeout: int, tools=None) -> dict:
    body = {
        "model": combo,
        "messages": messages,
        "temperature": 0.3,
        "max_tokens": 4096,
        "stream": False,
    }
    if tools is not None:
        if hasattr(tools, "definitions"):
            try:
                tools = tools.definitions()
                if callable(tools):
                    tools = tools()
            except Exception:
                pass
        if isinstance(tools, (list, tuple)):
            body["tools"] = list(tools)
    req = urllib.request.Request(
        f"{omniroute_base()}/chat/completions",
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_resolve_api_key()}",
            "User-Agent": "OpenCode/1.0",
        },
        method="POST",
    )
    raw = None
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
            return json.loads(raw)
    except urllib.error.HTTPError as e:
        detail = e.read().decode()[:500] if e.fp else str(e)
        raise ExecutorError(f"OmniRoute HTTP {e.code}: {detail}")
    except urllib.error.URLError as e:
        raise ExecutorError(f"OmniRoute connection failed: {e.reason}")
    except json.JSONDecodeError as e:
        preview = raw[:300] if raw else "empty response"
        raise ExecutorError(f"Invalid JSON: {e} | raw: {preview}")


def _a2a_call(
    task_text: str,
    *,
    system_prompt: Optional[str] = None,
    timeout: int = 120,
    task_id: Optional[str] = None,
    model: Optional[str] = None,
) -> str:
    tid = task_id or f"task-{uuid.uuid4().hex[:12]}"

    parts = []
    if system_prompt:
        parts.append({"type": "text", "text": system_prompt})
    parts.append({"type": "text", "text": task_text})

    params = {
        "id": tid,
        "sessionId": f"ses-{uuid.uuid4().hex[:12]}",
        "message": {
            "role": "user",
            "parts": parts,
        },
    }
    # The A2A smart-routing skill defaults to model "auto", which picks from
    # the free pool — fine when the pool is healthy, but a dead pool (expired
    # openrouter connections, 403 free-tier walls) turns every fallback into a
    # timeout. An explicit model pins the fallback to a known-live provider.
    # Env-overridable so ops can repoint without a code change.
    a2a_model = model or os.environ.get("A2A_FALLBACK_MODEL")
    if a2a_model:
        params["metadata"] = {"model": a2a_model}

    body = {
        "jsonrpc": "2.0",
        "id": "a2a-1",
        "method": "message/send",
        "params": params,
    }
    req = urllib.request.Request(
        a2a_base(),
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_resolve_api_key()}",
            "User-Agent": "OpenCode/1.0",
        },
        method="POST",
    )
    raw = None
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
            data = json.loads(raw)
    except urllib.error.HTTPError as e:
        detail = e.read().decode()[:500] if e.fp else str(e)
        raise ExecutorError(f"A2A HTTP {e.code}: {detail}")
    except urllib.error.URLError as e:
        raise ExecutorError(f"A2A connection failed: {e.reason}")
    except json.JSONDecodeError as e:
        preview = raw[:300] if raw else "empty response"
        raise ExecutorError(f"A2A invalid JSON: {e} | raw: {preview}")

    result = data.get("result", {})
    task = result.get("task", {})
    state = task.get("state", "unknown")

    # If still running, poll once (in practice message/send usually completes)
    if state in ("pending", "working"):
        return _a2a_poll(tid, timeout=timeout)

    artifacts = result.get("artifacts", [])
    if not artifacts:
        meta = result.get("metadata", {})
        raise ExecutorError(
            f"A2A task {tid} completed with no artifacts (state={state}, meta={meta})"
        )

    # Concatenate all text artifacts
    texts = []
    for a in artifacts:
        if a.get("type") == "text":
            texts.append(a.get("content", ""))
    if not texts:
        meta = result.get("metadata", {})
        raise ExecutorError(
            f"A2A task {tid} completed but no text artifacts (types: {[a.get('type') for a in artifacts]}, meta={meta})"
        )
    return "\n\n".join(texts)


def _a2a_poll(task_id: str, timeout: int = 120) -> str:
    import time

    deadline = time.monotonic() + timeout
    last_state = "pending"

    while time.monotonic() < deadline:
        body = {
            "jsonrpc": "2.0",
            "id": "a2a-poll",
            "method": "tasks/get",
            "params": {"id": task_id},
        }
        req = urllib.request.Request(
            a2a_base(),
            data=json.dumps(body).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {_resolve_api_key()}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode())
        except Exception:
            time.sleep(5)
            continue

        result = data.get("result", {})
        task = result.get("task", {})
        state = task.get("state", "unknown")
        last_state = state

        if state == "completed":
            artifacts = result.get("artifacts", [])
            texts = [
                a.get("content", "")
                for a in artifacts
                if a.get("type") == "text"
            ]
            return "\n\n".join(texts) if texts else ""

        if state in ("failed", "canceled", "error"):
            error = task.get("error", {}).get("message", "unknown error")
            raise ExecutorError(f"A2A task {task_id} {state}: {error}")

        time.sleep(3)

    raise ExecutorError(
        f"A2A task {task_id} did not complete within {timeout}s "
        f"(last state: {last_state})"
    )


CLOUD_TIMEOUT = 45  # Auto/best-free dream stack (6 providers, auto-failover) — generous timeout
CLOUD_HEALTH_TIMEOUT = 5  # Quick ping for cloud availability check


def cloud_available() -> bool:
    """Check if cloud (OmniRoute) is reachable. Returns False on any error."""
    try:
        req = urllib.request.Request(
            f"{omniroute_base()}/models",
            headers={
                "Authorization": f"Bearer {_resolve_api_key()}",
                "User-Agent": "OpenCode/1.0",
            },
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=CLOUD_HEALTH_TIMEOUT) as resp:
            return resp.status == 200
    except Exception:
        return False


def call_model(
    agent_name: str,
    prompt: str,
    system_prompt: Optional[str] = None,
    timeout: Optional[int] = None,
    phase: Optional[str] = None,
    transport=None,
    tools=None,
    root=None,
    task_description: Optional[str] = None,
    extra_context: Optional[str] = None,
    metrics=None,
) -> str:
    # Resolve LoRA adapter: if agent_name is "lora-{domain}", prepend
    # an adapter activation prefix to the system prompt and call the
    # base model (coder) instead of an unmapped key.
    lora_domain = _resolve_lora_adapter(agent_name)
    if lora_domain:
        adapter_prefix = (
            f"[ACTIVATE ADAPTER: {lora_domain}]\n"
            f"You are a domain-tuned model for {lora_domain}. "
            f"Apply the learned patterns.\n\n"
        )
        if system_prompt:
            system_prompt = adapter_prefix + system_prompt
        else:
            system_prompt = adapter_prefix
        agent_name = "coder"  # Use base model for actual inference

    # Phase wiring: when a phase is provided, inject the phase system prompt
    # and resolve the tool subset for that phase.
    phase_tools = None
    if phase:
        try:
            from src.crew.phase_prompts import (
                get_phase_prompt, filter_tools_for_phase,
                build_phase_system_prompt,
            )
            phase_prompt = get_phase_prompt(phase)
            if task_description or extra_context:
                phase_prompt = build_phase_system_prompt(
                    phase, task_description=task_description or "",
                    extra_context=extra_context or "",
                ) or phase_prompt
            if phase_prompt:
                if system_prompt:
                    system_prompt = phase_prompt + "\n\n" + system_prompt
                else:
                    system_prompt = phase_prompt
        except Exception:
            pass

        # Resolve tool schemas.
        if tools is None:
            if root is not None:
                try:
                    from src.tools.omni_relay_tools import ToolRegistry
                    reg = ToolRegistry(root=root, read_only=(phase != "implement"))
                    tools = reg.definitions()
                    if callable(tools):
                        tools = tools()
                except Exception:
                    tools = None
            else:
                try:
                    from src.tools.omni_relay_tools import TOOL_DEFINITIONS
                    tools = [t for t in TOOL_DEFINITIONS]
                except Exception:
                    tools = None
        if isinstance(tools, (list, tuple)):
            try:
                from src.crew.phase_prompts import filter_tools_for_phase
                phase_tools = filter_tools_for_phase(list(tools), phase)
            except Exception:
                phase_tools = list(tools)
        elif hasattr(tools, "definitions"):
            try:
                from src.crew.phase_prompts import filter_tools_for_phase
                defs = tools.definitions()
                if callable(defs):
                    defs = defs()
                phase_tools = filter_tools_for_phase(list(defs), phase)
            except Exception:
                try:
                    phase_tools = tools
                except Exception:
                    phase_tools = None
        else:
            phase_tools = tools

    # ACRouter: pick the combo through the outcome-feedback router (falls
    # back to the static COMBO_MAP on cold start). The chosen combo is
    # remembered so the director can record the outcome later.
    combo = select_combo(agent_name, tool_augmented=bool(phase and phase_tools))
    if not combo:
        raise ExecutorError(f"Unknown agent '{agent_name}' — no combo mapped")
    # The combo that leaves the building must be a live one. The router's
    # candidate pool is every value in COMBO_MAP, and the fleet ledger marks
    # several of those retired (expired keys -> 401). The router keeps its own
    # contract and its experience record; this is the check at the point of
    # USE (school-core-smt3).
    healthy = _healthy_combo(combo)
    if healthy != combo:
        combo = healthy
        _LAST_SELECTED_COMBO[agent_name] = combo
    if metrics is not None:
        metrics.model_used = combo
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    # Route: A2A (agent-to-agent) or OmniRoute (cloud).
    # Role-based tool dispatch: each role gets a tailored system prompt injected
    # by the director before call_model is invoked. This function handles only
    # the transport layer.
    if combo.startswith(f"{A2A}/"):
        return _a2a_call(
            task_text=prompt,
            system_prompt=system_prompt,
            timeout=timeout or 120,
        )

    # Phase transport path: use complete_with_tools when a transport is given
    # (or can be constructed) so tools are actually served.
    if phase:
        t = transport
        if t is None and root is not None:
            # Construct from env ONLY when there is a repo root to serve tools
            # from. A rootless phase call has no filesystem for the tools to act
            # on: the fallback registry's `turn()` returns [], so the model's
            # tool_calls are never answered and the loop fails closed at
            # max_tool_turns -- turning a call that used to be answered into a
            # TransportError (greptile P1, #212). Rootless calls keep the
            # tool-less path they had before `from_env` became a live classmethod.
            # An explicitly-passed `transport` is unaffected: the caller owns it.
            # The transport is pinned to the SELECTED combo. Building it
            # without a model used the transport's own default - a slug the
            # fleet ledger marks retired - so the router's choice was ignored
            # and the request went to a dead credential (school-core-smt3).
            try:
                from src.tools.omni_relay import OmniRouteTransport
                t = OmniRouteTransport.from_env(model=combo, timeout=timeout)
            except Exception:
                t = None
        if t is not None:
            try:
                # Build a registry-like object for turn() support.
                reg = None
                if hasattr(phase_tools, "definitions"):
                    reg = phase_tools
                elif isinstance(phase_tools, (list, tuple)):
                    # Wrap list into a minimal registry using ToolRegistry if root given
                    if root is not None:
                        try:
                            from src.tools.omni_relay_tools import ToolRegistry
                            base = ToolRegistry(root=root, read_only=(phase != "implement"))
                            # filter definitions
                            allowed = {d.get("function", {}).get("name") for d in phase_tools}
                            class _Filtered:
                                def definitions(self):
                                    return [d for d in base.definitions()
                                            if d.get("function", {}).get("name") in allowed]
                                def turn(self, calls):
                                    return base.turn(calls)
                                def as_messages(self, results):
                                    return base.as_messages(results)
                            reg = _Filtered()
                        except Exception:
                            reg = None
                    else:
                        # Wrap list in a lightweight object (no turn support)
                        class _ListTools:
                            def __init__(self, defs):
                                self._defs = defs
                            def definitions(self):
                                return list(self._defs)
                            def turn(self, calls):
                                return []
                            def as_messages(self, results):
                                return results if isinstance(results, list) else []
                        reg = _ListTools(phase_tools)
                if reg is not None:
                    # `system_prompt` already carries the phase prompt: the
                    # block above merges them (`system_prompt = phase_prompt +
                    # "\n\n" + system_prompt`). Sending it as a real system
                    # message is what the tool-less path does via `messages`,
                    # so the tool path must send it too -- otherwise an
                    # ordinary call loses its role instructions and output
                    # requirements (greptile P1, #212). It must NOT also be
                    # prepended to the user turn, or the phase prompt is sent
                    # twice.
                    # `metrics` is the caller's per-call sink. Passing it is what
                    # lets the orchestrator see the traffic even when IT did not
                    # build the transport (school-core-fosu).
                    out = t.complete_with_tools(
                        prompt, reg, metrics=metrics,
                        system_prompt=system_prompt)
                    if isinstance(out, (bytes, bytearray)):
                        return out.decode("utf-8", errors="replace")
                    return str(out)
            except Exception as _transport_exc:
                # A transport was available but the call failed. Do NOT silently
                # fall back to a different (possibly expired) provider; surface
                # the real error so callers can diagnose it.
                raise ExecutorError(
                    f"transport call failed for phase '{phase}': {_transport_exc}"
                ) from _transport_exc

    # Default (hermetic / no-transport) path: include tools in body.
    result = _omniroute_call(
        combo, messages, timeout or CLOUD_TIMEOUT,
        tools=phase_tools if phase else None,
    )

    choices = result.get("choices", [])
    if not choices:
        raise ExecutorError(f"No choices in response: {json.dumps(result)[:300]}")
    return choices[0]["message"]["content"]
