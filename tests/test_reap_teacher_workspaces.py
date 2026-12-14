"""Tests for scripts/reap_teacher_workspaces.sh.

The reaper is destructive by design: it deletes Orca workspaces. These tests
pin the two properties that make it safe to run unattended:

1. A dry run never deletes. Both spellings must work -- the ``--dry-run``
   argument and the ``DRY_RUN=1`` environment variable. The environment
   variable used to be silently ignored, so ``DRY_RUN=1 bash reaper.sh``
   deleted live workspaces while appearing to be a preview.
2. The reaper never removes the newest workspace for a teacher role, so a
   cycle that is running right now is never reaped out from under itself.

The tests exercise the real script against a throwaway workspace root, so
the rails are exercised for real rather than mocked.
"""

from __future__ import annotations

import os
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "reap_teacher_workspaces.sh"


def _git(*args: str, cwd: Path) -> None:
    # Supply an explicit identity and disable signing: a CI runner has no
    # global user.email/user.name and no signing key, so a bare `git commit`
    # fails with exit status 128. Tests must not depend on ambient git config.
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "user.name=Test",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=cwd,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


@pytest.fixture
def workspace_root(tmp_path: Path) -> Path:
    """A throwaway Orca workspace root holding two teacher workspaces.

    ``teacher-cto-old`` is older than ``teacher-cto-new``, so ``old`` is the
    one a reaper is allowed to remove and ``new`` is the one it must keep.
    """
    root = tmp_path / "workspaces"
    root.mkdir()

    # A shared git repo, so rail 2 ("merged into origin/main") can hold.
    origin = tmp_path / "origin"
    origin.mkdir()
    _git("init", "-q", "-b", "main", cwd=origin)
    (origin / "README.md").write_text("seed\n")
    _git("add", ".", cwd=origin)
    _git("commit", "-q", "-m", "seed", cwd=origin)

    for name in ("teacher-cto-old", "teacher-cto-new"):
        ws = root / name
        ws.mkdir()
        _git("init", "-q", "-b", "main", cwd=ws)
        (ws / "README.md").write_text("seed\n")
        _git("add", ".", cwd=ws)
        _git("commit", "-q", "-m", "seed", cwd=ws)
        # The workspace is "merged into origin/main" for rail 2.
        _git("remote", "add", "origin", str(origin), cwd=ws)
        _git("fetch", "-q", "origin", cwd=ws)
        _git("reset", "-q", "--hard", "origin/main", cwd=ws)
        # Rail 4 (grace window) looks at the mtime of the workspace's parent
        # dir when a .git pointer file is present; age the workspace so it is
        # well past any grace window.
        old = 1_600_000_000
        os.utime(ws, (old, old))

    return root


def _run_reaper(workspace_root: Path, *args: str, env_extra: dict[str, str] | None = None):
    env = dict(os.environ)
    env["ORCA_WORKSPACE_ROOT"] = str(workspace_root)
    env["REAP_GRACE_MINUTES"] = "0"
    env["REPO_PATH"] = str(REPO_ROOT)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_dry_run_env_var_does_not_delete(workspace_root: Path):
    """DRY_RUN=1 must be honoured -- it used to be silently ignored."""
    result = _run_reaper(workspace_root, env_extra={"DRY_RUN": "1"})

    assert result.returncode == 0, result.stderr
    assert "would remove" in result.stdout, result.stdout
    assert "removed=" in result.stdout
    # The old workspace must still exist: a dry run deletes nothing.
    assert (workspace_root / "teacher-cto-old").exists()


def test_dry_run_argument_does_not_delete(workspace_root: Path):
    result = _run_reaper(workspace_root, "--dry-run")

    assert result.returncode == 0, result.stderr
    assert "would remove" in result.stdout, result.stdout
    assert (workspace_root / "teacher-cto-old").exists()


def test_reaper_never_removes_newest_workspace_for_a_role(workspace_root: Path):
    """The workspace belonging to the cycle running right now is kept.

    Removal itself goes through Orca's CLI, which is not available in a test
    environment, so this asserts on the decision the script prints rather
    than on the filesystem: the newest workspace for the role must be
    reported as skipped, never as removed.
    """
    result = _run_reaper(workspace_root, "--dry-run")

    assert result.returncode == 0, result.stderr
    assert "skip newest-in-role" in result.stdout, result.stdout
    assert "teacher-cto-new" in result.stdout, result.stdout
    assert "would remove" in result.stdout, result.stdout
    assert "teacher-cto-old" in result.stdout, result.stdout


def test_reaper_always_exits_zero(workspace_root: Path):
    """The reaper is advisory cleanup; it must never fail a cycle."""
    result = _run_reaper(workspace_root, "--dry-run")
    assert result.returncode == 0, result.stderr


def test_script_documents_both_dry_run_spellings():
    """The usage line must name the env var, or the trap is undocumented."""
    body = SCRIPT.read_text()
    assert "DRY_RUN" in body
    assert "--dry-run" in body


def test_script_is_syntactically_valid():
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True, timeout=60)
