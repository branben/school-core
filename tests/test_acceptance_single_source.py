"""Acceptance must be ONE predicate, in ONE place.

The defect: three sites decide "accepted" and they disagree by construction
(director keys on finding CLASS; issue_bridge/conductor key on SEVERITY, and
the two severity sites differ by one tier). A LOW ``verification_skipped``
finding — the default posture when the verify gate could not run — is accepted
by sites that only veto CRITICAL/HIGH, even though the record itself says the
gate never ran.

This file is the RED->GREEN driver for the unification. It drives each of the
THREE REAL sites through its own seam (never a stub), so a site that stops
calling the shared predicate fails here.
"""
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import conductor  # noqa: E402
import bookbag  # noqa: E402
import issue_bridge  # noqa: E402
from src.core import director  # noqa: E402
from src.core.director import _run_two_judge_review  # noqa: E402


# --- finding shapes: director uses objects, the bridge/conductor use dicts ---

class _ObjFinding:
    """A Finding-like object (director reads ``f.issue_class``)."""

    def __init__(self, issue_class, severity):
        self.issue_class = issue_class
        self.severity = severity
        self.section = "build"
        self.citation = "test"
        self.description = "test finding"
        self.suggestion = "n/a"

    def to_dict(self):
        """ReviewPacket.create serializes findings via ``f.to_dict()``."""
        return {
            "section": self.section,
            "issue_class": self.issue_class,
            "severity": getattr(self.severity, "value", self.severity),
            "citation": self.citation,
            "description": self.description,
            "suggestion": self.suggestion,
        }


def _dict_finding(issue_class, severity="LOW"):
    return {
        "section": "build",
        "issue_class": issue_class,
        "severity": severity,
        "citation": "test",
        "description": "test finding",
        "suggestion": "n/a",
    }


def _judge_result(verdict, score, findings):
    r = MagicMock()
    r.verdict = MagicMock()
    r.verdict.value = verdict
    r.score = score
    r.confidence = 0.9
    r.findings = findings
    r.parse_failed = False
    return r


# --- one driver per site: returns the site's OWN accept decision -----------

def _accepts(site, findings, monkeypatch, *, cto_v="PASS", coo_v="PASS",
             cto_score=90, coo_score=90):
    """Drive the real site and return whether it accepted the work."""
    if site == "conductor":
        bag = {
            "cto_verdict": cto_v, "coo_verdict": coo_v,
            "cto_score": cto_score, "coo_score": coo_score,
            "cto_findings": list(findings), "coo_findings": [],
        }
        monkeypatch.setattr(conductor, "read_bookbag", lambda bead, repo: bag)
        monkeypatch.setattr(
            conductor, "locked_update_bookbag",
            lambda bead, repo, lock_timeout=10.0, **kw: {**bag, **kw},
        )
        return conductor._persist_acceptance("bead", cto_v, coo_v)

    if site == "issue_bridge":
        bag = {
            "cto_verdict": cto_v, "coo_verdict": coo_v,
            "cto_score": cto_score, "coo_score": coo_score,
            "cto_findings": list(findings), "coo_findings": [],
        }
        # ``_merge_async_teacher_verdicts`` imports these from ``bookbag``
        # locally, so the patch target is the bookbag module attribute.
        monkeypatch.setattr(bookbag, "read_bookbag", lambda bead, repo: bag)
        monkeypatch.setattr(
            bookbag, "locked_update_bookbag",
            lambda bead, repo, lock_timeout=10.0, **kw: {**bag, **kw},
        )
        task_result = {"bead": "bead"}
        issue_bridge._merge_async_teacher_verdicts(
            task_result, issue_num=1, repo="__global__", timeout=1.0
        )
        return task_result["review"]["accepted"]

    if site == "director":
        monkeypatch.setenv("REVIEW_RUN_VERIFY_GATE", "0")
        monkeypatch.setattr(director, "call_model", lambda *a, **k: "narrative")
        cto_res = _judge_result(cto_v, cto_score,
                                [_ObjFinding(f["issue_class"], f["severity"])
                                 for f in findings])
        coo_res = _judge_result(coo_v, coo_score, [])
        with patch("src.core.director.CodeExtractor") as ce, \
                patch("src.core.director.AdversarialReviewer") as ar, \
                patch("src.core.director.OrcaExecutionManager") as orca:
            ce.language_for_domain.return_value = "python"
            ce.extract.return_value = "print('hello')"
            o = MagicMock()
            o.execute.return_value = MagicMock(
                not_executable=False, timed_out=False,
                exit_code=0, stderr="", duration_ms=1,
            )
            orca.return_value = o
            reviewer = MagicMock()
            reviewer.review.side_effect = [cto_res, coo_res]
            ar.return_value = reviewer
            result = _run_two_judge_review(
                bead="bead", output="print('hello')",
                task={"domain": "python-coding", "response": "print('hello')",
                      "bead": "bead"},
            )
        return result["accepted"]

    raise ValueError(f"unknown site: {site}")


ALL_SITES = ["director", "issue_bridge", "conductor"]


@pytest.mark.parametrize("site", ALL_SITES)
def test_low_verification_skipped_is_not_accepted(site, monkeypatch):
    """A LOW ``verification_skipped`` finding vetoes acceptance at EVERY site.

    The default posture emits ``verification_skipped`` at Severity.LOW when the
    gate cannot run. Work whose own record says the gate never ran must not be
    accepted — regardless of which site derives the flag.
    """
    finding = _dict_finding("verification_skipped", "LOW")
    assert not _accepts(site, [finding], monkeypatch)


@pytest.mark.parametrize("site", ALL_SITES)
def test_clean_pass_is_still_accepted(site, monkeypatch):
    """Control: with no blocking finding, both judges PASS, acceptance holds.

    Without this, a predicate that vetoes everything would pass the test above.
    """
    assert _accepts(site, [], monkeypatch)


@pytest.mark.parametrize("site", ALL_SITES)
def test_low_advisory_finding_is_still_accepted(site, monkeypatch):
    """Control: an advisory (non-blocking-class) LOW finding does not veto."""
    finding = _dict_finding("style_nit", "LOW")
    assert _accepts(site, [finding], monkeypatch)


def test_entire_sensor_that_never_ran_records_gate_disabled():
    """A sensor that never ran must not leave the same trace as one that passed."""
    from src.core.acceptance import merge_entire_findings, any_blocking_class

    for status in ("skipped", "error", None):
        merged = merge_entire_findings([], [], status)
        assert [f["issue_class"] for f in merged] == ["gate_disabled"], status
        assert not any_blocking_class(merged), "recorded, NOT blocking"

    # A sensor that ran clean adds nothing; a failing one contributes its finding.
    assert merge_entire_findings([], [], "pass") == []
    crit = {"issue_class": "entire_finding", "severity": "CRITICAL"}
    assert merge_entire_findings([], [crit], "fail") == [crit]


def test_only_one_acceptance_predicate_exists():
    """A second copy of the acceptance rule must fail this test — in EITHER form.

    v1 checked only the severity shape (``and not has_critical``), so a
    re-implementation in the CLASS form passed while two predicates remained.

    Both forms are enumerated, but PRECISELY: a bare ``== "CRITICAL"`` appears
    in 20 legitimate places across 9 production files (pr_creator,
    consolidation_writer, spec_gate, the sync normaliser at
    issue_bridge.py:2835), so the severity form is anchored to the ACCEPTANCE
    variable (``has_critical`` in code that also decides ``accepted``), not to
    the literal. LIMIT: a re-implementation using a novel variable name is not
    caught by shape — the call-site set below is the load-bearing half.
    """
    import re
    from pathlib import Path

    offenders = []
    for path in sorted(Path(".").rglob("*.py")):
        if {".venv", "tests", "node_modules", ".git"} & set(path.parts):
            continue
        if path.name == "acceptance.py":
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        code = "\n".join(
            ln for ln in text.splitlines() if not ln.lstrip().startswith("#")
        )
        if re.search(r"BLOCKING_CLASSES\s*=\s*[{(]", code):
            offenders.append(f"{path} (class form: redefined BLOCKING_CLASSES)")
        if re.search(r"\bhas_critical(_or_high)?\s*=", code) and re.search(
            r"\baccepted\b", code
        ):
            offenders.append(f"{path} (severity form: has_critical acceptance var)")
    assert not offenders, f"acceptance re-implemented in: {offenders}"


def test_derive_acceptance_is_the_only_reader():
    """The three call sites must CALL it, so a silent REMOVAL fails too."""
    from pathlib import Path

    callers = sorted(
        str(p)
        for p in Path(".").rglob("*.py")
        if not ({".venv", "tests", "node_modules", ".git"} & set(p.parts))
        and "derive_acceptance" in p.read_text(encoding="utf-8", errors="replace")
    )
    assert callers == [
        "conductor.py",
        "issue_bridge.py",
        "src/core/acceptance.py",
        "src/core/director.py",
    ], f"unexpected call-site set: {callers}"


def test_entire_sensor_error_preserves_its_findings():
    """`error` PRESERVES findings (entire_review.py:540,549-551) -- the merge must
    not drop them. Dropping them was the reachable fail-open; `skipped` is the
    dead half (that path always returns findings=[], :445-453)."""
    from src.core.acceptance import merge_entire_findings, any_blocking_class

    crit = {"severity": "CRITICAL", "msg": "x"}   # the sensor's real shape
    merged = merge_entire_findings([], [crit], "error")
    assert crit in merged, "errored-sensor findings must reach the predicate"
    assert any_blocking_class(merged), "a CRITICAL sensor finding must veto"
    # skipped can never carry findings -> record only, never a phantom veto
    assert [f["issue_class"] for f in merge_entire_findings([], [], "skipped")] == [
        "gate_disabled"
    ]


@pytest.mark.parametrize("site", ALL_SITES)
def test_critical_finding_blocks_at_every_site(site, monkeypatch):
    """A CRITICAL finding must veto at EVERY site, even when its class is one
    this predicate has never seen.

    Measured on the real corpus (561 bookbags): the class axis ALONE accepted
    `searcher-code-search-ee00073e` -- cto_findings carried a CRITICAL
    `logic_error` with both judges PASS (75/100) -- where the old severity rule
    rejected it. An unrecognised class must not become a way to be accepted.
    """
    finding = _dict_finding("logic_error", "CRITICAL")
    assert not _accepts(site, [finding], monkeypatch)


def test_documented_advisory_classes_stay_advisory():
    """`runtime_missing_context` is advisory BY DESIGN (src/core/director.py:261-264:
    such a failure usually means the snippet needs context the standalone sandbox
    lacks -- "not that the answer is wrong" -- and is scored "not run" 50, not 0).
    It must not be vetoed by the severity axis, and neither must the
    `gate_disabled` record. But an UNSEEN class at CRITICAL/HIGH still blocks.
    """
    from src.core.acceptance import any_blocking_class

    assert not any_blocking_class(
        [{"issue_class": "runtime_missing_context", "severity": "HIGH"}]
    )
    assert not any_blocking_class(
        [{"issue_class": "gate_disabled", "severity": "LOW"}]
    )
    assert any_blocking_class([{"issue_class": "brand_new_class", "severity": "HIGH"}])
