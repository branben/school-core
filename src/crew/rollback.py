#!/usr/bin/env python3
"""rollback.py — Rollback/revert mechanism for bad PRs.

Provides git revert for a commit or PR, with safety checks.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Optional


def revert_commit(
    repo_root: Path | str,
    commit_sha: str,
    *,
    no_edit: bool = True,
    push: bool = False,
) -> dict:
    """Revert a single commit.

    Args:
        repo_root: Repository root.
        commit_sha: The commit to revert.
        no_edit: If True, use --no-edit (auto-commit).
        push: If True, push the revert commit.

    Returns:
        {success: bool, reverted_sha: str, error: str | None}
    """
    root = Path(repo_root)
    args = ["git", "revert", commit_sha]
    if no_edit:
        args.append("--no-edit")

    try:
        result = subprocess.run(
            args,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {"success": False, "reverted_sha": "", "error": str(exc)}

    if result.returncode != 0:
        return {
            "success": False,
            "reverted_sha": "",
            "error": result.stderr.strip() or result.stdout.strip(),
        }

    # Get the new commit SHA
    try:
        sha_result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=10,
        )
        new_sha = sha_result.stdout.strip() if sha_result.returncode == 0 else ""
    except (subprocess.TimeoutExpired, OSError):
        new_sha = ""

    if push:
        try:
            subprocess.run(
                ["git", "push"],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=60,
            )
        except (subprocess.TimeoutExpired, OSError):
            pass

    return {"success": True, "reverted_sha": new_sha, "error": None}


def revert_range(
    repo_root: Path | str,
    from_sha: str,
    to_sha: str,
    *,
    no_edit: bool = True,
) -> dict:
    """Revert a range of commits (from_sha..to_sha).

    Returns:
        {success: bool, reverted_count: int, error: str | None}
    """
    root = Path(repo_root)
    # Get commit list
    try:
        result = subprocess.run(
            ["git", "rev-list", "--reverse", f"{from_sha}..{to_sha}"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {"success": False, "reverted_count": 0, "error": str(exc)}

    if result.returncode != 0:
        return {
            "success": False,
            "reverted_count": 0,
            "error": result.stderr.strip(),
        }

    commits = [c.strip() for c in result.stdout.strip().splitlines() if c.strip()]
    reverted = 0
    for sha in commits:
        r = revert_commit(root, sha, no_edit=no_edit)
        if not r["success"]:
            return {
                "success": False,
                "reverted_count": reverted,
                "error": f"Failed to revert {sha}: {r['error']}",
            }
        reverted += 1

    return {"success": True, "reverted_count": reverted, "error": None}


def create_revert_branch(
    repo_root: Path | str,
    branch_name: str,
    commit_sha: str,
) -> dict:
    """Create a branch with a revert commit for a PR.

    Returns:
        {success: bool, branch: str, error: str | None}
    """
    root = Path(repo_root)
    try:
        # Create branch
        subprocess.run(
            ["git", "checkout", "-b", branch_name],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        # Revert the commit
        result = revert_commit(root, commit_sha, no_edit=True)
        if not result["success"]:
            # Go back to original branch
            subprocess.run(
                ["git", "checkout", "-"],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=30,
            )
            return {"success": False, "branch": "", "error": result["error"]}
        return {"success": True, "branch": branch_name, "error": None}
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        return {"success": False, "branch": "", "error": str(exc)}