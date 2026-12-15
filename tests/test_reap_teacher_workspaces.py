"""Tests for scripts/reap_teacher_workspaces.sh.

The reaper is destructive by design: it deletes Orca workspaces. These tests
pin the properties that make it safe to run unattended:

1. A dry run never deletes and never touches Orca. Both spellings must work --
   the ``--dry-run`` argument and the ``DRY_RUN`` environment variable, in any
   case. The environment variable used to be silently ignored, so
   ``DRY_RUN=1 bash reaper.sh`` deleted live workspaces while appearing to be
   a preview.
2. The reaper never removes the newest workspace for a teacher role, so a
   cycle that is running right now is never reaped out from under itself.
3. A workspace whose age cannot be determined is skipped, never removed: the
   grace rail fails CLOSED.

The tests run the real script against a throwaway workspace root, so the rails
are exercised for real rather than mocked. A fake ``orca`` on PATH records
every invocation, so a dry-run test can prove the removal path was never
reached -- rather than inferring it from a directory that happens to still
exist because a real ``orca`` was absent.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "reap_teacher_workspaces.sh"

# Fixed, DISTINCT timestamps: ``old`` predates ``new`` by one hour, so the
# "newest" workspace for the role is unambiguous. With equal mtimes ``ls -1dt``
# tie-breaks on name, not chronology, and the newest-role test proves nothing.
OLD_TS = 1_600_000_000
NEW_TS = OLD_TS + 3_600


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


def _write_shim(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(0o755)
    return path


@pytest.fixture
def workspace_root(tmp_path: Path) -> Path:
    """A throwaway Orca workspace root holding two teacher workspaces.

    ``teacher-cto-old`` is an hour older than ``teacher-cto-new``, so ``old``
    is the one a reaper is allowed to remove and ``new`` is the one it must
    keep -- unambiguously.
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

    for name, ts in (("teacher-cto-old", OLD_TS), ("teacher-cto-new", NEW_TS)):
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
        # Rail 4 (grace window) looks at the mtime of the workspace dir itself
        # (a real `git init` leaves a .git DIRECTORY, so pointer_dir == ws).
        # Age it well past any grace window, with distinct timestamps.
        os.utime(ws, (ts, ts))

    return root


@pytest.fixture
def tmp_repo(tmp_path: Path) -> Path:
    """A throwaway repo for REPO_PATH.

    The reaper runs `git -C "$REPO" worktree prune` after the loop. Pointing
    REPO_PATH here keeps the tests from mutating the real checkout's worktree
    admin data.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo)
    (repo / "README.md").write_text("seed\n")
    _git("add", ".", cwd=repo)
    _git("commit", "-q", "-m", "seed", cwd=repo)
    return repo


@pytest.fixture
def orca_stub(tmp_path: Path):
    """A fake ``orca`` on PATH that records every invocation to a log file.

    Returns ``(bindir, log_path)``. Prepend ``bindir`` to PATH and point
    ``ORCA_CALL_LOG`` at ``log_path``.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "orca.log"
    _write_shim(bindir / "orca", '#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$ORCA_CALL_LOG"\n')
    return bindir, log


def _run_reaper(
    workspace_root,
    *args,
    dry_run=None,
    orca_stub=None,
    repo_path=REPO_ROOT,
    path_prepend=(),
):
    env = dict(os.environ)
    env["ORCA_WORKSPACE_ROOT"] = str(workspace_root)
    env["REAP_GRACE_MINUTES"] = "0"
    env["REPO_PATH"] = str(repo_path)
    # Set DRY_RUN EXPLICITLY in every case: leaving it unset would let an
    # inherited truthy DRY_RUN from the ambient environment leak into the
    # non-dry-run tests and silently turn them into previews.
    env["DRY_RUN"] = dry_run if dry_run is not None else "0"

    prepend: list[str] = []
    if orca_stub is not None:
        bindir, log = orca_stub
        prepend.append(str(bindir))
        env["ORCA_CALL_LOG"] = str(log)
    prepend.extend(str(p) for p in path_prepend)
    if prepend:
        env["PATH"] = ":".join(prepend) + ":" + env.get("PATH", "")

    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _decision_lines(stdout: str) -> set[str]:
    return set(stdout.splitlines())


def _assert_orca_untouched(orca_stub) -> None:
    _, log = orca_stub
    assert not log.exists(), f"dry run invoked orca: {log.read_text()}"


def _assert_old_previewed_and_new_kept(workspace_root, stdout: str) -> None:
    """The complete decision lines: WHICH workspace is previewed and which is
    kept. Substring checks would pass on an inverted decision."""
    lines = _decision_lines(stdout)
    assert f"reap: would remove {workspace_root / 'teacher-cto-old'}" in lines, stdout
    assert f"reap: would remove {workspace_root / 'teacher-cto-new'}" not in lines, stdout
    assert f"reap: skip newest-in-role {workspace_root / 'teacher-cto-new'}" in lines, stdout


def test_dry_run_env_var_does_not_delete(workspace_root, tmp_repo, orca_stub):
    """DRY_RUN=1 must be honoured -- it used to be silently ignored."""
    result = _run_reaper(workspace_root, dry_run="1", orca_stub=orca_stub, repo_path=tmp_repo)

    assert result.returncode == 0, result.stderr
    _assert_old_previewed_and_new_kept(workspace_root, result.stdout)
    # The old workspace must still exist: a dry run deletes nothing.
    assert (workspace_root / "teacher-cto-old").exists()
    # Stronger than "the dir still exists": Orca must never be invoked. A
    # fall-through to removal would otherwise hide behind an absent `orca`.
    _assert_orca_untouched(orca_stub)


def test_dry_run_argument_does_not_delete(workspace_root, tmp_repo, orca_stub):
    result = _run_reaper(workspace_root, "--dry-run", orca_stub=orca_stub, repo_path=tmp_repo)

    assert result.returncode == 0, result.stderr
    _assert_old_previewed_and_new_kept(workspace_root, result.stdout)
    assert (workspace_root / "teacher-cto-old").exists()
    _assert_orca_untouched(orca_stub)


def test_dry_run_mixed_case_value_is_honoured(workspace_root, tmp_repo, orca_stub):
    """A truthy value in ANY case must preview, never remove."""
    result = _run_reaper(workspace_root, dry_run="YeS", orca_stub=orca_stub, repo_path=tmp_repo)

    assert result.returncode == 0, result.stderr
    _assert_old_previewed_and_new_kept(workspace_root, result.stdout)
    assert (workspace_root / "teacher-cto-old").exists()
    _assert_orca_untouched(orca_stub)


def test_reaper_never_removes_newest_workspace_for_a_role(workspace_root, tmp_repo, orca_stub):
    """The workspace belonging to the cycle running right now is kept."""
    result = _run_reaper(workspace_root, "--dry-run", orca_stub=orca_stub, repo_path=tmp_repo)

    assert result.returncode == 0, result.stderr
    _assert_old_previewed_and_new_kept(workspace_root, result.stdout)
    _assert_orca_untouched(orca_stub)


def test_undated_workspace_is_skipped_not_removed(workspace_root, tmp_repo, orca_stub, tmp_path):
    """A workspace whose age cannot be determined must never be reaped.

    Fail-open here would be a silent deletion: an unreadable mtime must make
    the workspace ineligible, not epoch-old.
    """
    bad_bin = tmp_path / "badstat"
    bad_bin.mkdir()
    _write_shim(bad_bin / "stat", '#!/usr/bin/env bash\necho "not-a-number"\n')

    result = _run_reaper(
        workspace_root, orca_stub=orca_stub, repo_path=tmp_repo, path_prepend=[bad_bin]
    )

    assert result.returncode == 0, result.stderr
    assert f"reap: skip undated {workspace_root / 'teacher-cto-old'}" in _decision_lines(
        result.stdout
    ), result.stdout
    assert (workspace_root / "teacher-cto-old").exists()
    _assert_orca_untouched(orca_stub)


def test_real_run_drives_orca_to_remove(workspace_root, tmp_repo, orca_stub):
    """The negative dry-run assertions are only meaningful if the removal path
    really does call Orca when it is NOT a dry run."""
    result = _run_reaper(workspace_root, orca_stub=orca_stub, repo_path=tmp_repo)

    assert result.returncode == 0, result.stderr
    calls = orca_stub[1].read_text()
    assert "terminal close" in calls, calls
    assert "worktree rm" in calls, calls
    assert str(workspace_root / "teacher-cto-old") in calls, calls


def test_reaper_always_exits_zero(workspace_root, tmp_repo, orca_stub):
    """The reaper is advisory cleanup; it must never fail a cycle."""
    result = _run_reaper(workspace_root, "--dry-run", orca_stub=orca_stub, repo_path=tmp_repo)
    assert result.returncode == 0, result.stderr


def test_usage_header_documents_both_dry_run_spellings():
    """The USAGE HEADER must name the env var, or the trap is undocumented.

    Scoped to the header block (everything before `set -uo pipefail`): the
    implementation comments and the argument check contain `--dry-run` too, so
    scanning the whole file would pass even if the header dropped it.
    """
    body = SCRIPT.read_text()
    header = body.split("set -uo pipefail", 1)[0]
    assert "DRY_RUN" in header
    assert "--dry-run" in header


def test_script_is_syntactically_valid():
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True, timeout=60)
