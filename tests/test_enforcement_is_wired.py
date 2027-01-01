"""Enforcement must be ENFORCED: a gate script nothing invokes is paper.

`AGENTS.md` states the rule -- "No orphaned tools. If a tool has tests but no
production caller, it is either wired or deleted. There is no third option."
The rule is PROSE, and it is violated 26 times: that many scripts under
`scripts/` are invoked by no gate at all, so none of them can ever fail a
build. Prose did not stop the growth; this test does.

It fails closed when a NEW `scripts/*.py` is referenced by no gate. The legacy
set below is FROZEN rather than cleaned up first, so the test can go red on the
NEXT orphan without a 26-file migration blocking it. Wiring or deleting one of
the legacy entries is always allowed and never fails this test.

Measured 2026-12-30 on origin/main: 33 scripts, 7 wired, 26 orphaned.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"

#: The places a script can actually be INVOKED from. `bd lint`, `crapper`,
#: `dryer` and `check_tdd.py` run from the pre-commit hook; the workflows are
#: CI; `review_gate.py` is the PR gate and already shells out to one script.
GATE_FILES = [
    ROOT / ".beads" / "hooks" / "pre-commit",
    ROOT / "scripts" / "review_gate.py",
] + sorted((ROOT / ".github" / "workflows").glob("*.yml"))

#: Frozen legacy inventory. Each name here is enforcement that does not
#: enforce anything today. Burn this list down by wiring or deleting.
KNOWN_UNWIRED = frozenset({
    "build_board_json.py",
    "candidate_pr_contract.py",
    "ce_router.py",
    "ce_runner.py",
    "check_html_artifact.py",
    "dispatch_template.py",
    "failure_shape_lookup.py",
    "fleet_config_audit.py",
    "fleet_model_probe.py",
    "guide_gen.py",
    "html_module_map.py",
    "html_render_md.py",
    "obsidian_client.py",
    "orca_contract_probe.py",
    "pr_evidence.py",
    "pr_writeup_gen.py",
    "prime.py",
    "record_deviation.py",
    "run_role_eval.py",
    "run_teacher_review_once.py",
    "school_inbound.py",
    "socks5_tcp_forward.py",
    "source_gen.py",
    "spec_gate.py",
    "student_plan.py",
    "trust_envelope.py"
})


def _gate_sources() -> dict[Path, str]:
    return {
        q: q.read_text(encoding="utf-8", errors="replace")
        for q in GATE_FILES if q.exists()
    }


def _orphans() -> set[str]:
    """Scripts under `scripts/` that no gate invokes.

    A script's OWN text is excluded when testing whether it is referenced: a
    file that merely mentions its own name (`review_gate.py`) is not wired.
    """
    sources = _gate_sources()
    return {
        q.name
        for q in SCRIPTS.glob("*.py")
        if not any(q.name in txt for other, txt in sources.items() if other != q)
    }


def test_no_new_unwired_enforcement_script():
    """A new gate script that no gate invokes is paper. Fail closed."""
    new = _orphans() - KNOWN_UNWIRED
    assert not new, (
        "new script(s) under scripts/ that NO gate invokes: "
        f"{sorted(new)}. Wire it into .beads/hooks/pre-commit, a CI workflow, "
        "or scripts/review_gate.py -- or delete it. An unwired gate cannot fail "
        "a build, so it is documentation wearing a filename."
    )


def test_known_unwired_inventory_has_not_rotted():
    """Every frozen name must still exist, or the inventory is fiction."""
    on_disk = {q.name for q in SCRIPTS.glob("*.py")}
    stale = KNOWN_UNWIRED - on_disk
    assert not stale, f"KNOWN_UNWIRED names that no longer exist: {sorted(stale)}"
