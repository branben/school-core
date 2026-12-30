"""The single acceptance predicate.

Acceptance was derived in THREE places that disagreed by construction:

- ``src/core/director.py`` keyed on the finding CLASS (``issue_class in
  BLOCKING_CLASSES``);
- ``issue_bridge.py`` and ``conductor.py`` keyed on SEVERITY — and the two
  severity sites differed from each other by one tier (CRITICAL only vs
  CRITICAL-or-HIGH).

The disagreement was not academic: the default posture emits
``verification_skipped`` at ``Severity.LOW`` when the verify gate could not
run, so the severity-keyed sites accepted work whose own record said the gate
never ran.

This module is the ONE definition. The three sites must CALL it, and
``tests/test_acceptance_single_source.py`` fails if a second copy of the rule
appears — because the existence of a second copy is the defect.

The rule it encodes is the UNION of the three: the CLASS axis the director used
(a blocking class vetoes at ANY severity) AND the SEVERITY axis the other two
used (CRITICAL/HIGH vetoes unless the class is explicitly advisory). The union
is never more permissive than any of the three sites, and it keeps the
documented advisory classes advisory.

``src/core/acceptance.py`` must never import ``src/core/director.py`` (director
imports this module); keeping it dependency-free is what makes the re-export
safe.
"""
from __future__ import annotations

import math

# Issue classes that indicate non-functional code. A blocking finding vetoes
# acceptance at whatever severity the path emits — a veto that depends on a
# severity the path never produces is unreachable code.
#
# ``verification_skipped`` is included (issue #139 C4 posture): an unrunnable
# verify gate must not accept work. The *reusable* gate keeps its visible
# soft-skip (``verify_gate.py`` still returns ``skipped`` without raising); this
# set is the review-acceptance posture, so "gate could not run" fail-closes
# here regardless of ``VERIFY_GATE_STRICT``.
#
# ``entire_finding`` is the class the sync review path already assigns to a
# blocking ``entire`` sensor finding (``issue_bridge.py:2839``); naming it here
# keeps that shape vetoing through the same set.
BLOCKING_CLASSES = frozenset({
    "runtime_failure",
    "not_executable",
    "timeout",
    "verify_failed",
    "verify_gate_error",
    "verification_skipped",
    "entire_finding",
})

# The ``entire`` sensor emits SEVERITY-shaped findings with no ``issue_class``
# (``src/entire_review.py``: ``EntireFinding{file,line,severity,message,raw}``).
# Its contract is "a finding the reviewer chose to emit is blocking until a
# human says otherwise" — i.e. CRITICAL/HIGH veto, MEDIUM/LOW stay advisory.
# Those severities are mapped onto the ``entire_finding`` class so the
# predicate itself stays keyed on ``issue_class``.
BLOCKING_SEVERITIES = frozenset({"CRITICAL", "HIGH"})

# Classes that stay ADVISORY whatever their severity.
#
# ``runtime_missing_context`` is advisory BY DESIGN — ``src/core/director.py:261-264``
# states that such a failure usually means the snippet needs context the
# standalone sandbox lacks (repo modules, stdin, fixtures), "not that the answer
# is wrong", and scores it as "not run" (50), not 0. The class-keyed rule let it
# through; the SEVERITY-keyed sites used to veto it on HIGH, which was part of
# the drift this module removes.
#
# ``gate_disabled`` is the visible "this gate never ran" record. It must never
# block by itself — the blocking "the gate never ran" class is
# ``verification_skipped``.
ADVISORY_CLASSES = frozenset({
    "runtime_missing_context",
    "gate_disabled",
})


def _class_of(finding):
    """The ``issue_class`` of a finding, or None when it carries none.

    ``director`` passes ``Finding`` objects (attribute access); ``issue_bridge``
    and ``conductor`` pass plain dicts. One predicate must read both.

    A NON-STRING class is treated as NO class, not as an error. The predicate
    does a set-membership test, so an unhashable class raises TypeError out of
    the acceptance path — the bridge stops its cycle and conductor reports the
    completed review as a timeout. Measured before this guard:
    ``blocks({"issue_class": [], "severity": "LOW"})`` raised
    ``TypeError: unhashable type: 'list'``. A model returning a list where a
    class belongs is malformed INPUT, so the finding falls through to the
    severity axis — which still vetoes it when the severity is blocking.
    """
    if isinstance(finding, dict):
        raw = finding.get("issue_class")
    else:
        raw = getattr(finding, "issue_class", None)
    return raw if isinstance(raw, str) and raw else None


def _severity_of(finding):
    """The upper-cased severity of a finding (handles ``Severity`` enums)."""
    if isinstance(finding, dict):
        sev = finding.get("severity")
    else:
        sev = getattr(finding, "severity", None)
    sev = getattr(sev, "value", sev)  # Severity.CRITICAL -> "CRITICAL"
    return str(sev or "").upper()


def _effective_class(finding):
    """The class a finding vetoes by.

    Class-shaped findings veto by their ``issue_class``. The class-less
    ``entire`` sensor findings are normalised onto the ``entire_finding`` class
    the sync path already uses, so "blocking" is expressed one way.
    """
    cls = _class_of(finding)
    if cls is not None:
        return cls
    if _severity_of(finding) in BLOCKING_SEVERITIES:
        return "entire_finding"
    return None


def blocks(finding) -> bool:
    """True when this ONE finding vetoes acceptance.

    The rule is the UNION of the three rules it replaces, so it is never more
    permissive than any of them:

    - the CLASS axis (what ``director`` used): ``issue_class in
      BLOCKING_CLASSES`` vetoes at ANY severity — including
      ``verification_skipped`` at LOW, which is the defect that started this.
    - the SEVERITY axis (what ``issue_bridge``/``conductor`` used): a CRITICAL
      or HIGH finding vetoes unless its class is explicitly ADVISORY.

    The severity axis is what stops an unrecognised class from becoming a way to
    be accepted. Measured on the real corpus (561 bookbags): the class axis
    ALONE accepted ``searcher-code-search-ee00073e``, whose ``cto_findings``
    carried a CRITICAL ``logic_error`` with both judges PASS (75/100) — a bag
    the old severity rule rejected.
    """
    cls = _class_of(finding)
    if _effective_class(finding) in BLOCKING_CLASSES:
        return True
    if _severity_of(finding) in BLOCKING_SEVERITIES:
        return cls not in ADVISORY_CLASSES
    return False


def any_blocking_class(findings) -> bool:
    """True when any finding blocks acceptance (see :func:`blocks`)."""
    return any(blocks(f) for f in findings)


def derive_acceptance(*, findings, cto_v, coo_v, cto_score, coo_score,
                      parse_failed=False) -> bool:
    """The ONE acceptance rule.

    Accepted requires BOTH judges ``PASS`` at a FINITE score >= 50, with NO
    finding that :func:`blocks`, and no judge whose output could not be parsed.
    Scores are coerced so a missing/None score fails closed rather than raising.

    NON-FINITE scores fail closed too, and that is not pedantry: ``float("nan")
    < 50`` is False, so a bare ``< 50`` guard lets NaN THROUGH. Measured: with
    that guard ``derive_acceptance(PASS/PASS, cto_score=NaN, coo_score=90)``
    returned True, while the expression this predicate replaced (``>= 50``, also
    False for NaN) rejected it — the unification had silently turned a rejection
    into an acceptance. The string ``"nan"`` behaves the same way.

    ``parse_failed`` is an acceptance INPUT, not a director-local override.
    ``bookbag.py:145-149`` already names it among the fields ``accepted`` is
    derived from, and ``adversarial_reviewer``'s parse-failure branches return
    ``verdict=PASS`` with NO findings — so without this a judge whose raw output
    could not be parsed is indistinguishable from a real approval on every axis.
    """
    if cto_v != "PASS" or coo_v != "PASS":
        return False
    if parse_failed:
        return False
    for score in (cto_score, coo_score):
        try:
            value = float(score)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(value) or value < 50:
            return False
    return not any_blocking_class(findings)


# ── The entire pre-merge sensor's contribution to acceptance ────────────────
# The sensor is run OUTSIDE the predicate and its result is persisted to the
# bookbag as (entire_findings, entire_status). Both read sites used to inline
# the same guard, which dropped the sensor's findings entirely whenever the
# status was skipped/error/None — so a sensor that NEVER RAN left exactly the
# same trace as one that ran clean. This is the ONE place that guard lives.
def merge_entire_findings(findings, entire_findings, entire_status):
    """Merge the ``entire`` sensor's findings into the acceptance findings list.

    A sensor that RAN contributes its findings. A sensor that did NOT run
    (``skipped``/``error``/never wired) contributes a visible, NON-blocking
    ``gate_disabled`` finding, so "the sensor never ran" stops being
    indistinguishable from "the sensor passed". A sensor that ran and REJECTED
    the review (``fail``) vetoes, findings or not.
    """
    merged = list(findings)
    # A sensor that PRODUCED findings contributes them whatever the status.
    # `error` deliberately preserves findings (src/entire_review.py:540,
    # 549-551: "a review that did not reach a verdict must never look like a
    # clean diff"), and this merge used to discard exactly those. Dropping
    # them was the REACHABLE fail-open; `skipped` is the dead half (that path
    # always returns findings=[], :445-453).
    if entire_findings:
        merged.extend(entire_findings)
    elif entire_status == "fail":
        # A sensor that RAN and returned `fail` but emitted no structured
        # finding still rejected this review. With an empty findings list there
        # was nothing to merge, so this status used to contribute NOTHING and a
        # sensor that explicitly rejected the review could be ACCEPTED —
        # measured: derive_acceptance over merge_entire_findings([], [], "fail")
        # returned True. `elif`, so a `fail` that DID carry findings is not
        # double-counted.
        merged.append({
            "section": "pre-merge-sensor",
            "issue_class": "entire_finding",
            "severity": "CRITICAL",
            "citation": "entire_status='fail'",
            "description": (
                "Entire pre-merge sensor rejected this review but emitted no "
                "structured finding."
            ),
            "suggestion": (
                "Read the sensor's own output for why it failed — it is a gate, "
                "not a sticky note."
            ),
        })
    if entire_status in ("skipped", "error", None):
        merged.append({
            "section": "pre-merge-sensor",
            "issue_class": "gate_disabled",
            "severity": "LOW",
            "citation": f"entire_status={entire_status!r}",
            "description": (
                "Entire pre-merge sensor did not run — this run carries no "
                "sensor evidence."
            ),
            "suggestion": "Install/repair the entire CLI so the sensor runs.",
        })
    return merged
