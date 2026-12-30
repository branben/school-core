#!/usr/bin/env python3
"""Detect absence claims that carry no witness.

An ABSENCE CLAIM asserts that something did NOT happen -- "0 of N", "nothing
was recorded", "never ran", "does not exist". It is the one kind of statement
that cannot be checked by reading the thing it denies: there is nothing to
read. So it must be backed by a WITNESS -- something a reader can go look at:
a backticked command or path, a file with an extension, an absolute or
home-relative path, or a URL.

Why this module exists
----------------------
The claim "0 of 14 real runs succeeded" was asserted for months and framed
months of work. It was taken from a CONSUMER's ledger. The PRODUCER's own
artifacts said otherwise: 45 bookbags (7 green), 59 pipeline-shaped PRs, a
merged PR for a real issue. Nothing flagged the claim because it named nothing
a reader could check. `scripts/failure_shape_lookup.py` already carried the
matching lesson ("an empty ledger is not proof of no work") and had zero
production callers -- the answer-side gap this module closes.

The caller is `scripts/review_gate.py` (check 7), which is a REQUIRED status
check on main. So this runs on every PR whether or not anyone remembers it --
a tool is used if and only if something other than memory calls it.

Precision is the whole design
-----------------------------
A gate that fires on ordinary prose gets muted, and a muted gate protects
nothing. This trigger set was CALIBRATED against the repo's own 1121-commit
message history, not chosen by taste:

  * A bare ``never`` fired on 134 of 157 findings -- almost all of them
    REQUIREMENTS ("must never read as 'no crews in flight'", "can never be
    selected"), which are rules, not observations about the world. So ``never``
    is matched only in empirical collocations ("never ran", "never been
    enforced", "never fired").
  * A sentence containing a modal is a rule: skipped outright.
  * Bare ``nothing`` is not a trigger ("nothing to see here"); only
    "nothing <verb>" is.
  * The witness window is the PARAGRAPH, not the sentence. A commit that cites
    a file or a command anywhere in the same block has named something a
    reader can check.

Re-measured after tightening: see the module's calibration note in the PR.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.failure_shape_lookup import lookup as _shape_lookup

# Phrases that assert something did not happen. Ordered most-specific first;
# the first match wins and is recorded as the trigger.
ABSENCE_TRIGGERS = [
    (r"\b(?:0|zero) of \d+\b", "0 of N"),
    (r"\bnothing (?:was|is|are|has|had|ran|happened|changed|recorded|wrote)\b", "nothing <verb>"),
    (r"\bno evidence\b", "no evidence"),
    (r"\b(?:does|do)\s+not\s+exist\b|\b(?:doesn't|don't) exist\b", "does not exist"),
    (r"\b(?:is|are) absent\b", "is absent"),
    (r"\bno such\b", "no such"),
    # ``never`` ONLY in empirical collocations. See the calibration note above:
    # a bare ``never`` is usually a requirement in this repo's voice.
    (
        r"\bnever\s+(?:been|ran|run|runs|happened|happens|executed|recorded|fired|"
        r"merged|reached|completed|committed|populated|armed|enforced|exercised|"
        r"verified|detected|caught|patched|checked|invoked|driven|drives)\b",
        "never <past-verb>",
    ),
]

# A modal verb before the absence word makes the sentence a RULE ("must never",
# "can never", "should never") rather than an observation. Rules need no
# witness; they need a reader who agrees with the design.
_REQUIREMENT_RE = re.compile(
    r"\b(?:must|can|could|should|would|will|shall|may|might|need)\s+never\b",
    re.IGNORECASE,
)

# An explicit evidence word. Combined with a count (see _has_witness) it is a
# witness written in prose rather than as a path or a command.
_EVIDENCE_WORD_RE = re.compile(
    r"\b(?:verif\w+|measured|checked|confirmed|reproduced|counted)\b",
    re.IGNORECASE,
)

# Things a reader can go look at. A witness is a POINTER, not a proof -- this
# gate checks presence, not truth. That is enough to catch "0 of 14".
_WITNESS_RES = [
    re.compile(r"`[^`\n]+`"),  # a backticked command or path
    re.compile(  # a file with a known extension (covers file.py:12 too)
        r"\b[\w./-]+\.(?:py|sh|json|ya?ml|md|toml|ini|cfg|txt|ts|tsx|js|jsx|rs|go|html)\b"
    ),
    re.compile(r"(?:^|[\s(])(?:~|\.{1,2})?/[\w./~+-]+"),  # absolute or home-relative path
    re.compile(r"https?://\S+"),
]


def _paragraphs(text: str) -> list[str]:
    return [b for b in re.split(r"\n\s*\n", text) if b.strip()]


def _sentences(text: str) -> list[str]:
    """Split `text` into sentence-ish units, one per line and per terminator."""
    out: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        for part in re.split(r"(?<=[.!?])\s+", line):
            part = part.strip().lstrip("-*\u2022 \t")
            if part:
                out.append(part)
    return out


def _has_witness(text: str) -> bool:
    if any(rx.search(text) for rx in _WITNESS_RES):
        return True
    # An explicit evidence word plus a count is a witness in prose:
    # "does not exist in the CLI (verified: zero matches for 'scout')". This
    # does not rescue the historical claim ("0 of 14 real runs succeeded"),
    # which names no evidence word at all.
    return bool(_EVIDENCE_WORD_RE.search(text) and re.search(r"\d", text))


def _shape_hint(sentence: str) -> str:
    """Name the known evidence shape this claim resembles, if any.

    Always returns a non-empty string so a reader is never left without a
    pointer to the lesson.
    """
    try:
        matches = _shape_lookup(sentence)
    except Exception:  # pragma: no cover - lookup is defensive by contract
        matches = []
    parts: list[str] = []
    for m in matches[:2]:
        if isinstance(m, (tuple, list)) and len(m) >= 2:
            parts.append(f"shape {m[0]}: {m[1]}")
        else:
            parts.append(str(m))
    return "; ".join(parts) or "unclassified absence claim"


def find_unsupported_absence_claims(text: str) -> list[dict]:
    """Return every absence claim in `text` that names no witness.

    Each finding: {"sentence", "trigger", "shape_hint"}. An empty list means
    either no absence claim was made, or every one of them sat in a paragraph
    that pointed at something a reader can check.
    """
    findings: list[dict] = []
    for block in _paragraphs(text):
        if _has_witness(block):
            continue
        for sentence in _sentences(block):
            if _REQUIREMENT_RE.search(sentence):
                continue
            trigger = None
            for pattern, label in ABSENCE_TRIGGERS:
                if re.search(pattern, sentence, re.IGNORECASE):
                    trigger = label
                    break
            if trigger is None:
                continue
            findings.append({
                "sentence": sentence,
                "trigger": trigger,
                "shape_hint": _shape_hint(sentence),
            })
    return findings


def main(argv: list[str] | None = None) -> int:
    """Print findings for text on stdin. Exit 1 when anything is unsupported."""
    import json

    text = sys.stdin.read()
    findings = find_unsupported_absence_claims(text)
    print(json.dumps(findings, indent=2))
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
