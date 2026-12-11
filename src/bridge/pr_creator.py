#!/usr/bin/env python3
"""
pr_creator.py — Create a GitHub PR from a completed task result.

Flow:
  1. Derive branch name from issue number + title slug
  2. Create branch from default branch's HEAD (or reuse if exists)
  3. Commit the response to the branch via GitHub API (no local checkout)
  4. Open a PR using gh CLI

Usage:
    from src.bridge.pr_creator import create_pr_for_issue
    pr_url = create_pr_for_issue(issue, task_result, repo="owner/repo")
"""

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import quote

API_BASE = "https://api.github.com"


def _slugify(title: str, max_len: int = 40) -> str:
    """Convert a title into a URL-friendly branch slug."""
    slug = title.lower()
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    slug = slug.strip("-")
    return slug[:max_len].rstrip("-")


def branch_name(issue_number: int, title: str) -> str:
    """Generate a consistent branch name for an issue."""
    slug = _slugify(title)
    return f"school/issue-{issue_number}-{slug}"


def _gh(args: list[str], timeout: int = 30, input_data: Optional[str] = None) -> Optional[str]:
    """Run `gh` and return stdout, or None on failure."""
    try:
        result = subprocess.run(
            ["gh"] + args,
            capture_output=True, timeout=timeout, check=False, text=True,
            input=input_data,
        )
    except FileNotFoundError:
        sys.stderr.write("[pr_creator] gh CLI not found in PATH\n")
        return None
    except subprocess.TimeoutExpired:
        sys.stderr.write("[pr_creator] gh command timed out\n")
        return None

    if result.returncode != 0:
        err = result.stderr.strip()[:300]
        sys.stderr.write(f"[pr_creator] gh error (rc={result.returncode}): {err}\n")
        return None
    return result.stdout


def _gh_api(method: str, path: str, body=None, accept: str = "application/vnd.github+json") -> Optional[dict]:
    """Make a GitHub API call via `gh api`. Returns parsed JSON or None."""
    cmd = ["api", path, f"--method={method}"]
    input_data = None
    if body is not None:
        # Use stdin for body to avoid shell escaping issues
        input_data = json.dumps(body)
        cmd += ["--input", "-"]
    cmd += ["--header", f"Accept: {accept}"]
    out = _gh(cmd, input_data=input_data)
    if out is None:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


def _resolve_base_branch(repo: str) -> str:
    """Return the default branch name for *repo* (falls back to 'main')."""
    out = _gh(["repo", "view", repo, "--json", "defaultBranchRef"])
    if out is None:
        return "main"
    try:
        return json.loads(out).get("defaultBranchRef", {}).get("name", "main")
    except (json.JSONDecodeError, KeyError):
        return "main"


def _resolve_base_sha(repo: str, base_branch: str) -> str:
    """Return the HEAD SHA of *base_branch* in *repo*."""
    out = _gh(
        ["api", f"repos/{repo}/git/refs/heads/{base_branch}", "--jq", ".object.sha"]
    )
    return out.strip() if out else "HEAD"


def _create_or_reuse_branch(repo: str, branch: str, base_sha: str) -> bool:
    """Create *branch* at *base_sha*, or reuse if it already exists."""
    # Check if branch already exists
    existing = _gh_api("GET", f"repos/{repo}/git/refs/heads/{branch}")
    if existing is not None:
        sys.stderr.write(
            f"[pr_creator] branch '{branch}' already exists — will update ref\n"
        )
        # Update existing branch to new SHA
        return _updateRef(repo, branch, base_sha)
    
    # Create new branch
    result = _gh_api(
        "POST",
        f"repos/{repo}/git/refs",
        {
            "ref": f"refs/heads/{branch}",
            "sha": base_sha,
        },
    )
    if result is not None:
        return True  # freshly created
    
    # Check if branch was created by concurrent process
    existing = _gh_api("GET", f"repos/{repo}/git/refs/heads/{branch}")
    if existing is not None:
        sys.stderr.write(
            f"[pr_creator] branch '{branch}' appeared concurrently — reusing\n"
        )
        return _updateRef(repo, branch, base_sha)
    
    sys.stderr.write(f"[pr_creator] failed to create branch '{branch}'\n")
    return False


# ── Tree/commit construction ─────────────────────────────────────────────────


def _parse_response(response_text: str):
    """If the response is a fenced code block with a ``# <path>`` comment,
    return (path, content). Otherwise return None.

    Recognizes::

        ```python
        # hello.txt
        Hello World
        ```
    →::

        ("hello.txt", "Hello World\n")
    """
    m = re.match(
        r"^```\s*(\w*)\s*\n(#\s*([^\s`].*?))\n(.*?)\n```\s*$",
        response_text,
        re.DOTALL,
    )
    if not m:
        return None
    filename = m.group(3).strip()
    if "/" in filename or ".." in filename or filename.startswith("-"):
        return None
    return (filename, m.group(4).strip() + "\n")


def _blobSha(repo: str, content: str, encoding: str = "utf-8") -> Optional[str]:
    """Create a blob in *repo* and return its SHA, or None on failure."""
    result = _gh_api(
        "POST",
        f"repos/{repo}/git/blobs",
        {
            "content": content,
            "encoding": encoding,
        },
    )
    return result.get("sha") if result else None


def _inner_loop_artifact_blob(repo: str, target_path: str, local_file: Path) -> Optional[str]:
    """Create a blob for a generated inner-loop artifact, or None if unreadable.

    Artifacts are text (source.json, pr-writeup.md/.html); a file that cannot
    be read (missing, or not valid text under the given encoding) is treated
    like an infra fault — the caller skips the entry rather than aborting the
    whole PR.
    """
    try:
        content = local_file.read_text(encoding="utf-8")
    except OSError as exc:
        sys.stderr.write(
            f"[pr_creator] cannot read inner-loop artifact {target_path}: {exc}\n"
        )
        return None
    return _blobSha(repo, content, encoding="utf-8")


def _treeSha(repo: str, base_tree: str, entries: list[dict]) -> Optional[str]:
    """Create a tree in *repo* with *entries* appended to *base_tree*.

    Each entry: {"path": "...", "mode": "100644", "type": "blob", "sha": "..."}
    Returns the new tree SHA, or None.
    """
    result = _gh_api(
        "POST",
        f"repos/{repo}/git/trees",
        {
            "base_tree": base_tree,
            "tree": entries,
        },
    )
    return result.get("sha") if result else None


def _commitSha(
    repo: str, message: str, tree_sha: str, parent_sha: str
) -> Optional[str]:
    """Create a commit in *repo* and return its SHA, or None."""
    result = _gh_api(
        "POST",
        f"repos/{repo}/git/commits",
        {
            "message": message,
            "tree": tree_sha,
            "parents": [parent_sha],
        },
    )
    return result.get("sha") if result else None


def _updateRef(repo: str, branch: str, sha: str) -> bool:
    """Move ``refs/heads/{branch}`` to *sha*. Returns True on success."""
    result = _gh_api(
        "PATCH",
        f"repos/{repo}/git/refs/heads/{branch}",
        {"sha": sha, "force": True},
    )
    return result is not None


# ── PR creation ──────────────────────────────────────────────────────────────


def build_pr_body(
    issue: dict,
    response_text: str,
    agent: str,
    review_evidence: Optional[dict] = None,
    verify_result: Optional[dict] = None,
    entire_review: Optional[dict] = None,
    combined_score: float = 0.0,
    artifact_path: Optional[str] = None,
    crew_used: bool = False,
    patch_path: Optional[str] = None,
    source_json_path: Optional[str] = None,
) -> str:
    """Render the PR body carrying the full acceptance evidence chain (B3).

    Extracted from ``create_pr_for_issue`` so the rendering is directly
    testable: the caller short-circuits on ``dry_run`` before the body is ever
    built, which made the body untestable through the public entry point.

    Two evidence lines matter beyond the raw judge verdicts:

    ACCEPTANCE STATUS — "CTO PASS / COO PASS" is NOT the verdict. Live run
    32319064467 produced ``CTO=PASS (79), COO=PASS (82) -> REJECTED``: a CRITICAL
    finding vetoed it (director.py:618), and since ca400aa an unparseable judge
    also blocks acceptance while still reporting ``verdict=PASS``. A reader
    seeing two PASSes would conclude the opposite of what happened, so the
    verdict has to be stated rather than inferred.

    ARTIFACT PATH — the crew path's entire output is a ``report.md`` whose
    branch/commit/base identity must match the status detail
    (crew_dispatch.py:860-910). Surfacing the path is what lets a human check
    that handshake without leaving GitHub. Omitted entirely on the direct path
    rather than rendered empty, so the PR never advertises an artifact it has no.
    """
    num = issue["issue_number"]
    title = issue.get("title", "")

    cto_verdict = "n/a"
    coo_verdict = "n/a"
    score = combined_score
    accepted: Optional[bool] = None
    if review_evidence:
        cto_verdict = review_evidence.get("cto_verdict", "n/a") or "n/a"
        coo_verdict = review_evidence.get("coo_verdict", "n/a") or "n/a"
        score = review_evidence.get("combined_score", combined_score)
        if "accepted" in review_evidence:
            accepted = bool(review_evidence["accepted"])

    if verify_result:
        v_verdict = verify_result.get("verdict", "n/a") or "n/a"
        v_ran = verify_result.get("ran", 0)
        verify_md = f"{v_verdict} ({v_ran} command(s))"
    else:
        verify_md = "not run"

    # Per-command verification effort. This is EVIDENCE, so it must not
    # overstate: a command with no marker reads "no marker", never a pass, and
    # no row is ever synthesised for a command that did not run. Rendered only
    # when the gate actually recorded per-command results — an empty/absent
    # list emits NOTHING (no empty table).
    verify_table = ""
    if verify_result:
        raw_results = verify_result.get("results") or []
        if isinstance(raw_results, list) and raw_results:
            rows_md = []
            for idx, entry in enumerate(raw_results, start=1):
                if not isinstance(entry, dict):
                    continue
                name = entry.get("name") or entry.get("cmd") or ""
                name = str(name).replace("|", "\\|")
                if len(name) > 60:
                    name = name[:59] + "…"
                exit_code = entry.get("exit")
                exit_md = str(exit_code) if isinstance(exit_code, int) else "—"
                duration = entry.get("duration_s")
                try:
                    duration_md = f"{float(duration):.2f}s" if duration is not None else "—"
                except (TypeError, ValueError):
                    duration_md = "—"
                status = entry.get("status")
                if status == "pass":
                    result_md = "✅ pass"
                elif status == "fail":
                    result_md = "❌ fail"
                elif status == "no_marker":
                    result_md = "⚠️ no marker"
                else:
                    result_md = "⚠️ unknown"
                rows_md.append(
                    f"| {idx} | `{name}` | {exit_md} | {duration_md} | {result_md} |"
                )
            if rows_md:
                verify_table = (
                    "\n### Verification effort (per command)\n\n"
                    "| # | check | exit | time | result |\n"
                    "|---|---|---|---|---|\n"
                    + "\n".join(rows_md) + "\n\n"
                )

    if entire_review:
        e_status = entire_review.get("status", "n/a") or "n/a"
        raw_findings = entire_review.get("findings") or []
        # `findings` arrives either as a list of dicts or already counted.
        if isinstance(raw_findings, int):
            e_findings: list = []
            e_count = raw_findings
        else:
            e_findings = list(raw_findings)
            e_count = len(e_findings)
        if e_count:
            blocking = [
                f for f in e_findings
                if isinstance(f, dict) and f.get("severity") in ("CRITICAL", "HIGH")
            ]
            if blocking:
                blocking_md = "\n".join(
                    f"- **{f['severity']}**: `{f.get('file')}:{f.get('line')}` — "
                    f"{f.get('message', '')[:150]}"
                    for f in blocking
                )
                entire_md = (
                    f"{e_status} ({e_count} finding(s))\n"
                    f"### Blocking findings\n{blocking_md}"
                )
            else:
                entire_md = f"{e_status} ({e_count} finding(s), none blocking)"
        else:
            entire_md = f"{e_status} (no findings)"
    else:
        entire_md = "not run"

    if accepted is True:
        acceptance_md = "**ACCEPTED** — both judges passed and no veto fired"
    elif accepted is False:
        acceptance_md = (
            "**REJECTED** — see findings below; note that a CRITICAL finding or "
            "an unparseable judge vetoes acceptance even when both verdicts read PASS"
        )
    else:
        acceptance_md = "not recorded"

    # An inconclusive review must be visible to whoever decides to merge. When
    # _run_adversarial_review crashes it fails closed (review_failed=True) and
    # omits its score, so the review component silently falls back to the
    # execution score — the number looks earned when the check never ran.
    if review_evidence and review_evidence.get("review_failed"):
        acceptance_md += (
            "\n  - ⚠️ **The adversarial review DID NOT RUN** "
            f"(`{str(review_evidence.get('error', 'unknown'))[:160]}`). "
            "Its score contribution fell back to the execution score. "
            "Treat this as UNREVIEWED, not approved."
        )

    # ---------------------------------------------------------------
    # Assembly — PR body template (docs/templates/pr-body-template.md):
    # lean core + collapsible evidence. The non-expert triager sees the
    # Summary, Related Issues & Bead, and (crew path) a one-line note; the
    # domain expert opens the <details> blocks for the raw task output,
    # the acceptance evidence, the crew record, and the source chain.
    # Every evidence line below is preserved verbatim from the pre-template
    # renderer — only its grouping/placement changes.
    # ---------------------------------------------------------------
    path_label = "crew" if crew_used else "direct"

    # Read the REVIEW sidecar once: bead id feeds "Related Issues & Bead",
    # and the full chain feeds the collapsible source-chain block. Absent or
    # bead-less source -> neither section renders (fail-open, never fabricate).
    source = {}
    if source_json_path:
        try:
            source = json.loads(Path(source_json_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            source = {}
    if not isinstance(source, dict):
        source = {}
    bead_id = source.get("bead") if source.get("bead") else None

    body = (
        f"## Summary\n\n"
        f"_Automated PR for #{num}: {title} — agent: {agent}_\n\n"
        f"This PR implements issue #{num} ({title}).\n"
        f"- **Domain:** {issue.get('domain', '_default')}"
        f" ({issue.get('difficulty', 'medium')})\n"
        f"- **Path:** {path_label}\n"
        f"- **Acceptance:** {acceptance_md}\n"
    )

    body += "\n## Related Issues & Bead\n\n"
    body += f"- Closes #{num}\n"
    if bead_id:
        body += f"- Bead `{bead_id}`\n"

    # Acceptance evidence — collapsed for the non-expert; the modern template
    # keeps the verdict + review line reachable, not the raw output.
    body += (
        "\n<details>\n"
        "<summary><b>Acceptance evidence</b></summary>\n\n"
        # Label the score as QUALITY, not a gate. ReviewResult.score is 100 minus
        # difficulty-weighted findings penalties (adversarial_reviewer.py:102-117)
        # while the verdict is FAIL iff a CRITICAL/HIGH finding exists — so a high
        # score can sit beside a FAIL verdict and be arithmetically correct.
        # Live #341 logged `cto=FAIL coo=FAIL combined=82.0`; unlabelled, a reader
        # draws the opposite conclusion from the verdict.
        f"- **Review:** CTO `{cto_verdict}` / COO `{coo_verdict}` — "
        f"quality {score:.0f}/100 _(quality only; the verdict is the gate)_\n"
        f"- **Verify gate:** {verify_md}\n"
        f"{verify_table}"
        f"- **Pre-merge check (Entire):** {entire_md}\n"
        "\n</details>\n"
    )

    # Crew record — forensics for the domain expert. Only on the crew path;
    # a direct-path PR must not advertise an artifact or a crew patch.
    if crew_used:
        crew_lines = []
        # Only on the crew path: a direct-path PR must not advertise an artifact.
        if artifact_path:
            crew_lines.append(f"- **Artifact:** `{artifact_path}`")
        # A cited commit that does not resolve is worse than no commit at all,
        # because a reader trusts the hash. crew_dispatch probes reachability
        # BEFORE teardown and records a tri-state; surface False loudly and None
        # honestly (adversarial_reviewer.py:102-117).
        reachable = (review_evidence or {}).get("commit_reachable")
        if reachable is False:
            crew_lines.append(
                "- ⚠️ **The crew's commit does NOT resolve.** Its branch lived in "
                "a disposable worktree that has been torn down, so the cited SHA "
                "is orphaned and the content of this PR was NOT taken from it. "
                "Do not treat the commit as evidence."
            )
        elif reachable is None:
            crew_lines.append(
                "- **Commit reachability:** not determined (the probe could not "
                "run) — treat the cited SHA as unverified."
            )
        # The crew's actual diff, captured before teardown (bead school-core-3um).
        # The commit cannot survive its disposable clone, so this patch is the
        # only durable record of what the crew really changed — and it is NOT
        # what this PR's content was built from. Say both plainly.
        # Prefer the dedicated `patch_path` argument (B8 Phase 2: the bridge
        # forwards it from CrewResult); fall back to the legacy review_evidence
        # key so direct renderer callers keep working.
        patch_path = patch_path or (review_evidence or {}).get("patch_path")
        if patch_path:
            crew_lines.append(
                f"- **Crew diff (captured):** `{patch_path}` — the real change "
                "the crew made, preserved as a patch because its commit does not "
                "survive worktree teardown."
            )
        elif reachable is False:
            crew_lines.append(
                "- ⚠️ **No crew diff was captured** — the crew's work is not "
                "preserved anywhere. Treat this PR as carrying no crew output."
            )
        if crew_lines:
            body += (
                "\n<details>\n"
                "<summary><b>Crew record</b>"
                f" <i>({path_label} path)</i></summary>\n\n"
                + "\n".join(crew_lines) + "\n\n</details>\n"
            )

    # Raw task output — noisy, collapsed.
    body += (
        "\n<details>\n"
        "<summary><b>Task Output</b></summary>\n\n"
        f"```python\n{response_text[:800]}\n```\n"
        + ("..." if len(response_text) > 800 else "") + "\n"
        "\n</details>\n"
    )

    # Source chain: read the REVIEW sidecar and surface the verified artifact
    # chain so a reviewer can trace the PR back to the ticket and every prior
    # inner-loop artifact without leaving GitHub.
    if bead_id:
        lines = [
            f"- **bead:** `{source.get('bead', '')}`",
            f"- **spec:** {source.get('spec', '')}",
            f"- **decisions:** {', '.join(source.get('decisions', []) or [])}",
            "**artifacts:**",
        ]
        for art in source.get("artifacts", []) or []:
            lines.append(f"  - `{art}`")
        lines.append(f"**acceptance:** {source.get('spec_acceptance', '')}")
        body += "\n### Source chain\n\n" + "\n".join(lines) + "\n"

    # Checklist — collapsed, auto-filled from facts already rendered above.
    body += (
        "\n<details>\n"
        "<summary><b>Checklist</b></summary>\n\n"
        f"- [ ] Bead ID present: {('yes' if bead_id else 'no')}\n"
        f"- [ ] Acceptance recorded: {('yes' if acceptance_md != 'not recorded' else 'no')}\n"
        f"- [ ] Verified: {verify_md}\n"
        "\n</details>\n"
    )

    return body


def create_pr_for_issue(
    issue: dict,
    task_result: dict,
    repo: str,
    review_evidence: Optional[dict] = None,
    verify_result: Optional[dict] = None,
    entire_review: Optional[dict] = None,
    combined_score: float = 0.0,
    work_dir: Optional[str] = None,
    artifact_path: Optional[str] = None,
    crew_used: bool = False,
    patch_path: Optional[str] = None,
    source_json_path: Optional[str] = None,
    inner_loop_artifacts: Optional[dict] = None,
    dry_run: bool = False,
) -> Optional[str]:
    """Create a PR from a completed task result.

    Args:
        issue: Issue dict from github_fetcher (keys: issue_number, title,
            domain, etc.).
        task_result: Result dict from director.run_task (keys: response,
            agent, etc.).
        repo: Repository in owner/repo format.
        review_evidence: Adversarial review dict (cto_verdict, coo_verdict,
            combined_score, findings, etc.). When present, the PR body
            carries the full acceptance evidence chain.
        verify_result: Verify-gate result dict (verdict, ran, exit, etc.).
        entire_review: Entire CLI review dict (status, findings, etc.).
        combined_score: Combined score from the review (used when
            review_evidence is absent).
        work_dir: Ignored (kept for backward compat).
        inner_loop_artifacts: Optional mapping of repo-relative target
            path (e.g. "docs/source.json") to an absolute local file path
            whose bytes should be committed into the PR branch. The
            generated source.json / pr-writeup.* artifacts arrive this way
            so they appear in the PR diff (M4). Entries whose file is
            missing are skipped; a blob that cannot be created is skipped.
        dry_run: If True, log actions without executing.

    Returns:
        PR URL string if successful, None otherwise.
    """
    num = issue["issue_number"]
    title = issue["title"]
    branch = branch_name(num, title)
    response_text = task_result.get("response", "")
    agent = task_result.get("agent", "unknown")

    if not response_text:
        sys.stderr.write(f"[pr_creator] No response text for issue #{num}\n")
        return None

    # Fail-closed publication guard. This function is the PR-creation boundary
    # and already holds the full evidence chain, so a rejected review must not
    # produce a PR URL *here* either. The bridge gates the default sync path at
    # issue_bridge.py:2427 (`_review.get("accepted") is False` → continue), and
    # `review_evidence` is that same dict (issue_bridge.py:3020), so this guard
    # is defence-in-depth: it makes the boundary self-defending for any DIRECT
    # caller — `create_prs_for_results` (currently dead), the module CLI
    # (pr_creator.py:720), or a future worker.
    #
    # Scope matches the bridge guard exactly — CRITICAL and HIGH both refuse
    # (issue_bridge.py:2698, conductor._persist_acceptance). MEDIUM/LOW stay
    # advisory.
    #
    # Returns None (the function's existing "no PR" value, pr_creator.py:447)
    # rather than raising, so callers that already handle None keep working.
    _rejected = False
    _why = ""
    # Fail-closed publication guard. The boundary already holds the full
    # evidence chain, so insufficient or unrecorded evidence must not produce
    # a PR URL here either. Defence-in-depth for any DIRECT caller
    # (`create_prs_for_results`, the module CLI, a future worker).
    #
    # (a) Review-shaped evidence must record acceptance. A review carrying
    #     verdicts/scores/findings but no `accepted=True` is "acceptance not
    #     recorded" (the phantom-PR gap) -> refuse. Absent evidence (None) is
    #     the legacy direct/CLI path, left to the candidate spine.
    # (b) A verify-gate result, when present, must have actually run and
    #     passed; skipped/unavailable refuses (issue #139).
    # (c) CRITICAL/HIGH entire findings still veto (unchanged).
    if review_evidence and (
        "accepted" in review_evidence
        or "cto_verdict" in review_evidence
        or "coo_verdict" in review_evidence
        or "combined_score" in review_evidence
        or "findings" in review_evidence
    ):
        if review_evidence.get("accepted") is not True:
            _rejected = True
            _why = (
                "review rejected (accepted=False)"
                if review_evidence.get("accepted") is False
                else "acceptance not recorded (no accepted=True)"
            )
    if not _rejected and verify_result and (
        verify_result.get("skipped") is True
        or verify_result.get("passed") is not True
    ):
        _rejected = True
        _why = "verification skipped or not passed"
    if not _rejected:
        _e_findings = (entire_review or {}).get("findings") or []
        if isinstance(_e_findings, list):
            for _f in _e_findings:
                if (
                    isinstance(_f, dict)
                    and str(_f.get("severity", "")).upper() in ("CRITICAL", "HIGH")
                ):
                    # The bridge's entire veto rewrites findings with a
                    # `citation` key; raw sensor findings carry file/line.
                    _cite = _f.get("citation") or "{}:{}".format(
                        _f.get("file", "?"), _f.get("line", "?")
                    )
                    _rejected = True
                    _why = "critical entire finding: {}".format(_cite)
                    break
    if _rejected:
        sys.stderr.write(
            f"[pr_creator] #{num}: refusing to open a PR — {_why}\n"
        )
        return None

    if dry_run:
        print(f"[pr_creator] DRY RUN: Would create branch '{branch}' from repo '{repo}'")
        print(f"[pr_creator] DRY RUN: Would write {len(response_text)} chars of output")
        print(f"[pr_creator] DRY RUN: Would PR '{title}'")
        return f"https://github.com/{repo}/pull/0"

    # Preflight 1/2 — the intake issue must resolve to an open issue. Fail-closed:
    # a missing/closed/deleted issue is a phantom and must not publish. (The
    # endpoint is issues/{num}, so the returned issue is the intake issue by
    # construction; we require it to resolve open.)
    issue_json = _gh_api("GET", f"repos/{repo}/issues/{num}")
    if not isinstance(issue_json, dict) or issue_json.get("state") != "open":
        sys.stderr.write(
            f"[pr_creator] #{num}: intake issue does not resolve (missing/closed) — refusing to publish\n"
        )
        return None

    # Preflight 2/2 — one open PR per issue: reuse an existing open PR for this
    # branch rather than opening a duplicate (the 57-PR duplicate loop). Fail-closed:
    # if the duplicate check cannot be completed, refuse rather than risk a second PR.
    owner = repo.split("/", 1)[0]
    open_prs = _gh_api(
        "GET",
        f"repos/{repo}/pulls?head={owner}:{quote(branch, safe='')}&state=open",
    )
    if open_prs is None:
        sys.stderr.write(
            f"[pr_creator] #{num}: could not verify no-existing-PR — refusing to publish\n"
        )
        return None
    if isinstance(open_prs, list) and open_prs:
        _existing = open_prs[0].get("html_url") if isinstance(open_prs[0], dict) else None
        if _existing:
            sys.stderr.write(f"[pr_creator] #{num}: reusing existing open PR {_existing}\n")
            return _existing

    # 1. Resolve base branch + SHA, create (or reuse) the branch.
    base_branch = _resolve_base_branch(repo)
    base_sha = _resolve_base_sha(repo, base_branch)
    if not _create_or_reuse_branch(repo, branch, base_sha):
        return None

    # 2. Build the commit: blob → tree → commit → update ref.
    #    Get the branch's current tree so we append rather than replace.
    branch_ref = _gh_api(
        "GET", f"repos/{repo}/git/refs/heads/{branch}"
    )
    if branch_ref is None:
        sys.stderr.write(
            f"[pr_creator] cannot read branch '{branch}' ref — aborting\n"
        )
        return None
    branch_sha = branch_ref.get("object", {}).get("sha")
    if not branch_sha:
        sys.stderr.write(
            f"[pr_creator] branch '{branch}' has no SHA — aborting\n"
        )
        return None

    # Fetch the tree for the current branch head.
    branch_tree = _gh_api(
        "GET", f"repos/{repo}/git/trees/{branch_sha}"
    )
    base_tree = branch_tree.get("sha") if branch_tree else base_sha

    # Decide what to commit.
    named = _parse_response(response_text)
    if named is not None:
        path, content = named
        entries = [{"path": path, "mode": "100644", "type": "blob", "sha": _blobSha(repo, content)}]
        message = f"school: add {path} for #{num}"
        sys.stderr.write(f"[pr_creator] committing {path} to branch '{branch}'\n")
    else:
        # Artifact-dir mode: write to school-output/<domain>/<num>/output.md
        # The LLM response is arbitrary prose/code — not necessarily valid Python —
        # so .md is the correct extension.  Strip outer markdown fences if present.
        domain = issue.get("domain", "_default")
        path = f"school-output/{domain}/{num}/output.md"
        content = re.sub(r"^```[a-zA-Z0-9_-]*\n", "", response_text.strip())
        content = re.sub(r"\n```$", "", content)
        entries = [{"path": path, "mode": "100644", "type": "blob", "sha": _blobSha(repo, content)}]
        message = f"school: task output for #{num} ({domain})"
        sys.stderr.write(f"[pr_creator] committing {path} to branch '{branch}'\n")

    # B8 Phase 2 — MIDDLE option. When the crew was used, its real diff was
    # captured to a .patch file before worktree teardown (capture_crew_patch in
    # crew_dispatch.py:572). Ship that patch as a *blob in the tree* so it is
    # reviewable on GitHub without applying it to the codebase. The captured
    # patch uses `git diff --binary`, so it can carry binary hunks; we commit
    # it verbatim and never interpret it, preserving that. The PR body's
    # disclaimer (build_pr_body, ~line 355) already states this patch is NOT
    # what the PR content was built from, so no body edit is needed. If the
    # file cannot be read (or is empty), we proceed without it rather than
    # failing the whole PR — the body still names the path when it is known.
    if crew_used and patch_path:
        patch_file = Path(patch_path)
        try:
            patch_bytes = patch_file.read_bytes()
        except OSError as exc:
            sys.stderr.write(
                f"[pr_creator] cannot read crew patch '{patch_path}': {exc} "
                f"— committing without it\n"
            )
            patch_bytes = b""
        if patch_bytes:
            # git diff --binary encodes binary hunks as ASCII base85, so the
            # patch text is valid UTF-8 and decodes losslessly here.
            blob_sha = _blobSha(repo, patch_bytes.decode("utf-8", "replace"))
            if not blob_sha:
                # Same infra-fault class as a normal blob POST returning no SHA.
                sys.stderr.write(
                    "[pr_creator] crew patch blob creation failed — aborting\n"
                )
                return None
            patch_repo_path = f"school-output/{issue.get('domain', '_default')}/{num}/changes.patch"
            entries.append({
                "path": patch_repo_path,
                "mode": "100644",
                "type": "blob",
                "sha": blob_sha,
            })
            message = f"{message} (with captured crew diff)"
            sys.stderr.write(
                f"[pr_creator] committing crew patch {patch_repo_path} "
                f"to branch '{branch}'\n"
            )

    # M4: commit the generated inner-loop artifacts (source.json, pr-writeup
    # .md/.html) into the PR branch so they appear in the PR diff. Each entry
    # maps a repo-relative target path to a local absolute file. Missing local
    # files are skipped (generation is fail-open by design); a blob that
    # cannot be created is skipped like every other infra fault here.
    if inner_loop_artifacts:
        for target_path, local_file in sorted(inner_loop_artifacts.items()):
            blob_sha = _inner_loop_artifact_blob(repo, target_path, Path(local_file))
            if blob_sha is None:
                sys.stderr.write(
                    f"[pr_creator] skipping inner-loop artifact {target_path} "
                    f"(missing local file or blob creation failed)\n"
                )
                continue
            entries.append({
                "path": target_path,
                "mode": "100644",
                "type": "blob",
                "sha": blob_sha,
            })
            sys.stderr.write(
                f"[pr_creator] committing inner-loop artifact {target_path} "
                f"to branch '{branch}'\n"
            )

    # Filter out any entries where blob creation failed (an infra fault: the
    # GitHub blob POST returned no SHA). If none survive, there is nothing to
    # commit and we must abort — but this is a distinct fault from the
    # empty-change case handled below.
    entries = [e for e in entries if e["sha"]]
    if not entries:
        sys.stderr.write("[pr_creator] blob creation failed — aborting\n")
        return None

    # Diff-emptiness guard: the blob(s) were created, yet every entry is
    # byte-for-byte identical to what is already in the base tree. The
    # resulting commit would change nothing — a no-op PR that looks merged but
    # fixes nothing. This is a DIFFERENT fault from blob creation failing:
    # here the content exists, it just matches the base, so we must catch it
    # on its own terms rather than letting it masquerade as a real change.
    # Fail OPEN when we cannot trust the base tree (unreadable or truncated):
    # if we cannot prove the change is empty, we let it through.
    base_obj = branch_tree if isinstance(branch_tree, dict) else {}
    base_entries = (
        {e["path"]: (e.get("mode"), e.get("type"), e.get("sha"))
         for e in base_obj.get("tree", [])}
        if not base_obj.get("truncated")
        else {}
    )
    if entries and all(
        base_entries.get(e["path"]) == (e.get("mode"), e.get("type"), e["sha"])
        for e in entries
    ):
        sys.stderr.write(
            "[pr_creator] resulting commit would change nothing — every entry "
            "matches the base tree; aborting\n"
        )
        return None

    tree_sha = _treeSha(repo, base_tree, entries)
    if not tree_sha:
        sys.stderr.write("[pr_creator] tree creation failed — aborting\n")
        return None

    commit_sha = _commitSha(repo, message, tree_sha, branch_sha)
    if not commit_sha:
        sys.stderr.write("[pr_creator] commit creation failed — aborting\n")
        return None

    if not _updateRef(repo, branch, commit_sha):
        sys.stderr.write("[pr_creator] ref update failed — aborting\n")
        return None

    # 3. Build PR body — carry the full acceptance evidence chain so a human
    #    reviewing the PR can see WHY the school accepted this, not just that
    #    it did. Without this, the PR is an evidence-free artifact.
    pr_body = build_pr_body(
        issue=issue,
        response_text=response_text,
        agent=agent,
        review_evidence=review_evidence,
        verify_result=verify_result,
        entire_review=entire_review,
        combined_score=combined_score,
        artifact_path=artifact_path,
        crew_used=crew_used,
        patch_path=patch_path,
        source_json_path=source_json_path,
    )

    # 4. Open PR.
    title_full = f"[School] {title[:70]}"
    pr_result = _gh(
        [
            "pr", "create",
            "--repo", repo,
            "--base", base_branch,
            "--head", branch,
            "--title", title_full,
            "--body", pr_body,
            "--label", "school-automated",
        ]
    )

    if pr_result is None:
        sys.stderr.write(f"[pr_creator] Failed to create PR for #{num}\n")
        return None

    pr_url = pr_result.strip()
    print(f"[pr_creator] PR created: {pr_url}")
    return pr_url


def create_prs_for_results(
    results: list[dict],
    repo: str,
    work_dir: Optional[str] = None,
    dry_run: bool = False,
) -> list[dict]:
    """Create PRs for multiple successful task results."""
    prs = []
    for result in results:
        if result.get("status") != "success":
            continue
        issue = {
            "issue_number": result["issue_number"],
            "title": result.get("title", f"Issue #{result['issue_number']}"),
            "domain": result.get("domain", "_default"),
            "difficulty": result.get("difficulty", "medium"),
        }
        pr_url = create_pr_for_issue(issue, result, repo, dry_run=dry_run)
        if pr_url:
            prs.append({"issue_number": result["issue_number"], "pr_url": pr_url})
    return prs


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Create PR from task result")
    parser.add_argument("--issue-number", type=int, required=True, help="Issue number")
    parser.add_argument("--title", required=True, help="Issue title")
    parser.add_argument("--domain", default="_default", help="Task domain")
    parser.add_argument("--difficulty", default="medium", help="Task difficulty")
    parser.add_argument("--response", help="Task response text (or pipe stdin)")
    parser.add_argument("--agent", default="unknown", help="Agent name")
    parser.add_argument("--repo", required=True, help="Repository (owner/repo)")
    parser.add_argument("--dry-run", action="store_true", help="Log actions without executing")
    args = parser.parse_args()

    response = args.response
    if not response and not sys.stdin.isatty():
        response = sys.stdin.read().strip()
    if not response:
        parser.error("--response or piped input required")

    issue = {
        "issue_number": args.issue_number,
        "title": args.title,
        "domain": args.domain,
        "difficulty": args.difficulty,
    }
    task_result = {"response": response, "agent": args.agent}

    url = create_pr_for_issue(issue, task_result, args.repo, dry_run=args.dry_run)
    if url:
        print(json.dumps({"pr_url": url}))
    else:
        sys.exit(1)
