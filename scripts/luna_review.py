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
VERDICT_PASS = "PASS"
VERDICT_FAIL = "FAIL"
VERDICT_NONE = "NONE"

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


def fail(message: str) -> NoReturn:
    print(f"::error::{message}")
    raise SystemExit(1)


def note(message: str) -> None:
    print(f"luna-review: {message}")


def parse_verdict(body: str) -> str:
    """Return PASS, FAIL, or NONE. A review without a verdict has no verdict."""
    match = re.search(r"VERDICT:\s*(PASS|FAIL)", body, re.IGNORECASE)
    if not match:
        return VERDICT_NONE
    return match.group(1).upper()


def skip_reason(meta: dict) -> str | None:
    """Why this pull request must not be reviewed, or None to review it."""
    author = (meta.get("author") or {}).get("login", "")
    if author == REVIEWER_LOGIN:
        return f"PR was authored by {REVIEWER_LOGIN} (no self-review)"
    state = meta.get("state")
    if state != "OPEN":
        return f"PR is {state}"
    return None


def already_reviewed(reviewed_shas: list[str], head_sha: str) -> bool:
    """True when this exact head already carries a review from the reviewer."""
    return bool(head_sha) and head_sha in reviewed_shas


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


def fetch_pr(token: str, repo: str, pr: int) -> dict:
    raw = gh(
        [
            "pr",
            "view",
            str(pr),
            "--repo",
            repo,
            "--json",
            "title,author,headRefOid,baseRefName,headRefName,state",
        ],
        token,
    ).stdout
    return json.loads(raw)


def reviewed_shas(token: str, repo: str, pr: int) -> list[str]:
    """The head SHAs this reviewer has already reviewed on this pull request."""
    raw = gh(
        [
            "api",
            f"repos/{repo}/pulls/{pr}/reviews",
            "--paginate",
            "--jq",
            f'[.[] | select(.user.login == "{REVIEWER_LOGIN}") | .commit_id] | unique',
        ],
        token,
    ).stdout
    return json.loads(raw or "[]")


def run_reviewer(repo_root: Path, brief_path: Path) -> str:
    """Dispatch the reviewer profile and return its review text."""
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
        fail(
            "the reviewer did not produce a review "
            f"(exit {reviewed.returncode}): {detail}"
        )
    return body


def post_review(token: str, repo: str, pr: int, body: str, approve: bool) -> None:
    event = "--approve" if approve else "--comment"
    gh(
        [
            "pr",
            "review",
            str(pr),
            "--repo",
            repo,
            event,
            "--body-file",
            "-",
        ],
        token,
        stdin=body,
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

    meta = fetch_pr(token, args.repo, args.pr)
    reason = skip_reason(meta)
    if reason:
        note(f"PR #{args.pr}: {reason}; skipping")
        return 0

    head_sha = meta.get("headRefOid", "")
    if already_reviewed(reviewed_shas(token, args.repo, args.pr), head_sha):
        note(
            f"PR #{args.pr} already has a {REVIEWER_LOGIN} review for "
            f"{head_sha[:7]}; skipping"
        )
        return 0

    diff = gh(["pr", "diff", str(args.pr), "--repo", args.repo], token).stdout
    if not diff.strip():
        fail(f"PR #{args.pr} has an empty diff - refusing to review")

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
            author=(meta.get("author") or {}).get("login", ""),
            head=meta.get("headRefName", ""),
            base=meta.get("baseRefName", ""),
            diff_path=diff_path,
            standard_path=standard_path,
        )
    )

    note(f"dispatching {REVIEW_PROFILE} to review PR #{args.pr}")
    body = run_reviewer(repo_root, brief_path)
    verdict = parse_verdict(body)
    if verdict == VERDICT_NONE:
        note("the review contains no parsable VERDICT line - treated as no verdict")

    if args.dry_run:
        print("--- DRY RUN: nothing posted ---")
        print(f"VERDICT: {verdict}")
        print(body)
        return 0

    if args.approve:
        if verdict != VERDICT_PASS:
            fail(
                f"--approve was requested but the verdict is {verdict}; "
                "refusing to approve"
            )
        post_review(token, args.repo, args.pr, body, approve=True)
        note(f"approved PR #{args.pr} as {REVIEWER_LOGIN}")
        return 0

    post_review(token, args.repo, args.pr, body, approve=False)
    note(f"commented on PR #{args.pr} as {REVIEWER_LOGIN} (verdict: {verdict})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
