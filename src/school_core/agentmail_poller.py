#!/usr/bin/env python3
"""AgentMail inbound poller for school-core approval workflow.

This is a DEDICATED CRON in repo context (school-core/) with bd + bookbag authority.
It polls the AgentMail inbox for /approve /reject /fix replies to school-core
verdict notifications, then triggers the corresponding action:

  /approve  → commit code changes + push branch + merge PR (or fast-forward)
  /reject   → write rejection notes to bookbag, unblock kanban
  /fix <note> → write fix notes to bookbag, re-dispatch student-rewriter

Runs as a cronjob (every 2 minutes) with workdir=~/Documents/KnowledgeCore/school-core.

The AgentMail transport (key + inbox resolution, request helper, logging) is
shared with the notifier via agentmail_client — this poller no longer carries
its own copy of SCHOOL_INBOX / _req / _default_inbox.

Env:
    AGENTMAIL_API_KEY        (required) — user-scoped key (am_us_…)
    AGENTMAIL_SCHOOL_INBOX   (optional) — the control-plane inbox; defaults to
                              AGENTMAIL_INBOX, then the first inbox.

IMPORTANT: This poller runs AS THE PRINCIPAL session, not as a student crewmate.
It has full bd + bookbag + git authority. Student crewmates CANNOT read local
source files or perform authenticated git operations — only the principal can.

The outbound notify_verdict() sends a fresh thread per verdict. This poller
matches inbound replies to those threads by subject prefix "[school]".
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# Make the shared client importable whether run from repo root or src/.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from school_core.tools.agentmail_client import (
    configure_logging,
    req,
    resolve_dest_inbox,
)
from school_core.tools.approve_command import ApprovalCommandError, execute_approve

logger = logging.getLogger("agentmail_poller")


def list_unread_replies(inbox: str) -> list[dict]:
    """List genuine human approval replies in [school] threads.

    Correctness guards:
      * Skips threads already labelled 'processed' (idempotent re-runs).
      * Only treats a message as a command if it is from a HUMAN — i.e. the
        sender is NOT the inbox/agent itself. This prevents the poller from
        acting on its own outbound instruction footer.
      * Derives the bead from the thread's verdict notification (the
        'Bead: <id>' line) when the human's reply doesn't restate it.
    """
    try:
        res = req("GET", f"/inboxes/{inbox}/threads?limit=20")
    except Exception as e:
        logger.warning("fetch threads failed: %s", e)
        return []

    threads = res.get("threads", []) if isinstance(res, dict) else []
    replies: list[dict] = []

    for t in threads:
        labels = t.get("labels", []) or []
        if "processed" in labels:
            continue

        subject = (t.get("subject", "") or "").strip()
        if not subject.startswith("[school]"):
            continue

        tid = t.get("thread_id", "")
        if not tid:
            continue

        try:
            msgs = req("GET", f"/inboxes/{inbox}/threads/{tid}")
        except Exception:
            continue

        messages = msgs.get("messages", []) if isinstance(msgs, dict) else []
        if not messages:
            continue

        # Bead is carried by the outbound notification in this thread.
        thread_blob = "\n".join(
            (m.get("text", "") or m.get("body", "") or "") for m in messages
        )
        bead = _extract_bead_id(thread_blob) or _extract_bead_id(subject)

        human_cmd = None
        for msg in messages:
            sender = msg.get("from", "") or ""
            # Ignore our own outbound / agent messages (footer false-positive).
            if inbox in sender:
                continue
            text = msg.get("text", "") or msg.get("body", "") or ""
            cmd = _parse_approval(text)
            if cmd and not msg.get("read", False):
                human_cmd = {"msg": msg, "cmd": cmd}
                break

        if human_cmd:
            replies.append({
                "thread_id": tid,
                "subject": subject,
                "from": human_cmd["msg"].get("from", ""),
                "command": human_cmd["cmd"]["command"],
                "bead": bead,
                "note": human_cmd["cmd"]["note"],
                "timestamp": human_cmd["msg"].get("created_at", ""),
                "message_id": human_cmd["msg"].get("message_id", ""),
            })

    return replies


# Footer command-description lines from the outbound verdict card. When a
# human replies by quoting the card (standard in email clients), these lines
# appear inside the HUMAN's message and must never be parsed as commands —
# `/approve — accept this work...` is an instruction, not a vote. Keep in sync
# with school_mail.RESPONSE_FOOTER.
_FOOTER_LINES = frozenset({
    "/approve — accept this work and merge it",
    "/reject — mark it rejected",
    "/fix <note> — send it back with your note",
})

# Email clients prefix quoted lines with "> " (or variants); strip those before
# matching so a quoted card cannot leak its footer into command parsing.
_QUOTE_PREFIX_RE = re.compile(r"^[>\s]*")


def _parse_approval(text: str) -> dict | None:
    """Parse /approve /reject /fix from a HUMAN reply.

    Only matches a command on its own line (e.g. an explicit '/approve' or
    '/fix <note>'). This deliberately does NOT match:
      * the outbound instruction footer (school_mail.RESPONSE_FOOTER) that the
        system itself sends — including when a human quotes the card back,
        which prefixes those lines with '>' — those are not human commands and
        were causing the poller to act on its own messages.
      * free-text prose containing the word (commands must be the first token
        on a line and, for approve/reject, the entire line or a `/cmd ` prefix).
    """
    if not text:
        return None
    for raw_line in text.splitlines():
        s = _QUOTE_PREFIX_RE.sub("", raw_line.strip().lower())
        if not s:
            continue
        if s in _FOOTER_LINES:
            continue
        if s == "/approve" or s.startswith("/approve ") or s == "approve":
            return {"command": "approve", "note": ""}
        if s == "/reject" or s.startswith("/reject ") or s == "reject":
            return {"command": "reject", "note": ""}
        m = re.match(r"/fix\s+(.+)", s) or re.match(r"fix\s+(.+)", s)
        if m:
            return {"command": "fix", "note": m.group(1).strip()}
    return None


def _extract_bead_id(text: str) -> str:
    """Extract a bead ID from any text (subject or notification body).

    Prefers the explicit 'Bead: <id>' line the outbound verdict puts in the
    body (handles ids like 'coder-_default-993df6ff' or 'serve-wire-test'
    that the old hex-only subject regex rejected), and falls back to a
    generic '<word>-<word>-<alnum>' token.
    """
    if not text:
        return ""
    m = re.search(r"Bead:\s*([A-Za-z0-9_\-\.]+)", text)
    if m:
        return m.group(1)
    m = re.search(r"([A-Za-z0-9_\-]+-[A-Za-z0-9_\-]+-[A-Za-z0-9]{6,})", text)
    if m:
        return m.group(1)
    return ""


def _execute_approval(
    reply: dict, repo_root: str, *, coordinator=None,
    expected_repository: str = "", allowed_approvers: tuple[str, ...] = (),
    dry_run: bool = False,
) -> str:
    """Execute an approval command through the candidate-bound coordinator.

    The legacy commit/push/close shortcut is intentionally gone. A missing
    coordinator or incomplete candidate metadata blocks the command without
    mutating the worktree, remote, or Beads.
    """
    cmd = reply["command"]
    bead = reply["bead"]
    if not bead:
        return (f"⚠ No bead id resolved for thread '{reply.get('subject', '')}' "
                f"— skipping (human reply must reference the bead)")

    if cmd == "approve":
        if coordinator is None:
            return f"❌ APPROVE blocked for {bead}: coordinator unavailable; no external write performed"
        if not expected_repository:
            return f"❌ APPROVE blocked for {bead}: repository scope is not configured; no external write performed"
        if not allowed_approvers:
            return f"❌ APPROVE blocked for {bead}: approver allowlist is not configured; no external write performed"
        try:
            result = execute_approve(
                reply=reply, coordinator=coordinator, expected_bead=bead,
                expected_repository=expected_repository,
                allowed_approvers=allowed_approvers, dry_run=dry_run,
            )
            status = getattr(result, "status", "unknown")
            return f"✅ APPROVE {status} for {bead}: candidate={reply.get('candidate_id', '?')} head={reply.get('head_sha', '?')}"
        except ApprovalCommandError as exc:
            return f"❌ APPROVE blocked for {bead}: {exc}; no external write performed"

    repo = Path(repo_root)
    if cmd == "reject":
        if reply["from"] not in allowed_approvers:
            return (f"❌ REJECT blocked for {bead}: sender {reply['from']!r} "
                    f"is not allowlisted; no write performed")
        # Write rejection note to bookbag + unblock kanban
        try:
            note = reply.get("note", "")
            bookbag_path = Path.home() / ".hermes" / "bookbag" / f"{bead}.json"
            if bookbag_path.exists():
                bag = json.loads(bookbag_path.read_text())
                bag.setdefault("reviewer_notes", []).append({
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "verdict": "REJECTED by human",
                    "note": note or "rejected — see conversation",
                })
                bookbag_path.write_text(json.dumps(bag, indent=2))

            subprocess.run(["bd", "update", bead, "--claim"], cwd=str(repo), check=True, capture_output=True)
            return f"❌ REJECTED: {bead} — notes written to bookbag, claimed for human review"
        except Exception as e:
            return f"⚠ REJECT processing error for {bead}: {e}"

    elif cmd == "fix":
        if reply["from"] not in allowed_approvers:
            return (f"❌ FIX blocked for {bead}: sender {reply['from']!r} "
                    f"is not allowlisted; no write performed")
        # Write fix notes to bookbag, re-dispatch student-rewriter
        note = reply.get("note", "")
        try:
            bookbag_path = Path.home() / ".hermes" / "bookbag" / f"{bead}.json"
            if bookbag_path.exists():
                bag = json.loads(bookbag_path.read_text())
                bag.setdefault("fix_requests", []).append({
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "from": reply.get("from", ""),
                    "note": note,
                })
                bookbag_path.write_text(json.dumps(bag, indent=2))
            return f"🔧 FIX REQUESTED: {bead} — '{note[:60]}...' written to bookbag"
        except Exception as e:
            return f"⚠ FIX processing error for {bead}: {e}"

    return f"⚠ Unknown command: {cmd} for {bead}"


# ── Best-effort Slack activity feed ──────────────────────────────────────────
# Records every human command the poller processes (sender · command · bead ·
# outcome) to a Slack channel, so an operator can verify/check who did what.
# Fail-OPEN: a feed error (missing token/channel, network) is logged and never
# aborts command processing — observability must not become an availability fault.

def _escape_slack(text: str) -> str:
    """Escape characters that Slack mrkdwn interprets as markup or mentions."""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("|", "&#124;")
    )


def post_activity(reply: dict, outcome: str) -> None:
    """Post a scannable action line to Slack. Never raises."""
    token = os.environ.get("SCHOOL_CORE_SLACK_TOKEN", "") or ""
    channel = os.environ.get("SCHOOL_CORE_SLACK_CHANNEL", "") or ""
    if not token or not channel:
        return  # feed disabled — nothing to do

    cmd = _escape_slack(reply.get("command", "?")).upper()
    bead = _escape_slack(reply.get("bead", "?"))
    sender_raw = _escape_slash(reply.get("from", "?"))
    sender = sender_raw.split("@")[0] if "@" in sender_raw else sender_raw
    note = _escape_slash(reply.get("note", ""))
    subject = _escape_slack(reply.get("subject", ""))

    lines = [
        f":email: *{cmd}* `{bead}` — {sender}",
        f"result: {_escape_slack(outcome)}",
    ]
    if subject:
        lines.append(f"target: {subject}")
    if note:
        lines.append(f"note: {note[:160]}")

    text = "\n".join(lines)
    data = json.dumps({"channel": channel, "text": text}).encode()
    request = urllib.request.Request(
        "https://slack.com/api/chat.postMessage",
        data=data,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(request, timeout=5)
    except Exception as exc:  # noqa: BLE001 — feed must never break processing
        logger.warning("Slack activity feed post failed: %s", exc)


def _escape_slash(text: str) -> str:
    """Escape a leading slash so Slack doesn't turn it into a channel mention."""
    if text.startswith("/"):
        return "\\" + text
    return text


def _load_allowed_approvers() -> tuple[str, ...]:
    """Parse SCHOOL_CORE_ALLOWED_APPROVERS (comma-separated) into a tuple.

    Empty → an empty tuple, which blocks every sender (fail-closed).
    """
    raw = os.environ.get("SCHOOL_CORE_ALLOWED_APPROVERS", "")
    return tuple(a.strip() for a in raw.split(",") if a.strip())


def main():
    """Single-run poller: check for replies, process them, exit."""
    configure_logging()
    repo_root = os.environ.get("SCHOOL_CORE_ROOT", str(Path.home() / "school-core"))

    try:
        inbox = resolve_dest_inbox()
    except Exception as e:
        logger.error("inbox error: %s", e)
        sys.exit(1)

    replies = list_unread_replies(inbox)

    if not replies:
        logger.info("no unread [school] replies")
        return

    allowed_approvers = _load_allowed_approvers()
    for reply in replies:
        logger.info("processing: %s -> %s", reply["command"], reply["bead"])
        msg = _execute_approval(reply, repo_root, allowed_approvers=allowed_approvers)
        logger.info("%s", msg)
        post_activity(reply, msg)

        # Mark the thread processed (correct AgentMail label shape) so we
        # don't reprocess it on the next tick.
        try:
            req("PATCH", f"/inboxes/{inbox}/threads/{reply['thread_id']}",
                {"add_labels": ["processed"]})
        except Exception:
            pass


if __name__ == "__main__":
    main()
