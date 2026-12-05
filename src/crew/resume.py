#!/usr/bin/env python3
"""resume.py — Resume-on-existing-PR path.

Checks if a PR already exists for a bead/branch and resumes from
the appropriate phase instead of starting from scratch.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Optional


def find_existing_pr(
    repo_root: Path | str,
    bead_id: str,
    *,
    use_gh: bool = True,
) -> dict:
    """Find an existing PR for a bead.

    Returns:
        {found: bool, pr_number: int | None, branch: str | None, url: str | None}
    """
    root = Path(repo_root)
    result = {"found": False, "pr_number": None, "branch": None, "url": None}

    if not use_gh:
        return result

    try:
        # Search for PRs with bead ID in title or branch
        proc = subprocess.run(
            ["gh", "pr", "list", "--search", bead_id, "--json", "number,title,headRefName,url,state"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            return result

        import json
        prs = json.loads(proc.stdout) if proc.stdout.strip() else []
        for pr in prs:
            if pr.get("state") == "OPEN":
                result["found"] = True
                result["pr_number"] = pr.get("number")
                result["branch"] = pr.get("headRefName")
                result["url"] = pr.get("url")
                break
    except (subprocess.TimeoutExpired, OSError, Exception):
        pass

    return result


def determine_resume_phase(pr_info: dict) -> str:
    """Determine which phase to resume from based on PR state.

    Returns the phase name to resume from.
    """
    if not pr_info.get("found"):
        return "prime"  # Start from scratch

    # If PR exists but is draft, resume from implement
    # If PR is ready for review, resume from review
    # Default: resume from implement
    return "implement"


def get_pr_checks_status(
    repo_root: Path | str,
    pr_number: int,
) -> dict:
    """Get the CI check status for a PR.

    Returns:
        {passing: bool, checks: list[dict], summary: str}
    """
    root = Path(repo_root)
    result = {"passing": False, "checks": [], "summary": "unknown"}

    try:
        proc = subprocess.run(
            ["gh", "pr", "checks", str(pr_number), "--json", "name,state,conclusion"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            return result

        import json
        checks = json.loads(proc.stdout) if proc.stdout.strip() else []
        result["checks"] = checks
        all_pass = all(
            c.get("conclusion") == "success" or c.get("state") == "SUCCESS"
            for c in checks
        ) if checks else False
        result["passing"] = all_pass
        result["summary"] = "passing" if all_pass else "failing"
    except (subprocess.TimeoutExpired, OSError, Exception):
        pass

    return result