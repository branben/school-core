"""End-to-end wiring for criterion 4.

The unit tests in ``tests/test_docs_only_exemption.py`` prove the PREDICATE. This
file proves the WIRING: the real ``_run_two_judge_review`` passes the verify
gate's own skip marker and the caller's authoritative changed-file set into that
one predicate — so the exemption holds through the real path and not only in a
direct call.
"""
from types import SimpleNamespace
from unittest.mock import patch

from src.core.director import _run_two_judge_review
from src.review.adversarial_reviewer import ReviewResult, Verdict
from bookbag import write_bookbag


class _FakeReviewer:
    """Unanimous PASS, so acceptance is decided by the build evidence alone."""

    def __init__(self, call_model_fn=None):
        self.call_model_fn = call_model_fn

    def review(self, **kwargs):
        return ReviewResult(verdict=Verdict.PASS, findings=[])


class _FakeOrca:
    def __init__(self):
        pass

    def execute(self, **kwargs):
        return SimpleNamespace(timed_out=False, exit_code=0, duration_ms=0, stderr="")


# Exactly what the gate returns for a repo that declares no verify commands.
DISCOVERY_VG = {
    "passed": False,
    "skipped": True,
    "failures": [{
        "cmd": "(discovery)",
        "exit": None,
        "stderr": "No typecheck/test/lint commands discovered in repo.",
    }],
    "ran": 0,
}


def _run(monkeypatch, tmp_path, *, changed_files, vg=DISCOVERY_VG):
    bead = "bead-docs-only-wiring"
    write_bookbag(
        bead, student="coder", domain="python-testing", difficulty="medium",
        task="write tests", output="# Notes\n\nProse only.",
        repo="branben/sound-royale-ny",
    )
    monkeypatch.setattr(
        "src.core.director._resolve_repo_path",
        lambda repo, explicit_path=None: tmp_path,
    )
    monkeypatch.setattr(
        "src.core.director.run_verify_gate",
        lambda repo_path, project_verify=None, **kwargs: vg,
    )
    task = {"domain": "python-testing", "difficulty": "medium"}
    if changed_files is not None:
        task["artifact_identity"] = {"changed_files": changed_files}
    with patch("src.core.director.AdversarialReviewer", _FakeReviewer), \
         patch("src.core.director.OrcaExecutionManager", _FakeOrca), \
         patch("src.core.director.call_model", side_effect=RuntimeError("no model")):
        return _run_two_judge_review(
            bead=bead, output="# Notes", task=task, repo="branben/sound-royale-ny"
        )


def test_real_path_accepts_a_docs_only_discovery_skip(monkeypatch, tmp_path):
    """CRITERION 4 through the real path: docs-only + no verify commands."""
    result = _run(monkeypatch, tmp_path, changed_files=["README.md", "docs/guide.md"])
    assert result["accepted"] is True


def test_real_path_still_refuses_a_code_change(monkeypatch, tmp_path):
    """The exemption must not leak: a code change in the same repo is refused."""
    result = _run(monkeypatch, tmp_path, changed_files=["src/app.py"])
    assert result["accepted"] is False


def test_real_path_still_refuses_when_changed_files_are_unknown(monkeypatch, tmp_path):
    """Fail closed: no authoritative changed-file set -> no exemption."""
    result = _run(monkeypatch, tmp_path, changed_files=None)
    assert result["accepted"] is False


def test_real_path_still_refuses_a_gate_that_could_not_run(monkeypatch, tmp_path):
    """A docs-only change whose gate genuinely could not run stays refused."""
    nix_vg = {
        "passed": False,
        "skipped": True,
        "failures": [{"cmd": "(nix)", "exit": None, "stderr": "Nix not found"}],
        "ran": 0,
    }
    result = _run(
        monkeypatch, tmp_path, changed_files=["README.md"], vg=nix_vg
    )
    assert result["accepted"] is False
