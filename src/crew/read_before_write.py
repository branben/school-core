"""The read-before-implement rule, as a predicate over the tool-call record.

`src/crew/phase_prompts.py:110-111` tells the implement phase:

    You MUST use at least one read_file or search call before implementing.
    If you don't read the code first, your implementation will be rejected.

Nothing checked it. `read_tools_used` was a boolean recorded and read by
nobody that could reject anything, so a phase could skip inspection entirely,
reach for `apply_patch`, and the run would not notice. A rule the system
cannot SAY is a rule it cannot ENFORCE -- which is why this predicate is
written against the recorded sequence (school-core-1vlj).

## What this checks

`phase_prompts.py` states the rule twice, at two strengths:

    :110  at least one read_file or search call before implementing   (floor)
    :105  - Modify files you haven't read                            (strong)
    :107  - Use apply_patch without first reading the target file    (strong)

This module enforces the STRONG form: a write must be certified by a served
read that covers the path being written. The floor follows from it -- a
certified read IS a read -- so there is no separate weaker check to drift
against this one.

## The certification relation

A served read certifies a write to path W when the read's target P overlaps W:

  * `read_file(P)` -- P == W, or dirname(P) == dirname(W). The neighbour case
    is not a loophole: a file that does not exist yet cannot be read, so
    reading a sibling is the only way to inspect the conventions a NEW file
    must match.
  * `list_dir(D)`  -- D == dirname(W). Deliberately the directory itself, NOT
    its whole subtree: `list_dir(".")` certifying every path in the repo made
    the rule free to satisfy, which is the loophole school-core-vkwt closes.
  * `search`       -- never. It takes only a pattern and walks the whole repo,
    so it names no path it could certify. `read_tools_used` still goes True --
    it IS a read tool -- but "grepped somewhere" is not "read this file".

Every target of a multi-file patch must be certified: the prompt forbids
"modify files you haven't read", and a patch is one atomic write.

## Why the lists are indexed, never zipped

`zip(tools_used, tool_outcomes)` truncates to the shorter list, so a short
outcome list silently MOVES EVERY LATER CALL OUT OF VIEW. A predicate built
on zip sees `["read_file", "apply_patch"]` with outcomes `["error"]`, checks
the refused read, never reaches the write, and reports no violation -- the
exact fail-open this gate exists to close. Indexing keeps the write visible
and treats a missing outcome -- or a missing path entry -- as "not
certified", which is the fail-closed direction. `tool_paths` is the third
parallel list, so it is a third chance to build a zip; it is indexed too.
"""
from __future__ import annotations

import posixpath
from typing import Sequence

#: Tools that constitute INSPECTION. Mirrors the read detection at
#: `src/tools/omni_relay.py:728` -- the literal tuple that sets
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


def _norm(path: str) -> str:
    """A repo-relative path in one canonical form.

    `"."` and `""` both mean the repo root, so both normalise to `""`; a
    trailing slash and a leading `"./"` are noise. Without this,
    `list_dir(".")` would not match a top-level write and `list_dir("src/x/")`
    would not match `src/x/y.py`.
    """
    if not isinstance(path, str):
        return ""
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    p = p.rstrip("/")
    if p:
        return p
    # A path that collapses to nothing was the ROOT -- "." or "./" both mean
    # the repository root. Only a genuinely empty input means "no path given",
    # and only that one should fail closed. Normalising the root to "" made
    # `list_dir(".")` unable to certify a top-level write (school-core-vkwt).
    return "." if path.strip() else ""


def _dirname(path: str) -> str:
    """The directory part of a normalised path.

    `"."` for a top-level file, never `""`: the root IS a directory and
    `list_dir(".")` must be able to name it. Returning `""` there made the
    repo root unable to certify a top-level write.
    """
    d = posixpath.dirname(_norm(path))
    return d if d else "."


def _certifies(read_tool: str, read_path: str, write_path: str) -> bool:
    """Whether a served read of `read_path` covers a write to `write_path`."""
    rp = _norm(read_path)
    wp = _norm(write_path)
    if not rp or not wp:
        # A path that normalises to nothing names no file. Certifying it would
        # be trusting an empty string as evidence.
        return False
    if read_tool == "list_dir":
        return rp == _dirname(wp)
    # read_file: the file itself, or a neighbour in the same directory.
    return rp == wp or _dirname(rp) == _dirname(wp)


def _certified_read(outcomes: Sequence[str], index: int) -> bool:
    """Whether the call at `index` was served successfully.

    A missing outcome is NOT a success. Nothing recorded means nothing
    inspected; certifying it anyway would be trusting the absence of
    evidence.
    """
    return index < len(outcomes) and outcomes[index] == "ok"


def _targets_at(
    tool_paths: Sequence[Sequence[str]], index: int
) -> list[str] | None:
    """The targets recorded for call `index`, or `None` when none was recorded.

    `None` and `[]` are both "no target" and both fail closed; they are
    distinguished only so the reason can be accurate.
    """
    if index >= len(tool_paths):
        return None
    entry = tool_paths[index]
    return [str(p) for p in entry] if entry else []


def _covered(
    tools_used: Sequence[str],
    tool_outcomes: Sequence[str],
    tool_paths: Sequence[Sequence[str]],
    upto: int,
    write_path: str,
) -> bool:
    """Whether a SERVED read before index `upto` certifies `write_path`."""
    for j in range(upto):
        tool = tools_used[j]
        if tool not in READ_TOOLS:
            continue
        if not _certified_read(tool_outcomes, j):
            # A REFUSED read is not inspection: the model reached for a read
            # and got nothing back. Only a served read certifies.
            continue
        for read_path in _targets_at(tool_paths, j) or []:
            if _certifies(tool, read_path, write_path):
                return True
    return False


def _first_uncertified_write(
    tools_used: Sequence[str],
    tool_outcomes: Sequence[str],
    tool_paths: Sequence[Sequence[str]],
) -> tuple[int, str | None] | None:
    """`(index, target)` for the first uncertified write, or `None`.

    `target` is `None` when the call named no resolvable target at all -- a
    distinct failure with a different fix, so it gets a distinct reason.
    """
    for index, name in enumerate(tools_used):
        if name not in WRITE_TOOLS:
            continue
        targets = _targets_at(tool_paths, index)
        if not targets:
            return index, None
        for target in targets:
            if not _covered(tools_used, tool_outcomes, tool_paths, index, target):
                return index, target
    return None


def first_write_without_read(
    tools_used: Sequence[str],
    tool_outcomes: Sequence[str],
    tool_paths: Sequence[Sequence[str]],
) -> int | None:
    """Index of the first write not certified by a read before it.

    `None` when the sequence satisfies the rule (including the empty
    sequence -- nothing written, nothing violated).

    The ATTEMPT is what the rule is about -- "did it inspect before it
    reached for the pen". Whether the write landed is a separate question; a
    registry refusal is still a write attempt.
    """
    found = _first_uncertified_write(tools_used, tool_outcomes, tool_paths)
    return None if found is None else found[0]


def violation(
    tools_used: Sequence[str],
    tool_outcomes: Sequence[str],
    tool_paths: Sequence[Sequence[str]],
) -> str | None:
    """The visible reason this sequence breaks the rule, or `None`.

    The string is what a human reads in the run record and what the phase
    result carries as its error, so it names the tool, the position, and --
    when there is one -- the FILE, rather than asserting that something,
    somewhere, went wrong.
    """
    found = _first_uncertified_write(tools_used, tool_outcomes, tool_paths)
    if found is None:
        return None
    index, target = found
    tool = tools_used[index]
    if target is None:
        return (
            f"read-before-implement violated: {tool} was called at position "
            f"{index + 1} of this phase with no resolvable target path -- "
            f"nothing was recorded for this call, or its patch headers could "
            f"not be parsed, so the gate cannot tell what it would write, let "
            f"alone whether that was read. Emit a unified diff with "
            f"'--- a/path' and '+++ b/path' headers, and read the file first."
        )
    reads = "/".join(sorted(READ_TOOLS))
    return (
        f"read-before-implement violated: {tool} at position {index + 1} of "
        f"this phase targets '{target}', which no successful read before it "
        f"covered. Read that file (or list its directory) first, then "
        f"implement. Inspection tools are {reads}; 'search' names no path, so "
        f"it cannot certify one."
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


__all__ = [
    "READ_TOOLS",
    "WRITE_TOOLS",
    "first_write_without_read",
    "violation",
    "phase_can_write",
]
