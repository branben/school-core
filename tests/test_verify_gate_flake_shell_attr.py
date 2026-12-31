"""The verify gate must ask the flake for the shell the flake ACTUALLY provides.

Regression: the gate hardcoded `nix develop <flake>#verifyShell`. A repo whose
flake names its verification shell anything else (`devShells.verify`, the shape
used by sound-royale-ny) made nix fail with "does not provide attribute", so the
check never ran, the non-zero exit surfaced as a CRITICAL `verify_failed`, and
the issue was rejected on its merits. One hardcoded attribute name failed 100%
of the time for every repo not named exactly that.
"""

import json
import os
import stat
from pathlib import Path

import pytest

import src.review.verify_gate as verify_gate

from src.review.verify_gate import _resolve_verify_shell_attr, run_verify_gate


def _flake(tmp_path: Path, body: str) -> Path:
    flake = tmp_path / "flake"
    flake.mkdir(exist_ok=True)
    (flake / "flake.nix").write_text(body)
    return flake


def _executable(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return path


def test_prefers_verify_shell_when_the_flake_provides_it(tmp_path):
    flake = _flake(tmp_path, "{ outputs = { devShells.verifyShell = 1; devShells.verify = 2; }; }")
    assert _resolve_verify_shell_attr(flake) == "verifyShell"


def test_uses_verify_when_the_flake_has_no_verify_shell(tmp_path):
    flake = _flake(tmp_path, "{ outputs = { devShells.verify = 1; }; }")
    assert _resolve_verify_shell_attr(flake) == "verify"


def test_uses_checks_when_that_is_the_only_candidate(tmp_path):
    flake = _flake(tmp_path, "{ outputs = { devShells.checks = 1; }; }")
    assert _resolve_verify_shell_attr(flake) == "checks"


def test_finds_a_shell_named_after_an_interpolated_system(tmp_path):
    """`devShells.${system}.verifyShell` must resolve to verifyShell."""
    flake = _flake(tmp_path, "{ outputs = { devShells.${system}.verifyShell = 1; }; }")
    assert _resolve_verify_shell_attr(flake) == "verifyShell"


def test_falls_back_to_another_shell_when_no_verify_shaped_one_exists(tmp_path):
    flake = _flake(tmp_path, "{ outputs = { devShells.ci = 1; }; }")
    assert _resolve_verify_shell_attr(flake) == "ci"


def test_falls_back_to_the_legacy_attribute_when_no_shell_is_declared(tmp_path):
    """A flake whose shells a helper builds must keep working, not be skipped."""
    flake = _flake(tmp_path, "{ outputs = { packages.default = 1; }; }")
    assert _resolve_verify_shell_attr(flake) == "verifyShell"


def test_ignores_a_non_develop_shell_attribute(tmp_path):
    flake = _flake(tmp_path, "{ outputs = { packages.verify = 1; }; }")
    assert _resolve_verify_shell_attr(flake) == "verifyShell"


def test_gate_invokes_the_attribute_the_flake_actually_provides(tmp_path, monkeypatch):
    """Behavioural: the nix invocation must name the flake's real shell."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "project_verify.yaml").write_text(json.dumps({"verify": [{"cmd": "exit 0", "cwd": "."}]}))
    flake = _flake(tmp_path, "{ outputs = { devShells.verify = 1; }; }")

    recorded = tmp_path / "argv.txt"
    nix = _executable(
        tmp_path / "nix",
        '#!/bin/bash\nprintf "%s\\n" "$@" > ' + str(recorded) + '\n'
        'while [ "$1" != "--command" ]; do shift; done; shift; exec "$@"\n',
    )
    sandbox = _executable(tmp_path / "sbx", '#!/bin/bash\nshift 2; exec "$@"\n')
    monkeypatch.setattr(verify_gate, "_find_nix", lambda: str(nix))
    monkeypatch.setattr(verify_gate, "sandbox_exec_path", lambda: str(sandbox))

    contract = verify_gate.freeze_verification_contract(repo)
    result = run_verify_gate(repo, flake_path=flake, timeout=5, trusted_contract=contract)

    argv = recorded.read_text()
    assert "#verify" in argv, argv
    assert "#verifyShell" not in argv, argv
    assert result["ran"] == 1


def test_flake_without_readable_shells_still_runs_its_checks(tmp_path, monkeypatch):
    """Regression guard: the gate must not silence a repo it cannot parse."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "project_verify.yaml").write_text(json.dumps({"verify": [{"cmd": "exit 0", "cwd": "."}]}))
    flake = _flake(tmp_path, "{ outputs = { packages.default = 1; }; }")

    nix = _executable(
        tmp_path / "nix",
        '#!/bin/bash\nwhile [ "$1" != "--command" ]; do shift; done; shift; exec "$@"\n',
    )
    sandbox = _executable(tmp_path / "sbx", '#!/bin/bash\nshift 2; exec "$@"\n')
    monkeypatch.setattr(verify_gate, "_find_nix", lambda: str(nix))
    monkeypatch.setattr(verify_gate, "sandbox_exec_path", lambda: str(sandbox))

    contract = verify_gate.freeze_verification_contract(repo)
    result = run_verify_gate(repo, flake_path=flake, timeout=5, trusted_contract=contract)

    assert result["ran"] == 1
    assert result["passed"], json.dumps(result)
