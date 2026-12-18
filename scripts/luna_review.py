#!/usr/bin/env python3
"""Review a pull request and post the review as the reviewer account.

WHY THIS EXISTS: branch protection on `branben/school-core` requires
`required_approving_review_count: 1` from a non-author with write access, and
NOTHING in this repo submits a review. Green pull requests therefore sit at
REVIEW_REQUIRED forever. This script runs a reviewer and posts its findings
under the `luna-whymage` identity, whose approval is the one that counts.

SAFETY POSTURE (deliberate, and the reason this is safe to run unattended):
  * COMMENT-ONLY by default. It never approves unless `--approve` is passed
    AND the reviewer emitted a parsable PASS verdict. The safe action is the
    default action.
  * It never merges, never pushes, never force-pushes, and never writes to the
    working tree.
  * The reviewer token is read from disk on the runner and is never printed,
    logged, or passed on a command line.

Usage:
    scripts/luna_review.py --pr 204 [--repo branben/school-core] [--dry-run]
    scripts/luna_review.py --pr 204 --approve      # opt-in, still requires PASS
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NoReturn

REVIEWER_LOGIN = "luna-whymage"
TOKEN_PATHS = (
    Path.home() / ".config" / "hermes" / "gh-reviewer-token",
    Path.home() / ".hermes" / "profiles" / "student-whymage" / ".env",
)
REVIEW_PROFILE = "student-reviewer"
STANDARD = "docs/quality-gates-checklist.md"

BRIEF = """You are reviewing pull request #{pr} in {repo}.

Title: {title}
Author: {author}
Head: {head}  (base {base})

The diff is saved at: {diff_path}
Read it with the read_file tool, then open the files it touches to judge them in
context. Do not fix anything and do not write to any file - this is a review
only.

Apply the repository's own review standard, saved at: {standard_path}
It is injected into the repo as a checklist; use it as the rubric.

Report in EXACTLY this shape, and keep it short enough to read on a PR:

VERDICT: PASS
or
VERDICT: FAIL

Then, if there are findings, one bullet each:
- `path/file.py:123` - what is wrong, in one sentence, and the concrete fix.

VERDICT: PASS means you found no blocking defect. Use FAIL for a real defect
that should block the merge, not for style preferences. If you find nothing
blocking, say so in one line and still emit the VERDICT line - a review without
a parsable verdict is treated as no verdict at all.
"""


def fail(message: str) -> "NoReturn":  # type: ignore[valid-type]
    print(f"::error::{message}")
    raise SystemExit(1)


def note(message: str) -> None:
    print(f"luna-review: {message}")


def reviewer_token() -> str:
    """Read the reviewer token from disk. Never printed, never in argv."""
    for path in TOKEN_PATHS:
        if not path.exists():
            continue
        if path.name == "gh-reviewer-token":
            token = path.read_text().strip()
            if token:
                return token
        else:
            for line in path.read_text().splitlines():
                if line.startswith("GITHUB_TOKEN="):
                    token = line.split("=", 1)[1].strip()
                    if token:
                        return token
    fail(
        "no reviewer token found on this machine "
        f"(looked in {', '.join(str(p) for p in TOKEN_PATHS)})"
    )


def gh(
    args: list[str],
    token: str,
    check: bool = True,
    stdin: str | None = None,
) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["GH_TOKEN"] = token
    env.pop("GITHUB_TOKEN", None)
    return subprocess.run(
        ["gh", *args],
        env=env,
        capture_output=True,
        text=True,
        input=stdin,
        check=check,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr", required=True, type=int, help="pull request number")
    parser.add_argument("--repo", default="branben/school-core")
    parser.add_argument(
        "--repo-root",
        default=str(Path(__file__).resolve().parent.parent),
        help="the checkout to review against",
    )
    parser.add_argument(
        "--approve",
        action="store_true",
        help="also APPROVE when the verdict is PASS (off by default)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the review and the brief, post nothing",
    )
    args = parser.parse_args()

    if shutil.which("gh") is None:
        fail("the gh CLI is not on PATH")

    token = reviewer_token()
    repo_root = Path(args.repo_root).resolve()

    # Identity check: fail closed if the token is not the reviewer account.
    who = gh(["api", "user", "--jq", ".login"], token).stdout.strip()
    if who != REVIEWER_LOGIN:
        fail(f"token identity is {who!r}, expected {REVIEWER_LOGIN!r}")

    meta_raw = gh(
        [
            "pr",
            "view",
            str(args.pr),
            "--repo",
            args.repo,
            "--json",
            "title,author,headRefOid,baseRefName,headRefName,state",
        ],
        token,
    ).stdout
    meta = json.loads(meta_raw)
    author = (meta.get("author") or {}).get("login", "")
    if author == REVIEWER_LOGIN:
        note(f"PR #{args.pr} was authored by {REVIEWER_LOGIN}; skipping (no self-review)")
        return 0
    if meta.get("state") != "OPEN":
        note(f"PR #{args.pr} is {meta.get('state')}; skipping")
        return 0

    head_sha = meta.get("headRefOid", "")
    diff = gh(["pr", "diff", str(args.pr), "--repo", args.repo], token).stdout
    if not diff.strip():
        fail(f"PR #{args.pr} has an empty diff - refusing to review")

    # RECONCILE BEFORE POSTING: one review per head SHA. Re-running the job on
    # the same push must not stack duplicates on the PR.
    existing = json.loads(
        gh(
            [
                "api",
                f"repos/{args.repo}/pulls/{args.pr}/reviews",
                "--paginate",
                "--jq",
                f'[.[] | select(.user.login == "{REVIEWER_LOGIN}")'
                f" | .commit_id] | unique",
            ],
            token,
        ).stdout
        or "[]"
    )
    if head_sha and head_sha in existing:
        note(f"PR #{args.pr} already has a {REVIEWER_LOGIN} review for {head_sha[:7]}; skipping")
        return 0

    workdir = Path(tempfile.mkdtemp(prefix="luna-review-"))
    diff_path = workdir / "pr.diff"
    diff_path.write_text(diff)
    standard_path = repo_root / STANDARD
    if not standard_path.exists():
        fail(f"review standard not found at {standard_path}")

    brief_path = workdir / "brief.md"
    brief_path.write_text(
        BRIEF.format(
            pr=args.pr,
            repo=args.repo,
            title=meta.get("title", ""),
            author=author,
            head=meta.get("headRefName", ""),
            base=meta.get("baseRefName", ""),
            diff_path=diff_path,
            standard_path=standard_path,
        )
    )

    note(f"dispatching {REVIEW_PROFILE} to review PR #{args.pr}")
    reviewed = subprocess.run(
        [
            "hermes",
            "-p",
            REVIEW_PROFILE,
            "chat",
            "--in",
            str(repo_root),
            "--oneshot",
            "-Q",
            "--query-file",
            str(brief_path),
        ],
        capture_output=True,
        text=True,
    )
    body = (reviewed.stdout or "").strip()
    if reviewed.returncode != 0 or not body:
        detail = (reviewed.stderr or "").strip()[-500:]
        fail(f"the reviewer did not produce a review (exit {reviewed.returncode}): {detail}")

    verdict_match = re.search(r"VERDICT:\s*(PASS|FAIL)", body, re.IGNORECASE)
    verdict = verdict_match.group(1).upper() if verdict_match else "NONE"
    if verdict == "NONE":
        note("the review contains no parsable VERDICT line - treated as no verdict")

    if args.dry_run:
        print("--- DRY RUN: nothing posted ---")
        print(f"VERDICT: {verdict}")
        print(body)
        return 0

    if args.approve:
        if verdict != "PASS":
            fail(
                f"--approve was requested but the verdict is {verdict}; refusing to approve"
            )
        gh(
            ["pr", "review", str(args.pr), "--repo", args.repo, "--approve", "--body-file", "-"],
            token,
            stdin=body,
        )
        note(f"approved PR #{args.pr} as {REVIEWER_LOGIN}")
        return 0

    gh(
        ["pr", "review", str(args.pr), "--repo", args.repo, "--comment", "--body-file", "-"],
        token,
        stdin=body,
    )
    note(f"commented on PR #{args.pr} as {REVIEWER_LOGIN} (verdict: {verdict})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
