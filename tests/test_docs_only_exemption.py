"""Criterion 4 of ``school-core-0qli``: a docs-only change with no verify
commands is not refused.

MEASURED before this fix (2026-12-25, ``probe_c4_real_path.py`` on the real path
``freeze_verification_contract`` -> ``run_verify_gate`` -> the director's
``gate_skipped`` wrap -> ``derive_acceptance``):

    A_docs_only_repo_no_commands -> vg.failures[0].cmd == "(discovery)"
        -> Finding(issue_class="verification_skipped", severity=LOW)
        -> derive_acceptance(...) is False   # REFUSED

The gate's ``(discovery)`` skip means "this repo declares NO verify commands", so
there was nothing to verify. That is *not applicable*, not *could not run* — but
both arrive as the same blocking ``verification_skipped`` class, so a docs-only
change is refused for a gate that had nothing to do.

The exemption is deliberately NARROW. It requires BOTH:

1. the skip reason is ``(discovery)`` — i.e. the repo declares no commands, as
   opposed to ``(nix)`` / ``(sandbox)`` / ``(flake)`` / ``(contract)`` /
   ``(manifest)`` / ``(toctou)`` / ``(copy)`` / ``(verify_gate)`` where the gate
   was supposed to run and could not; AND
2. every changed file is docs-only.

Requiring only (1) is a fail-open: a CODE change in a repo with no verify
manifest would be accepted with no verification at all, which is the exact
defect ``BLOCKING_CLASSES`` exists to prevent. Requiring only (2) is also a
fail-open: a docs-only change whose gate genuinely could not run (no Nix) would
be accepted with no gate evidence.
"""

import pytest

from src.core.acceptance import (
    derive_acceptance,
    is_docs_only,
    DISCOVERY_SKIP,
)

# The gate's own marker for "no commands discovered in this repo"
# (src/review/verify_gate.py: `_skipped_verdict("(discovery)", ...)`).
DISCOVERY = DISCOVERY_SKIP


def _skip_finding(cmd="(discovery)", description="No typecheck/test/lint commands discovered in repo."):
    """The finding the director's ``vg.get("skipped")`` branch emits."""
    return {
        "section": "build",
        "issue_class": "verification_skipped",
        "severity": "LOW",
        "citation": "gate_skipped",
        "description": description,
        "cmd": cmd,
    }


def _accept(findings, *, cmd=None, changed_files=None):
    return derive_acceptance(
        findings=findings,
        cto_v="PASS",
        coo_v="PASS",
        cto_score=90,
        coo_score=90,
        verification_skipped_cmd=cmd,
        changed_files=changed_files,
    )


# ── the criterion itself ────────────────────────────────────────────────────

def test_docs_only_change_with_discovery_skip_is_accepted():
    """CRITERION 4. Docs-only + no verify commands -> not refused."""
    assert _accept(
        [_skip_finding()],
        cmd=DISCOVERY,
        changed_files=["docs/guide.md", "README.md"],
    ) is True


def test_single_docs_file_is_enough():
    assert _accept([_skip_finding()], cmd=DISCOVERY, changed_files=["README.md"]) is True


# ── the guards: the exemption must NOT leak ─────────────────────────────────

def test_code_change_with_discovery_skip_is_still_refused():
    """A CODE change in a repo with no verify manifest stays refused."""
    assert _accept(
        [_skip_finding()], cmd=DISCOVERY, changed_files=["src/app.py"]
    ) is False


def test_mixed_change_with_discovery_skip_is_still_refused():
    """One code file among docs is a code change."""
    assert _accept(
        [_skip_finding()], cmd=DISCOVERY, changed_files=["README.md", "src/app.py"]
    ) is False


@pytest.mark.parametrize("cmd", ["(nix)", "(sandbox)", "(flake)", "(contract)",
                                 "(manifest)", "(toctou)", "(copy)", "(verify_gate)"])
def test_docs_only_change_with_a_real_gate_skip_is_still_refused(cmd):
    """The gate was SUPPOSED to run and could not -> still blocking."""
    assert _accept(
        [_skip_finding(cmd=cmd)], cmd=cmd, changed_files=["README.md"]
    ) is False


def test_docs_only_with_unknown_changed_files_fails_closed():
    """No authoritative changed-file set -> no exemption."""
    assert _accept([_skip_finding()], cmd=DISCOVERY, changed_files=None) is False


def test_docs_only_with_empty_changed_files_fails_closed():
    assert _accept([_skip_finding()], cmd=DISCOVERY, changed_files=[]) is False


def test_discovery_skip_without_the_marker_is_still_refused():
    """A `verification_skipped` finding whose cmd the caller did not pass stays
    blocking — the predicate never infers the reason from prose."""
    assert _accept([_skip_finding()], cmd=None, changed_files=["README.md"]) is False


# ── is_docs_only ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("path", [
    "README.md", "docs/guide.md", "notes.txt", "CHANGELOG", "LICENSE",
    "docs/a/b/c.md", "ci.yml", "CODEOWNERS", ".gitignore",
])
def test_is_docs_only_accepts_docs_paths(path):
    assert is_docs_only([path]) is True


@pytest.mark.parametrize("path", [
    "src/app.py", "main.go", "package.json", "index.ts", "Makefile",
])
def test_is_docs_only_rejects_code_paths(path):
    assert is_docs_only([path]) is False


@pytest.mark.parametrize("value", [None, [], "", ["", "README.md"]])
def test_is_docs_only_fails_closed_on_unknown(value):
    assert is_docs_only(value) is False
