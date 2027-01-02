"""The read-before-implement rule, as a predicate over the tool-call record.

`src/crew/phase_prompts.py:110-111` tells the implement phase:

    You MUST use at least one read_file or search call before implementing.
    If you don't read the code first, your implementation will be rejected.

Nothing checked it. `read_tools_used` was a boolean recorded and read by
nobody that could reject anything, so a phase could skip inspection entirely,
reach for `apply_patch`, and the run would not notice. A rule the system
cannot SAY is a rule it cannot ENFORCE -- which is why this predicate is
written against the recorded sequence (school-core-1vlj).

## What this can and cannot check

`tools_used` and `tool_outcomes` record tool NAMES, not paths or arguments.
So the strong reading of the rule -- "did it read the file it then patched?"
-- is not checkable from this record, and this module does not pretend
otherwise. What it checks is the weaker rule the prompt actually states:
before the phase reached for a write tool, had it successfully read ANYTHING?

That is satisfiable on every path, including creating a new file: a
`list_dir` or a `read_file` of a neighbour is enough inspection, which is
what the prompt asks for.

## Why the outcome list is indexed, never zipped

`zip(tools_used, tool_outcomes)` truncates to the shorter list, so a short
outcome list silently MOVES EVERY LATER CALL OUT OF VIEW. A predicate built
on zip sees `["read_file", "apply_patch"]` with outcomes `["error"]`, checks
the refused read, never reaches the write, and reports no violation -- the
exact fail-open this gate exists to close. Indexing keeps the write visible
and treats a missing outcome as "not certified", which is the fail-closed
direction.
"""
from __future__ import annotations

from typing import Sequence

#: Tools that constitute INSPECTION. Mirrors the read detection at
#: `src/tools/omni_relay.py:726` -- the literal tuple that sets
#: `read_tools_used` -- so the gate and the metric agree on what a read is.
#: (An earlier draft of this comment cited a `_is_read_tool` helper. No such
#: symbol exists in the repo; the detection is that literal tuple.)
READ_TOOLS: frozenset[str] = frozenset({"read_file", "search", "list_dir"})

#: Tools that WRITE. Kept explicit rather than derived, because a write tool
#: the gate does not name is a write it cannot catch -- it would fail OPEN on
#: exactly the tool it was written for. A test pins this set against the
#: per-phase tool registry (`_PHASE_TOOLS`), so a phase that gains a write
#: tool breaks the test instead of escaping the gate.
WRITE_TOOLS: frozenset[str] = frozenset({"apply_patch"})


def _certified_read(outcomes: Sequence[str], index: int) -> bool:
    """Whether the call at `index` was served successfully.

    A missing outcome is NOT a success. Nothing recorded means nothing
    inspected; certifying it anyway would be trusting the absence of
    evidence.
    """
    return index < len(outcomes) and outcomes[index] == "ok"


def first_write_without_read(
    tools_used: Sequence[str], tool_outcomes: Sequence[str]
) -> int | None:
    """Index of the first write reached for with no successful read before it.

    `None` when the sequence satisfies the rule (including the empty
    sequence -- nothing written, nothing violated).
    """
    read_succeeded = False
    for index, name in enumerate(tools_used):
        if name in READ_TOOLS:
            # A REFUSED read is not inspection: the model reached for a read
            # and got nothing back. Only a served read certifies the phase
            # looked at the code.
            if _certified_read(tool_outcomes, index):
                read_succeeded = True
            continue
        if name in WRITE_TOOLS and not read_succeeded:
            # The ATTEMPT is what the rule is about -- "did it inspect before
            # it reached for the pen". Whether the write landed is a separate
            # question; a registry refusal is still a write attempt.
            return index
    return None


def violation(
    tools_used: Sequence[str], tool_outcomes: Sequence[str]
) -> str | None:
    """The visible reason this sequence breaks the rule, or `None`.

    The string is what a human reads in the run record and what the phase
    result carries as its error, so it names the tool and the position rather
    than asserting that something, somewhere, went wrong.
    """
    index = first_write_without_read(tools_used, tool_outcomes)
    if index is None:
        return None
    reads = "/".join(sorted(READ_TOOLS))
    return (
        f"read-before-implement violated: {tools_used[index]} was called at "
        f"position {index + 1} of this phase with no successful read "
        f"({reads}) before it. Inspect the code first, then implement."
    )


def phase_can_write(phase: str) -> bool:
    """Whether this phase is ADVERTISED a write tool.

    The advertisement map is the single source of truth for that:
    `phase_prompts.get_phase_tools` decides which tools a phase is offered
    (`_PHASE_TOOLS`), and `executor.call_model` builds its registry with
    `read_only=(phase != "implement")`.

    A phase that is never offered a write tool cannot write one -- the
    registry refuses the call, so nothing can land. Gating such a phase
    would reject an attempt that was never a risk, and would report it as a
    violation of a rule the phase was never subject to. Only a phase that
    CAN write is gated.
    """
    from src.crew.phase_prompts import get_phase_tools
    return bool(WRITE_TOOLS & set(get_phase_tools(phase or "")))
