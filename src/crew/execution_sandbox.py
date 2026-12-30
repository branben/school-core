"""macOS Seatbelt profile helpers for the verify gate.

Apple marks sandbox-exec deprecated. It is available only on macOS; callers
must fail closed if it is missing. Nix shells provide tools but are not runtime
sandboxes.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


def sandbox_exec_path() -> str | None:
    """Return sandbox-exec only on macOS."""
    return shutil.which("sandbox-exec") if sys.platform == "darwin" else None


def _sbpl_string(value: str) -> str:
    """Quote a filesystem path for an SBPL string literal."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _ancestor_entries(paths: list[str]) -> list[str]:
    """Every ancestor directory of each path, as resolved literal entries.

    A Seatbelt `(subpath X)` grant covers X and everything beneath it, but it
    does NOT grant the ENTRY for X's parent. A path resolver that walks a
    path component by component - node's `realpathSync` does exactly this,
    via `fs.lstat` on each ancestor - therefore fails with EPERM on the first
    ancestor it cannot stat, before the tool ever reaches the granted
    subtree.

    Granting each ancestor lets the resolver walk down to the granted path.
    It is deliberately `file-read-metadata`, NOT `file-read*`: a
    `(literal DIR)` under `file-read*` also permits **readdir** of DIR, so
    the ancestor would become listable. Measured on macOS: with
    `file-read*` a confined process can enumerate a directory granted only
    as an entry (`ls <dir>` succeeds); with `file-read-metadata` it cannot
    (`ls -d <dir>` succeeds, `ls <dir>` is denied). Only the stat/getattrlist
    operations a path walk needs are granted here.

    `/` is always skipped: `write_sandbox_profile` already grants it, and a
    literal for it would be redundant.
    """
    entries: set[str] = set()
    for raw in paths:
        current = Path(raw)
        while True:
            parent = current.parent
            if parent == current:
                break
            resolved = str(parent)
            if resolved != "/":
                entries.add(resolved)
            current = parent
    return sorted(entries)


def write_sandbox_profile(
    path: Path,
    *,
    writable_paths: list[Path],
    allow_network: bool,
    denied_read_paths: list[Path] | None = None,
    deny_home: bool = False,
    confine_reads: bool = False,
    readable_paths: list[Path] | None = None,
) -> Path:
    """Create a profile with optional read confinement and scratch-only writes."""
    writable = sorted({str(Path(item).resolve()) for item in writable_paths})
    if not writable:
        raise ValueError("sandbox profile requires at least one writable path")

    lines = ["(version 1)", "(allow default)"]
    if confine_reads:
        allowed_reads = sorted({str(Path(item).resolve()) for item in (readable_paths or []) + writable_paths})
        if not allowed_reads:
            raise ValueError("read confinement requires at least one readable path")
        lines.append("(deny file-read*)")
        # macOS libSystem reads `/` during process startup before main() runs.
        # Without this literal allow, every sandboxed command dies with SIGABRT.
        lines.append("(allow file-read* (literal \"/\"))")
        lines.extend(f"(allow file-read* (subpath {_sbpl_string(item)}))" for item in allowed_reads)
        # Ancestor entries: a resolver must be able to STAT each parent on the
        # way down to a granted subtree. Without these, node dies with
        # "EPERM: operation not permitted, lstat '/nix'" (and then '/var',
        # and then the scratch dir) before any command runs.
        lines.extend(
            f"(allow file-read-metadata (literal {_sbpl_string(item)}))"
            for item in _ancestor_entries(allowed_reads)
        )
    else:
        if deny_home:
            lines.append(f"(deny file-read* (subpath {_sbpl_string(str(Path.home().resolve()))}))")
        lines.extend(
            f"(deny file-read* (subpath {_sbpl_string(str(Path(item).resolve()))}))"
            for item in (denied_read_paths or [])
        )
    lines.append("(deny file-write*)")
    lines.extend(
        f"(allow file-write* (subpath {_sbpl_string(item)}))"
        for item in writable
    )
    lines.append("(allow network*)" if allow_network else "(deny network*)")

    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines) + "\n")
    os.chmod(output, 0o600)
    return output
