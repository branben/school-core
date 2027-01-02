"""Per-call tool-call counters (school-core-fosu).

Why this exists
---------------
`OmniRouteTransport.last_tool_calls_made` and `.last_read_tools_used` are
shared mutable fields on the transport instance. Two problems follow:

1. A caller that did not BUILD the transport cannot see them. The
   orchestrator passes `transport=None` when no transport is configured, and
   `call_model` then constructs one from the environment and serves tools on a
   transport the orchestrator never holds - so the phase reports 0 tool calls
   for traffic that really happened.
2. Two calls on ONE transport instance overwrite each other. Each call resets
   the fields on entry, so an interleaved second call erases the first call's
   count before the first call's caller reads it.

`ToolCallMetrics` is the per-call sink: the caller creates one, hands it down
the call path, and reads the numbers that belong to THAT call - even if the
call raised, and even if the transport was built underneath it.

`recorded` carries the tri-state that the bare int cannot: "0 tool calls" and
"nobody recorded anything" are different facts, and a reader that confuses them
reports a lie.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ToolCallMetrics:
    """Counts for ONE completion call. Written by the transport, read by the caller."""

    #: True once a transport has taken responsibility for this sink for its
    #: call. A reader must not treat `tool_calls == 0` as a measurement unless
    #: this is set.
    recorded: bool = False
    tool_calls: int = 0
    read_tools_used: bool = False
    #: Tool names in CALL ORDER for this call, exactly as the transport saw
    #: them. One entry per call, so ``len(tools_used) == tool_calls``; an
    #: entry is ``""`` only when the upstream sent a call with no name.
    #: Empty means no tool was called - "nothing was recorded" is
    #: ``recorded``'s job, not this field's.
    #:
    #: This is the ORDERED companion to ``read_tools_used``. A boolean can
    #: say a read tool was used; it cannot say the read came BEFORE a write,
    #: and "did it inspect before it acted" is a question about order. With
    #: only the boolean the system cannot STATE "wrote without reading", so
    #: an enforcement check would have nothing to read (school-core-1vlj).
    tools_used: list[str] = field(default_factory=list)
    #: Outcome per call, in call order: ``"ok"`` or ``"error"``, classified
    #: from the RESULT CONTENT of each call (``_is_tool_error``) rather than
    #: from a served/refused flag. The registry reports a refusal as error
    #: CONTENT, so the two agree on every refusal path; but a served result
    #: whose body merely LOOKS like an error also reads ``"error"``. That
    #: direction is fail-CLOSED for a gate, and the false-``"ok"`` direction
    #: is unproven (school-core-1vlj).
    #: One entry per tool call, so ``len(tool_outcomes) == tool_calls``.
    #: The outcome-bearing companion to ``tools_used``: together they let a
    #: gate distinguish ``read then write`` from ``write then read``, and
    #: require the read to have SUCCEEDED rather than merely happened.
    tool_outcomes: list[str] = field(default_factory=list)
    #: Target PATHS per call, in call order: one list per call, because a
    #: multi-file patch targets several. An inner empty list means the call
    #: named no path (``search`` walks the repo and takes only a pattern).
    #: One entry per call, so ``len(tool_paths) == tool_calls``.
    #:
    #: This is what makes the STRONG form of the rule checkable -- "did it read
    #: the file it then patched" rather than "did it read anything". The paths
    #: are already parsed at ``omni_relay.py:743``; this carries them
    #: (school-core-vkwt).
    #: The model the transport actually served this call with. Written by the
    #: transport, so a caller that did not build the transport can still name
    #: the model in a FAILED phase's record (school-core-smt3). Empty means
    #: "not recorded", never "no model".
    model_used: str = ""
    #: The upstream `usage` object of the last exchange, when one arrived.
    usage: dict | None = None
    #: True when the answer came from the FORCED-TEXT turn - the tool budget
    #: was spent and the transport asked once more with no tools advertised.
    #: The phase SUCCEEDED, but it was rescued rather than earned, and the
    #: record must say so instead of reporting a plain success
    #: (school-core-smt3).
    budget_fallback: bool = False


def phase_tool_metrics(metrics, transport=None):
    """Read the tool evidence for ONE phase, from the sink that recorded it.

    This is THE truth-reader. The orchestrator and the production director
    path both come through here, so a phase outcome has ONE source of truth
    instead of two construction sites that can disagree about the same event
    (code-quality-gates rule 45: fix ONE construction site).

    The per-call sink wins once a transport has claimed it. The transport's
    legacy attributes are the back-compat fallback, consulted only when the
    sink was never claimed -- which happens when the call never reached a
    tool path at all (no transport, an A2A route, a test stub). In that case
    there is no traffic to report, and an empty sequence is the TRUTH: no
    tool was served, so nothing was written.

    Returns ``(tool_calls, read_tools_used, tools_used, tool_outcomes,
    tool_paths)``.
    The sequences are COPIES: the transport reuses one list across every
    call it serves, so handing the live list to a run record would let a
    later phase rewrite an earlier phase's evidence (school-core-1vlj).
    """
    if metrics is not None and getattr(metrics, "recorded", False):
        return (metrics.tool_calls, metrics.read_tools_used,
                list(metrics.tools_used),
                list(metrics.tool_outcomes),
                [list(p) for p in metrics.tool_paths])
    if transport is not None:
        last_tool_outcomes = getattr(transport, "last_tool_outcomes", None)
        last_tool_paths = getattr(transport, "last_tool_paths", None)
        return (
            int(getattr(transport, "last_tool_calls_made", 0) or 0),
            bool(getattr(transport, "last_read_tools_used", False)),
            list(getattr(transport, "last_tools_used", []) or []),
            list(last_tool_outcomes) if last_tool_outcomes is not None else [],
            [list(p) for p in (last_tool_paths or [])],
        )
    return 0, False, [], [], []


__all__ = ["ToolCallMetrics", "phase_tool_metrics"]
