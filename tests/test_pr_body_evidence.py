"""B3 completion: the PR body must carry the FULL acceptance evidence chain.

Bead school-core-bri (B3) requires the PR body to include:
    1. verify gate result (commands run, exit code)   — present
    2. two-judge scores (CTO + COO + combined)        — present
    3. acceptance status                              — MISSING
    4. artifact path if crew path                     — MISSING
    5. "a human reading the PR should see WHY it passed without leaving GitHub"

Verified against the committed body builder (pr_creator.py:360-371): it emits
Review, Verify gate, and Pre-merge check, but never states whether the work was
ACCEPTED, and never surfaces the crew artifact path. `grep -nE
"artifact_path|accepted|crew_used" pr_creator.py` matches only comment prose.

Why each gap matters, concretely:

* ACCEPTANCE STATUS. "CTO PASS / COO PASS" is not the verdict. Live run
  32319064467 produced `CTO=PASS (79), COO=PASS (82) -> REJECTED` — rejected by
  a CRITICAL finding veto (director.py:618). A reader seeing two PASSes would
  conclude the opposite of what happened. And since ca400aa an unparseable judge
  also blocks acceptance while still reporting verdict=PASS. So the verdict is
  NOT derivable from the two judge verdicts; it has to be stated.

* ARTIFACT PATH. The crew path's whole output is a report.md whose
  branch/commit/base identity must match the status detail
  (crew_dispatch.py:860-910). When a crew PR eventually lands, the artifact path
  is the only way a human can check the handshake that produced it.
"""

from unittest.mock import patch

import json

import school_core.bridge.pr_creator as pr_creator
from school_core.crew.crew_dispatch import CrewResult
from pathlib import Path


def _base_kwargs(**over):
    kw = dict(
        issue={
            "issue_number": 77,
            "title": "add a thing",
            "domain": "code-implementation",
            "difficulty": "medium",
        },
        task_result={"response": "print('ok')", "agent": "coder"},
        repo="owner/repo",
        review_evidence={
            "cto_verdict": "PASS",
            "coo_verdict": "PASS",
            "combined_score": 80.5,
        },
        combined_score=80.5,
        dry_run=True,
    )
    kw.update(over)
    return kw


def _captured_body(**over):
    """Render the PR body directly.

    ``create_pr_for_issue`` short-circuits on ``dry_run`` (pr_creator.py:248)
    before the body is built, so the body was unreachable through the public
    entry point. ``build_pr_body`` is the extracted, directly-testable renderer.
    """
    kw = dict(
        issue={
            "issue_number": 77,
            "title": "add a thing",
            "domain": "code-implementation",
            "difficulty": "medium",
        },
        response_text="print('ok')",
        agent="coder",
        review_evidence={
            "cto_verdict": "PASS",
            "coo_verdict": "PASS",
            "combined_score": 80.5,
        },
        combined_score=80.5,
    )
    kw.update(over)
    return pr_creator.build_pr_body(**kw)


class TestPrBodyAcceptanceStatus:
    def test_body_states_accepted_explicitly(self):
        """The body must say ACCEPTED, not leave it inferred from two PASSes.

        REGRESSION: run 32319064467 logged CTO=PASS COO=PASS -> REJECTED (a
        CRITICAL finding vetoed it). Two PASSes do not mean accepted.
        """
        body = _captured_body(review_evidence={
            "cto_verdict": "PASS", "coo_verdict": "PASS",
            "combined_score": 80.5, "accepted": True,
        })
        assert "ccept" in body, (
            "PR body never states acceptance status; a reader cannot tell "
            "ACCEPTED from REJECTED when both judges say PASS"
        )

    def test_body_shows_rejected_when_not_accepted(self):
        body = _captured_body(review_evidence={
            "cto_verdict": "PASS", "coo_verdict": "PASS",
            "combined_score": 80.5, "accepted": False,
        })
        low = body.lower()
        assert "reject" in low or "not accepted" in low, (
            "a vetoed result renders identically to an accepted one"
        )


class TestScoreIsLabelledAsQualityNotGate:
    """A bare score beside a FAIL verdict misleads the reader.

    ReviewResult.score is 100 minus difficulty-weighted findings penalties
    (adversarial_reviewer.py:102-117); the verdict is FAIL iff a CRITICAL/HIGH
    finding exists. Both are correct, and they can point opposite ways — live
    #341 logged `cto=FAIL coo=FAIL combined=82.0`. Acceptance already ignores
    the score when a verdict is FAIL (director.py:628-635), so the only defect
    is presentational: the number must be labelled.
    """

    def test_score_is_labelled_quality(self):
        body = _captured_body()
        assert "quality" in body.lower(), (
            "the review score is printed bare; a reader sees 82 next to FAIL and "
            "draws the opposite conclusion from the verdict"
        )

    def test_body_says_the_verdict_is_the_gate(self):
        body = _captured_body()
        assert "verdict is the gate" in body.lower(), (
            "nothing tells the reader which of score/verdict is authoritative"
        )

    def test_high_quality_with_fail_verdict_is_not_contradictory(self):
        """The #341 shape must render coherently."""
        body = _captured_body(review_evidence={
            "cto_verdict": "FAIL", "coo_verdict": "FAIL",
            "combined_score": 82.0, "accepted": False,
        })
        assert "FAIL" in body
        assert "82" in body
        assert "quality" in body.lower(), (
            "the #341 shape (both judges FAIL, score 82) still renders as an "
            "unlabelled contradiction"
        )
        assert "reject" in body.lower(), "acceptance status lost"


class TestPrBodyFlagsUnreviewedWork:
    """A crashed review must be visible to whoever decides to merge.

    _run_adversarial_review fails closed (review_failed=True) and omits its
    score, so the review component silently falls back to the execution score.
    The combined number then looks fully earned even though the check never ran.
    """

    def test_review_failure_is_surfaced(self):
        body = _captured_body(review_evidence={
            "cto_verdict": "PASS", "coo_verdict": "PASS",
            "combined_score": 72.0, "accepted": True,
            "review_failed": True, "error": "model unreachable",
        })
        assert "DID NOT RUN" in body, (
            "PR body hides that the adversarial review crashed — a reviewer "
            "would read the score as earned"
        )
        assert "model unreachable" in body, "the failure reason was dropped"
        assert "UNREVIEWED" in body

    def test_healthy_review_adds_no_warning(self):
        """A guard that fires when nothing is wrong gets ignored."""
        body = _captured_body()
        assert "DID NOT RUN" not in body
        assert "UNREVIEWED" not in body


class TestPrBodyFlagsUnreachableCommit:
    """A cited SHA that does not resolve must be called out.

    54 crews emitted `done: commit=<sha>` lines whose objects are orphaned by
    worktree teardown. A reader trusts a hash, so an unverifiable one is worse
    than none. crew_dispatch probes before teardown; this surfaces the answer.
    """

    def test_unreachable_commit_is_flagged(self):
        body = _captured_body(
            crew_used=True,
            artifact_path="data/crew/x/report.md",
            review_evidence={
                "cto_verdict": "PASS", "coo_verdict": "PASS",
                "combined_score": 90.0, "accepted": True,
                "commit_reachable": False,
            },
        )
        assert "does NOT resolve" in body, (
            "PR advertises a commit that no longer exists with no warning"
        )
        assert "not treat the commit as evidence" in body.lower()

    def test_undetermined_reachability_says_so(self):
        body = _captured_body(
            crew_used=True,
            review_evidence={
                "cto_verdict": "PASS", "coo_verdict": "PASS",
                "combined_score": 90.0, "accepted": True,
                "commit_reachable": None,
            },
        )
        assert "not determined" in body.lower()

    def test_reachable_commit_adds_no_warning(self):
        """A guard that fires on healthy runs gets ignored."""
        body = _captured_body(
            crew_used=True,
            review_evidence={
                "cto_verdict": "PASS", "coo_verdict": "PASS",
                "combined_score": 90.0, "accepted": True,
                "commit_reachable": True,
            },
        )
        assert "does NOT resolve" not in body
        assert "not determined" not in body.lower()

    def test_direct_path_never_mentions_commit_reachability(self):
        """The direct path cites no crew commit, so the field is meaningless."""
        body = _captured_body(crew_used=False, review_evidence={
            "cto_verdict": "PASS", "coo_verdict": "PASS",
            "combined_score": 90.0, "accepted": True,
            "commit_reachable": False,
        })
        assert "does NOT resolve" not in body


class TestPrBodySurfacesCapturedPatch:
    """The captured crew diff must be findable, and its absence must be loud.

    A patch nobody knows about is no better than a lost commit.
    """

    def test_captured_patch_is_surfaced(self):
        """The captured crew diff reaches the body through the REAL boundary:
        CrewResult.patch_path -> issue_bridge extracts it -> build_pr_body's
        dedicated patch_path arg. This was previously a synthetic review_evidence
        dict that production never populated (a green test over a dead channel).
        """
        crew_result = CrewResult(
            crew_id="fm-loop-123-342-77",
            status="done",
            patch_path=Path("fm-loop-123-342/changes.patch"),
        )
        # Mirrors issue_bridge.py:1965 — the bridge pulls patch_path off the
        # CrewResult and forwards it as a dedicated parameter.
        patch_path = (
            str(getattr(crew_result, "patch_path", None))
            if crew_result and getattr(crew_result, "patch_path", None)
            else None
        )
        body = _captured_body(crew_used=True, patch_path=patch_path)
        assert "changes.patch" in body, "the captured crew diff is not discoverable"
        assert "Crew diff" in body

    def test_missing_patch_with_dead_commit_is_flagged(self):
        """Commit gone AND no patch = the work is truly lost. Say so."""
        body = _captured_body(
            crew_used=True,
            review_evidence={
                "cto_verdict": "PASS", "coo_verdict": "PASS",
                "combined_score": 90.0, "accepted": True,
                "commit_reachable": False,
            },
        )
        assert "No crew diff was captured" in body
        assert "carrying no crew output" in body

    def test_direct_path_never_mentions_a_patch(self):
        body = _captured_body(crew_used=False, review_evidence={
            "cto_verdict": "PASS", "coo_verdict": "PASS",
            "combined_score": 90.0, "accepted": True,
            "patch_path": "x/changes.patch",
        })
        assert "Crew diff" not in body


class TestPrBodyArtifactPath:
    def test_crew_artifact_path_is_surfaced(self):
        """B3: 'artifact path if crew path'."""
        body = _captured_body(
            artifact_path="data/crew/task-123/report.md",
            crew_used=True,
        )
        assert "report.md" in body, (
            "crew artifact path is absent from the PR body, so the handshake "
            "that produced it cannot be checked from GitHub"
        )

    def test_direct_path_does_not_invent_an_artifact_line(self):
        body = _captured_body()
        assert "Artifact" not in body, (
            "direct-path PR advertises an artifact it does not have"
        )


class TestPrBodyRegressionGuards:
    """The evidence already present must not be lost by this change."""

    def test_existing_evidence_still_rendered(self):
        body = _captured_body()
        for token in ("CTO", "COO", "Verify gate", "Pre-merge check"):
            assert token in body, f"lost existing evidence line: {token}"


class TestPrBodyPerCommandVerificationTable:
    """The verify line counts commands; the table must PROVE which ran.

    `- **Verify gate:** PASS (7 command(s))` tells a reader nothing about
    WHICH checks ran. When the gate records per-command `results`, the body
    must render them as evidence — without ever overstating a no-marker
    command as a pass, and without synthesising rows for commands that did
    not run.
    """

    _RESULTS = [
        {"name": "core-python-compile", "cmd": "python3 -m compileall -q *.py",
         "exit": 0, "status": "pass", "duration_s": 0.42},
        {"name": "rust-compile", "cmd": "cargo build", "exit": 1,
         "status": "fail", "duration_s": 1.10},
    ]

    def test_table_renders_one_row_per_command(self):
        body = _captured_body(verify_result={
            "verdict": "FAIL", "ran": 2, "results": self._RESULTS,
        })
        assert "Verification effort (per command)" in body
        assert "| # | check | exit | time | result |" in body
        # One row per command, numbered.
        assert "| 1 | `core-python-compile`" in body
        assert "| 2 | `rust-compile`" in body

    def test_passing_and_failing_rows_are_marked(self):
        body = _captured_body(verify_result={
            "verdict": "FAIL", "ran": 2, "results": self._RESULTS,
        })
        assert "✅ pass" in body
        assert "❌ fail" in body
        # duration rendered as seconds
        assert "0.42s" in body
        assert "1.10s" in body

    def test_no_marker_is_not_reported_as_pass(self):
        """HONESTY: a command with no marker must read 'no marker'."""
        body = _captured_body(verify_result={
            "verdict": "PASS", "ran": 1,
            "results": [{"name": "flake-check", "cmd": "nix flake check",
                         "exit": None, "status": "no_marker", "duration_s": None}],
        })
        assert "no marker" in body
        assert "❌" not in body  # not a failure either
        # The exit/duration placeholders for None.
        assert "—" in body

    def test_table_absent_when_results_empty(self):
        body = _captured_body(verify_result={"verdict": "PASS", "ran": 3, "results": []})
        assert "Verification effort" not in body

    def test_table_absent_when_results_missing(self):
        body = _captured_body(verify_result={"verdict": "PASS", "ran": 3})
        assert "Verification effort" not in body

    def test_table_absent_when_no_verify_result(self):
        body = _captured_body()
        assert "Verification effort" not in body

    def test_existing_verify_gate_line_unchanged(self):
        """The exact legacy line must survive verbatim."""
        body = _captured_body(verify_result={
            "verdict": "FAIL", "ran": 2, "results": self._RESULTS,
        })
        assert "- **Verify gate:** FAIL (2 command(s))" in body

    def test_name_falls_back_to_cmd_when_missing(self):
        body = _captured_body(verify_result={
            "verdict": "PASS", "ran": 1,
            "results": [{"cmd": "pytest -q", "exit": 0, "status": "pass",
                         "duration_s": 0.5}],
        })
        assert "`pytest -q`" in body

    def test_pipe_in_name_is_escaped(self):
        body = _captured_body(verify_result={
            "verdict": "PASS", "ran": 1,
            "results": [{"name": "a|b", "cmd": "x", "exit": 0,
                         "status": "pass", "duration_s": 0.1}],
        })
        assert "a\\|b" in body


class TestPrBodyTemplateLayout:
    """The body follows docs/templates/pr-body-template.md: a lean always-
    visible core (Summary / Related Issues & Bead / Source chain traceable) and
    the heavy evidence collapsed into <details> blocks for domain experts.
    """

    def test_summary_is_visible_core(self):
        body = _captured_body()
        assert body.startswith("## Summary")
        assert "This PR implements issue" in body
        assert "**Domain:**" in body
        assert "**Path:**" in body
        assert "**Acceptance:**" in body

    def test_related_issues_bead_section(self):
        body = _captured_body()
        assert "## Related Issues & Bead" in body
        assert "- Closes #77" in body

    def test_bead_line_renders_when_source_has_bead(self, tmp_path):
        src = tmp_path / "source.json"
        src.write_text(json.dumps({
            "bead": "school-core-abc", "spec": "s", "decisions": [],
            "artifacts": [], "spec_acceptance": "ok",
        }), encoding="utf-8")
        body = _captured_body(source_json_path=str(src))
        assert "- Bead `school-core-abc`" in body

    def test_no_bead_line_when_source_absent(self):
        body = _captured_body()
        assert "- Bead `" not in body

    def test_evidence_is_collapsed_not_visible(self):
        """Raw task output and per-command table are for the domain expert."""
        body = _captured_body(verify_result={
            "verdict": "FAIL", "ran": 2,
            "results": [{"name": "c", "cmd": "x", "exit": 0,
                         "status": "pass", "duration_s": 0.1}],
        }, response_text="print('ok')")
        # The summary should not dump the raw code block.
        assert "```python\nprint('ok')" not in body.split("## Related Issues")[0]
        # And the collapsed blocks use <details>.
        assert "<details>" in body
        assert "<summary><b>Acceptance evidence</b></summary>" in body
        assert "<summary><b>Task Output</b></summary>" in body
        assert "<summary><b>Checklist</b></summary>" in body

    def test_no_details_everywhere_flat_core(self):
        """A minimal direct-path PR is still readable without opening details."""
        body = _captured_body()
        head = body.split("<details>")[0]
        for token in ("## Summary", "This PR implements", "## Related Issues & Bead"):
            assert token in head


class TestPrBodySourceChain:
    """The PR body must surface the REVIEW sidecar when available."""

    def test_source_chain_present_when_path_given(self, tmp_path):
        source = {
            "bead": "school-core-fip",
            "spec": "docs/plans/2026-10-30-001-inner-loop-source-linkage-plan.md · milestone-1",
            "decisions": ["D1", "D2"],
            "artifacts": [
                "docs/prime-module-map.html",
                "docs/plan-tweakable.html",
                "docs/dev-log.md",
                "docs/validate-prototype.html",
            ],
            "spec_acceptance": "all inner artifacts carry source blocks",
        }
        src_file = tmp_path / "source.json"
        src_file.write_text(json.dumps(source), encoding="utf-8")
        body = _captured_body(source_json_path=str(src_file))
        assert "### Source chain" in body
        assert "school-core-fip" in body
        assert "D1, D2" in body
        assert "prime-module-map.html" in body
        assert "all inner artifacts carry source blocks" in body

    def test_source_chain_absent_when_path_none(self):
        body = _captured_body(source_json_path=None)
        assert "### Source chain" not in body

    def test_source_chain_absent_when_bead_missing(self, tmp_path):
        (tmp_path / "source.json").write_text(
            json.dumps({"spec": "x", "decisions": [], "artifacts": []}),
            encoding="utf-8",
        )
        body = _captured_body(source_json_path=str(tmp_path / "source.json"))
        assert "### Source chain" not in body

    def test_source_chain_absent_on_missing_file(self):
        body = _captured_body(source_json_path="/nonexistent/source.json")
        assert "### Source chain" not in body

