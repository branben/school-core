"""The absence-claim check must be WIRED into the gate, not merely exist.

A tool is used if and only if something other than memory calls it.
`scripts/failure_shape_lookup.py` carried the matching lesson ("an empty ledger
is not proof of no work") for months with zero production callers -- the
answer-side gap that produced the false claim "0 of 14 real runs succeeded".

The guard below is BEHAVIOURAL: it builds a throwaway git repo, commits a real
absence claim, and runs the gate as CI runs it. A source-text assertion would
pass while the call sat commented out; this one cannot.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import review_gate


def test_review_gate_imports_the_detector():
    assert "find_unsupported_absence_claims" in dir(review_gate) or (
        "find_unsupported_absence_claims" in review_gate.__dict__
    ) or hasattr(review_gate, "find_unsupported_absence_claims")


def test_gate_reports_an_unsupported_claim_as_a_failure():
    failures = review_gate._absence_claim_failures("0 of 14 real runs succeeded")
    assert failures, "an unwitnessed absence claim must produce a gate failure"
    assert failures[0]["check"] == "absence-claim"


def test_gate_clears_a_claim_that_names_a_witness():
    assert not review_gate._absence_claim_failures(
        "0 of 14 runs; the producer's own bookbags at `~/.hermes/bookbag/` show 7 green"
    )


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


@pytest.fixture()
def repo_with_a_claim(tmp_path):
    """A throwaway repo whose HEAD commit makes an unwitnessed claim."""
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "gate test")
    (repo / "src").mkdir()
    (repo / "src" / "widget.py").write_text("x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base: widget exists (school-core-aaaa)")
    base = _git(repo, "rev-parse", "HEAD")

    (repo / "src" / "widget.py").write_text("x = 2\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m",
         "change widget\n\nThe crew never ran\n\nschool-core-aaaa")
    head = _git(repo, "rev-parse", "HEAD")
    return repo, base, head


def test_gate_fails_on_a_real_commit_with_an_unwitnessed_claim(repo_with_a_claim):
    repo, base, head = repo_with_a_claim
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "review_gate.py"),
         "--base", base, "--head", head, "--json"],
        cwd=repo, capture_output=True, text=True,
    )
    assert proc.returncode == 1, f"gate should fail:\n{proc.stdout}\n{proc.stderr}"
    checks = {f["check"] for f in json.loads(proc.stdout)["failures"]}
    assert "absence-claim" in checks, f"absence-claim check did not fire: {checks}"
