#!/usr/bin/env python3
"""Tests for ce_router.py (Rank 4 — deterministic CE skill dispatch router).

All tests run OFFLINE. route_decision's bookbag write is stubbed via an
injected bookbag_writer so no real bookbag I/O occurs.
"""

from unittest.mock import MagicMock, patch

from scripts.ce_router import (
    choose_skill,
    classify_task,
    route_decision,
    SKILL_RANK_1,
    SKILL_RANK_2,
    SKILL_RANK_3,
    SKILL_RANK_5,
    SKILL_RANK_6,
    OVERLAY_BOUNDED_REVIEW,
    OVERLAY_DOUBT,
    OVERLAY_SECURITY,
)
import conductor


# ── choose_skill: all 5 task shapes map correctly ───────────────────────────

def test_failed_gate_maps_to_rank1():
    assert choose_skill(classify_task(has_failed_gate=True)) == SKILL_RANK_1


def test_spec_gap_maps_to_rank6():
    assert choose_skill(classify_task(is_spec_gap=True)) == SKILL_RANK_6


def test_architectural_routing_maps_to_rank3():
    assert choose_skill(classify_task(requires_architectural_routing=True)) == SKILL_RANK_3


def test_new_implementation_maps_to_rank2():
    assert choose_skill(classify_task(is_new_implementation=True)) == SKILL_RANK_2


def test_complex_decomposition_maps_to_rank5():
    assert choose_skill(classify_task(complexity=5)) == SKILL_RANK_5


def test_simple_default_maps_to_rank2():
    # No flags → default to CE workflow (Rank 2).
    assert choose_skill(classify_task()) == SKILL_RANK_2


# ── precedence: conflicting flags resolve deterministically ─────────────────

def test_precedence_failed_gate_beats_new_impl():
    shape = classify_task(has_failed_gate=True, is_new_implementation=True)
    assert choose_skill(shape) == SKILL_RANK_1


def test_precedence_spec_gap_beats_architectural():
    shape = classify_task(is_spec_gap=True, requires_architectural_routing=True)
    assert choose_skill(shape) == SKILL_RANK_6


# ── determinism: same input → same output across 100 runs ───────────────────

def test_determinism_100_runs():
    shapes = [
        classify_task(has_failed_gate=True, is_new_implementation=True, complexity=7),
        classify_task(requires_architectural_routing=True, is_spec_gap=True),
        classify_task(is_new_implementation=True, complexity=2),
        classify_task(),
    ]
    for shape in shapes:
        first = choose_skill(shape)
        for _ in range(100):
            assert choose_skill(shape) == first


# ── route_decision: bookbag logging ──────────────────────────────────────────

def test_route_decision_logs_to_bookbag():
    writer = MagicMock()
    out = route_decision(
        classify_task(has_failed_gate=True),
        bead="bead123",
        repo="__global__",
        bookbag_writer=writer,
    )
    assert out["chosen_skill"] == SKILL_RANK_1
    assert out["logged"] is True
    writer.assert_called_once_with(
        "bead123", "__global__",
        route_id="route-bead123",
        chosen_skill=SKILL_RANK_1,
        chosen_skill_label=out["label"],
        primary_workflow=SKILL_RANK_1,
        overlays=[],
        discarded_overlays=[],
        curiosity_required=False,
        human_gate_required=False,
    )


def test_route_decision_no_bead_no_log():
    writer = MagicMock()
    out = route_decision(classify_task(), bead=None, bookbag_writer=writer)
    assert out["logged"] is False
    writer.assert_not_called()


def test_route_decision_writer_failure_does_not_raise():
    def boom(bead, repo, **kwargs):
        raise RuntimeError("disk full")

    out = route_decision(classify_task(), bead="b", bookbag_writer=boom)
    assert out["logged"] is False  # swallowed, never breaks dispatch


# ── Runtime policy contract: primary + bounded overlays ─────────────────────

def test_route_decision_emits_primary_and_ranked_overlays():
    out = route_decision(classify_task(
        is_new_implementation=True,
        requires_doubt=True,
        requires_security_review=True,
        requires_source_review=True,
    ))
    assert out["primary_workflow"] == SKILL_RANK_2
    assert out["overlays"] == [OVERLAY_DOUBT, OVERLAY_SECURITY]
    assert out["discarded_overlays"] == ["source-driven-development"]


def test_plan_review_replaces_doubt_overlay():
    out = route_decision(classify_task(
        is_new_implementation=True,
        is_plan_review=True,
        requires_doubt=True,
    ))
    assert out["overlays"] == [OVERLAY_BOUNDED_REVIEW]
    assert out["discarded_overlays"] == []


def test_route_decision_preserves_curiosity_and_human_gate_flags():
    out = route_decision(classify_task(
        is_curiosity_driven=True,
        requires_human_gate=True,
    ))
    assert out["curiosity_required"] is True
    assert out["human_gate_required"] is True


def test_route_decision_overlay_cap_is_deterministic():
    out = route_decision(classify_task(
        requires_doubt=True,
        requires_security_review=True,
        requires_source_review=True,
        requires_observability=True,
        requires_browser_verification=True,
    ))
    assert len(out["overlays"]) == 2
    assert out["overlays"] == [OVERLAY_DOUBT, OVERLAY_SECURITY]
    assert out["discarded_overlays"] == [
        "source-driven-development",
        "observability-and-instrumentation",
        "browser-testing-with-devtools",
    ]


# ── conductor._principal_dispatch attaches chosen_skill ──────────────────────

def test_dispatch_attaches_chosen_skill():
    fake_result = {"status": "success", "agent": "coder", "bead": "bead-xyz",
                   "domain": "python-coding"}
    import school_core.core.leaf as leaf
    import school_core.conductor.dispatch as dispatch_mod
    with patch.object(leaf, "run_leaf", return_value=fake_result) as leaf_mock, \
         patch.object(dispatch_mod, "locked_update_bookbag", MagicMock()) as w:
        out = conductor._principal_dispatch(
            task="t", role="coder", domain="python-coding",
            difficulty="easy", store=MagicMock(), repo="__global__",
        )
    assert out["chosen_skill"] == SKILL_RANK_2  # default new-implementation
    assert out["primary_workflow"] == SKILL_RANK_2
    assert out["overlays"] == []
    # The principal owns route persistence and signaling, so the leaf receives
    # the target/handoff controls rather than emitting a ready signal early.
    leaf_kwargs = leaf_mock.call_args.kwargs
    assert leaf_kwargs["signal_ready"] is False
    assert leaf_kwargs["repo_path"] is None
    # bookbag log happened with the dispatched bead.
    w.assert_called_once()
    _, kwargs = w.call_args
    assert kwargs["chosen_skill"] == SKILL_RANK_2
    assert kwargs["primary_workflow"] == SKILL_RANK_2
    assert kwargs["overlays"] == []
    assert kwargs["discarded_overlays"] == []
    assert kwargs["curiosity_required"] is False
    assert kwargs["human_gate_required"] is False


def test_dispatch_persists_full_route_contract():
    fake_result = {"status": "success", "agent": "coder", "bead": "bead-contract",
                   "domain": "python-coding"}
    shape = classify_task(
        is_new_implementation=True,
        requires_doubt=True,
        requires_security_review=True,
        requires_source_review=True,
        is_curiosity_driven=True,
        requires_human_gate=True,
    )
    import school_core.core.leaf as leaf
    import school_core.conductor.dispatch as dispatch_mod
    with (
        patch.object(leaf, "run_leaf", return_value=fake_result),
        patch.object(dispatch_mod, "locked_update_bookbag", MagicMock()) as w,
    ):
        out = conductor._principal_dispatch(
            task="t", role="coder", domain="python-coding",
            difficulty="easy", store=MagicMock(), repo="__global__",
            task_shape=shape,
        )

    assert out["primary_workflow"] == SKILL_RANK_2
    assert out["overlays"] == [OVERLAY_DOUBT, OVERLAY_SECURITY]
    assert out["discarded_overlays"] == ["source-driven-development"]
    assert out["curiosity_required"] is True
    assert out["human_gate_required"] is True
    _, kwargs = w.call_args
    assert kwargs["primary_workflow"] == SKILL_RANK_2
    assert kwargs["overlays"] == [OVERLAY_DOUBT, OVERLAY_SECURITY]
    assert kwargs["discarded_overlays"] == ["source-driven-development"]
    assert kwargs["curiosity_required"] is True
    assert kwargs["human_gate_required"] is True


def test_dispatch_chosen_skill_reflects_task_shape():
    fake_result = {"status": "success", "agent": "coder", "bead": "bead-f",
                   "domain": "python-coding"}
    shape = classify_task(has_failed_gate=True)
    import school_core.core.leaf as leaf
    import school_core.conductor.dispatch as dispatch_mod
    with patch.object(leaf, "run_leaf", return_value=fake_result), \
         patch.object(dispatch_mod, "locked_update_bookbag", MagicMock()):
        out = conductor._principal_dispatch(
            task="t", role="coder", domain="python-coding",
            difficulty="easy", store=MagicMock(), repo="__global__",
            task_shape=shape,
        )
    assert out["chosen_skill"] == SKILL_RANK_1
