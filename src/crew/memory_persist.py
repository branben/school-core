#!/usr/bin/env python3
"""memory_persist.py — Persist memory across ephemeral GitHub Actions VMs.

Saves and loads memory state to/from a JSON file that can be committed
to git or cached via GitHub Actions cache.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional


DEFAULT_MEMORY_FILE = Path("data/memory_state.json")


def save_memory(
    memory_entries: list[dict[str, Any]],
    path: Path | str = DEFAULT_MEMORY_FILE,
) -> bool:
    """Save memory entries to a JSON file.

    Returns True on success.
    """
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"entries": memory_entries, "count": len(memory_entries)}, f, indent=2)
        return True
    except (OSError, TypeError):
        return False


def load_memory(
    path: Path | str = DEFAULT_MEMORY_FILE,
) -> list[dict[str, Any]]:
    """Load memory entries from a JSON file.

    Returns empty list if file doesn't exist or is invalid.
    """
    path = Path(path)
    if not path.exists():
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("entries", [])
    except (json.JSONDecodeError, OSError, KeyError):
        return []


def sync_to_git(
    path: Path | str = DEFAULT_MEMORY_FILE,
    commit_message: str = "chore: sync memory state",
) -> bool:
    """Commit memory state to git (for cross-VM persistence).

    Returns True on success.
    """
    path = Path(path)
    if not path.exists():
        return False
    try:
        import subprocess
        subprocess.run(
            ["git", "add", str(path)],
            capture_output=True,
            timeout=30,
            check=True,
        )
        subprocess.run(
            ["git", "commit", "-m", commit_message],
            capture_output=True,
            timeout=30,
            check=True,
        )
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return False


def merge_memory(
    local: list[dict[str, Any]],
    remote: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge two memory entry lists, deduplicating by content.

    Prefers newer entries (by timestamp if available).
    """
    seen = set()
    merged = []

    # Combine and dedup
    all_entries = local + remote
    for entry in all_entries:
        key = entry.get("content", "") or entry.get("text", "") or str(entry)
        if key in seen:
            continue
        seen.add(key)
        merged.append(entry)

    # Sort by timestamp if available
    def sort_key(e):
        return e.get("timestamp", "") or e.get("created_at", "") or ""

    merged.sort(key=sort_key)
    return merged