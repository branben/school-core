"""Execution evidence in the two-teacher review (BUILD lens).

The repo verify gate (verify_gate.py) now feeds REAL hermetic build/test
results into ``_run_two_judge_review``: real failures are CRITICAL
auto-vetoes (the repo's declared verify contract failing on the actual
checkout is hard evidence, not model opinion), skips are loud advisory
findings (never a fabricated pass), and the bookbag carries the raw
verification output (the ``verification`` field from HANDOFF.md's schema).
"""

from pathlib import Path
from types import SimpleNamespace

from unittest.mock import patch

import src.core.director as director
from src.core.director import _run_two_judge_review  # noqa: E402
from src.review.adversarial_reviewer import ReviewResult, Verdict  # noqa: E402
from bookbag import write_bookbag, read_bookbag  # noqa: E402


class _FakeReviewer:
    """Returns an unanimous PASS so acceptance is decided by build evidence."""

    def __init__(self, call_model_fn=None):
        self.call_model_fn = call_model_fn

    def review(self, **kwargs):
        return ReviewResult(verdict=Verdict.PASS, findings=[])


class _FakeOrca:
    """Keep build-gate tests hermetic; Orca is covered by live integration tests."""

    def __init__(self):
        pass

    def execute(self, **kwargs):
        return SimpleNamespace(
            timed_out=False,
            exit_code=0,
            duration_ms=0,
            stderr="",
        )


def _review_with_build_gate(monkeypatch, repo_path, vg_result, bead="bead-build-gate", gate=None):
    repo = "branben/sound-royale-ny"
    write_bookbag(
        bead,
        student="coder",
        domain="python-testing",
        difficulty="medium",
        task="write tests",
        output="def test_x(): pass",
        repo=repo,
    )
    monkeypatch.setattr(
        "src.core.director._resolve_repo_path", lambda repo, explicit_path=None: repo_path
    )
    monkeypatch.setattr(
        "src.core.director.run_verify_gate",
        gate or (lambda repo_path, project_verify=None, **kwargs: vg_result),
    )
    with patch("src.core.director.AdversarialReviewer", _FakeReviewer), \
         patch("src.core.director.OrcaExecutionManager", _FakeOrca), \
         patch("src.core.director.call_model", side_effect=RuntimeError("no model in tests")):
        return _run_two_judge_review(
            bead=bead,
            output="def test_x(): pass",
            task={"domain": "python-testing", "difficulty": "medium"},
            repo=repo,
        )


def _finding(result, issue_class):
    return next((f for f in result["findings"] if f.get("issue_class") == issue_class), None)


def test_build_verify_real_failure_vetoes_review(monkeypatch, tmp_path):
    """A real verify-gate failure (compile/test/lint) is CRITICAL → auto-veto,
    even when both teachers would PASS."""
    vg = {
        "passed": False,
        "failures": [{
            "cmd": "python3 -m compileall -q *.py",
            "exit": 1,
            "stderr": "SyntaxError: invalid syntax in director.py",
        }],
        "ran": 1,
    }
    result = _review_with_build_gate(monkeypatch, tmp_path, vg)

    assert result["accepted"] is False
    finding = _finding(result, "verify_failed")
    assert finding is not None
    assert finding["severity"] == "CRITICAL"
    assert "SyntaxError" in finding["description"]
    assert result["build_verification"] is not None
    assert "passed" in result["build_verification"]

    bag = read_bookbag("bead-build-gate", repo="branben/sound-royale-ny")
    assert bag is not None
    assert bag.get("verification") is not None
    assert "SyntaxError" in bag["verification"]


def test_build_verify_skipped_vetoes_review(monkeypatch, tmp_path):
    """A skipped gate (no Nix / no declared commands) is a loud LOW advisory
    that must not fabricate a pass — and, since the C4 posture fix (issue
    #139 / SCH-23), it must not accept either: the default review posture
    treats "gate could not run" as non-accepting, so the reusable gate keeps
    its soft-skip while review acceptance fail-closes on the class."""
    vg = {
        "passed": False,
        "skipped": True,
        "failures": [{"cmd": "(nix)", "exit": None, "stderr": "Nix not found — verify gate SKIPPED."}],
        "ran": 0,
    }
    # These assertions pin the DEFAULT (non-strict) severity. If the test
    # process inherits VERIFY_GATE_STRICT=1 the director emits CRITICAL, so
    # the test would fail on correct strict-mode behaviour.
    monkeypatch.delenv("VERIFY_GATE_STRICT", raising=False)
    result = _review_with_build_gate(monkeypatch, tmp_path, vg)

    assert result["accepted"] is False
    assert result["has_blocking_finding"] is True
    finding = _finding(result, "verification_skipped")
    assert finding is not None
    assert finding["severity"] == "LOW"
    assert "Nix not found" in finding["description"]


def test_build_verify_passed_adds_positive_evidence(monkeypatch, tmp_path):
    """A green gate adds a positive LOW finding and lands in the bookbag."""
    vg = {"passed": True, "failures": [], "ran": 1}
    result = _review_with_build_gate(monkeypatch, tmp_path, vg)

    assert result["accepted"] is True
    finding = _finding(result, "verification_passed")
    assert finding is not None
    assert finding["severity"] == "LOW"
    bag = read_bookbag("bead-build-gate", repo="branben/sound-royale-ny")
    assert '"passed": true' in bag.get("verification", "")


def test_build_verify_no_repo_path_is_loudly_skipped_and_refused(monkeypatch, tmp_path):
    """No resolvable checkout records a visible soft-skip, not a silent pass —
    and since the C4 posture fix it also refuses acceptance: an unrunnable
    gate can never be evidence for accepting work (issue #139)."""
    def _boom(*args, **kwargs):
        raise AssertionError("run_verify_gate must not be called without a repo path")

    monkeypatch.setattr("src.core.director.run_verify_gate", _boom)
    # Same as the test above: pin the DEFAULT severity, not the strict-mode one.
    monkeypatch.delenv("VERIFY_GATE_STRICT", raising=False)
    result = _review_with_build_gate(monkeypatch, None, None)

    assert result["accepted"] is False
    assert result["build_verification"] is not None
    finding = _finding(result, "verification_skipped")
    assert finding is not None
    assert finding["severity"] == "LOW"
    assert "checkout" in finding["description"].lower()


def test_build_verify_pins_flake_to_director_checkout(monkeypatch, tmp_path):
    """The review gate must not depend on the process working directory.

    Pins to the REPO ROOT (the directory that actually contains flake.nix),
    not to director.py's own package directory. director.py lives at
    src/core/director.py, so its package dir is src/core — which has no
    flake.nix. Asserting the package dir was the pre-reorg value and broke
    when director.py moved under src/.
    """
    captured = {}

    def fake_gate(**kwargs):
        captured.update(kwargs)
        return {"passed": True, "failures": [], "ran": 1}

    result = _review_with_build_gate(monkeypatch, tmp_path, None, gate=fake_gate)

    assert result["accepted"] is True
    flake_dir = captured["flake_path"]
    # The contract: it resolves to the repo root, which owns flake.nix.
    assert (flake_dir / "flake.nix").exists(), (
        f"flake_path {flake_dir} does not contain flake.nix — "
        f"the verify gate would silently skip its flake check"
    )
    # And it must NOT be the module's own package directory (cwd-dependence).
    assert flake_dir != Path(director.__file__).resolve().parent


def test_build_verify_gate_error_is_strict_veto(monkeypatch, tmp_path):
    """Strict mode must reject an internal gate error instead of accepting it."""
    monkeypatch.setenv("VERIFY_GATE_STRICT", "1")

    def _boom(*args, **kwargs):
        raise RuntimeError("copytree failed")

    result = _review_with_build_gate(monkeypatch, tmp_path, None, gate=_boom)

    assert result["accepted"] is False
    finding = _finding(result, "verify_gate_error")
    assert finding is not None
    assert finding["severity"] == "CRITICAL"
    assert "copytree failed" in finding["description"]
    assert result["build_verification"] is not None


def test_build_verify_disabled_by_env(monkeypatch, tmp_path):
    """REVIEW_RUN_VERIFY_GATE=0 is the kill-switch for hermetic runs."""
    monkeypatch.setenv("REVIEW_RUN_VERIFY_GATE", "0")

    def _boom(*args, **kwargs):
        raise AssertionError("run_verify_gate must not run when disabled")

    monkeypatch.setattr("src.core.director.run_verify_gate", _boom)
    result = _review_with_build_gate(monkeypatch, tmp_path, None)

    assert result["accepted"] is True          # recorded, NOT blocking
    assert result["build_verification"] is None
    finding = _finding(result, "gate_disabled")
    assert finding is not None
    assert finding["severity"] == "LOW"
