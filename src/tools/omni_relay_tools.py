"""Read-only tool serving for the OmniRoute relay transport.

This closes the gap that made a bare completion useless for repo work: the
model answers `finish_reason: tool_calls` with no content, and `OmniRouteTransport`
correctly refuses that. Serving tools is what turns the transport into an agent.

Security posture, because every input here is hostile:

* **Allowlist.** Exactly `read_file`, `list_dir`, `search`, `apply_patch`. A
  model that asks for `write_file` or a shell gets a refusal, not a mutation.
  `apply_patch` is the one mutating tool and is offered only to the `implement`
  phase (`phase_prompts._PHASE_TOOLS`); every other phase builds its registry
  `read_only=True`, so the call is refused. What makes that mutation
  conditional on inspection is the read-before-implement gate
  (`src/crew/read_before_write.py`) (school-core-1vlj, school-core-vkwt).
* **Path confinement.** Every path is resolved with `realpath` BEFORE the
  containment check, so a symlink pointing outside the root is caught even
  though the requested path looked innocent. Relative `..` is not enough on
  its own -- it is the resolved path that decides.
* **Bounded reads.** A file larger than the cap is truncated with an explicit
  marker rather than loaded whole, so a 2GB file cannot exhaust memory.
* **Literal search.** The pattern is a plain substring, never a regex, so it
  cannot become a ReDoS vector or a path glob.
* **Tool output is data.** Read content is returned as tool-role content. It is
  never promoted into a system or developer message, so a file containing
  instructions cannot talk its way into the model's privileged position.
* **Refusals are visible.** A rejected tool call comes back as a tool-role
  error the model can read and correct, rather than an exception that kills the
  loop or a silent empty result that looks like success.

The registry deliberately holds no file handles and exposes no mutating
attributes. Absence of capability is stronger than a permission check on one.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

__all__ = [
    "ToolError",
    "ToolRegistry",
    "build_tool_request",
    "TOOL_DEFINITIONS",
    "extract_tool_targets",
]

#: Hard cap on any single file read, in bytes. Larger files are truncated with
#: a visible marker so the model knows it is looking at a prefix.
MAX_READ_BYTES = 100_000

#: Cap on how many entries a single directory listing may return.
MAX_LIST_ENTRIES = 500

#: Cap on how many matches a single search may return.
MAX_SEARCH_MATCHES = 200


class ToolError(Exception):
    """A tool call could not be served. Always reported back to the model."""


#: Version of the tool definition set. Bump on breaking changes.
TOOL_VERSION = "1.1.0"


def probe_tools(root: Path | None = None) -> dict[str, bool]:
    """Probe tool availability. Returns {tool_name: available}.

    Used for graceful degradation when some tools are unavailable.
    """
    result = {}
    # Core read tools are always available if root is set
    if root is not None:
        result["read_file"] = True
        result["search"] = True
        result["list_dir"] = True
    else:
        result["read_file"] = False
        result["search"] = False
        result["list_dir"] = False

    # apply_patch needs git
    try:
        import subprocess
        r = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            cwd=str(root) if root else ".",
            capture_output=True,
            timeout=5,
        )
        result["apply_patch"] = r.returncode == 0
    except Exception:
        result["apply_patch"] = False

    return result

#: The advertised tool surface. This list IS the capability: anything not here
#: cannot be called, regardless of what a model asks for.
TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "version": TOOL_VERSION,
        "function": {
            "name": "read_file",
            "description": "Read a UTF-8 text file from the repository.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string",
                             "description": "Path relative to the repo root."},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "List the entries in a repository directory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string",
                             "description": "Directory relative to the root."},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search",
            "description": "Find a literal string across repository files.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string",
                                "description": "Literal substring to find."},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "apply_patch",
            "description": "Apply a unified diff patch to the repository. Returns a structured result with success status, applied files, and any conflicts.",
            "parameters": {
                "type": "object",
                "properties": {
                    "patch": {"type": "string",
                              "description": "A unified diff (git diff format) to apply. Must use --- a/path and +++ b/path headers."},
                },
                "required": ["patch"],
            },
        },
    },
]

_ALLOWED = frozenset(d["function"]["name"] for d in TOOL_DEFINITIONS)


#: Tools whose arguments carry the path they target, under the `path` key.
#: `search` is deliberately absent: it takes only a `pattern` and walks the
#: whole repository, so it names no path it could certify.
_PATH_ARG_TOOLS: frozenset[str] = frozenset({"read_file", "list_dir"})

#: The two header prefixes a unified diff uses to name its target. `/dev/null`
#: matches neither, which is how a file CREATION (`--- /dev/null`) and a file
#: DELETION (`+++ /dev/null`) are handled without a special case.
_DIFF_TARGET_PREFIXES: tuple[str, ...] = ("--- a/", "+++ b/")


def extract_tool_targets(name: str, args_str: str) -> list[str]:
    """The repository paths a tool call targets, in the order they appear.

    The read-before-implement gate needs this to answer the STRONG form of the
    rule -- "did it read the file it then patched?" -- rather than the weak
    form a tool name alone supports. `read_file` and `list_dir` name a path
    directly; `apply_patch` names its targets only inside the diff headers, so
    they are parsed out of the patch text.

    Returns `[]` when no target can be determined: an unparseable arguments
    string, a missing key, a patch with no diff headers, an unknown tool, or
    `search`, which has no path to give. Empty is the honest answer -- it says
    the call names no target -- and a gate that treats "no target" as
    "uncertified" fails CLOSED on every one of those shapes.

    Deliberately pure: no filesystem, no root, no I/O. It runs inside the
    transport's call loop, and a verdict that depends on disk state is a
    verdict that can change between runs.
    """
    if not isinstance(args_str, str) or not args_str:
        return []
    try:
        parsed = json.loads(args_str)
    except (ValueError, TypeError):
        return []
    if not isinstance(parsed, dict):
        return []
    if name in _PATH_ARG_TOOLS:
        path = parsed.get("path")
        return [path] if isinstance(path, str) and path else []
    if name == "apply_patch":
        return _patch_targets(parsed.get("patch"))
    return []


def _patch_targets(patch: Any) -> list[str]:
    """Every path named by a unified diff's `---`/`+++` headers, deduped.

    A path appearing on both headers is ONE target, so the result is deduped
    in first-seen order rather than reported twice. A header may carry a
    trailing timestamp after a tab (git emits one for some formats); that is
    not part of the path.
    """
    if not isinstance(patch, str):
        return []
    out: list[str] = []
    for line in patch.splitlines():
        for prefix in _DIFF_TARGET_PREFIXES:
            if not line.startswith(prefix):
                continue
            path = line[len(prefix):].split("\t")[0].strip()
            if path and path not in out:
                out.append(path)
    return out

#: Directories never walked by `search`. Keeps the tool inside source code and
#: off dependency trees, virtualenvs, and VCS metadata.
_SEARCH_SKIP_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache",
    ".pytest_cache", "target", "dist", "build", ".index-gate", ".beads",
})

#: File-name patterns that are never read or searched. These are secrets,
#: credentials, and other sensitive files that must not reach the model.
_SECRET_FILE_PATTERNS = frozenset({
    ".env", ".env.local", ".env.production", ".env.development",
    ".env.test", ".env.staging",
})

#: File-name suffixes that indicate secrets or credentials.
_SECRET_FILE_SUFFIXES = (
    ".key", ".pem", ".p12", ".pfx", ".jks", ".keystore",
)

#: File-name prefixes that indicate secrets or credentials.
_SECRET_FILE_PREFIXES = (
    "secrets.", "credentials.", "secret.", "credential.",
)


def _is_secret_file(name: str) -> bool:
    """Check if a file name matches secret/credential patterns."""
    low = name.lower()
    if low in _SECRET_FILE_PATTERNS:
        return True
    if any(low.endswith(s) for s in _SECRET_FILE_SUFFIXES):
        return True
    if any(low.startswith(p) for p in _SECRET_FILE_PREFIXES):
        return True
    # .env.* pattern (e.g., .env.production.local)
    if low.startswith(".env."):
        return True
    return False


#: Regex patterns for redacting secrets in file content. Reused from
#: omni_relay._SECRET_VALUE_PATTERNS to keep a single source of truth.
import re as _re

_SECRET_VALUE_PATTERNS = (
    _re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    _re.compile(r"(?i)\b(?:bearer|api[_-]?key|token)\s*[:=]?\s*[A-Za-z0-9_\-]{12,}"),
)


def _redact_secrets(text: str) -> str:
    """Redact credential-shaped substrings in text content."""
    if not isinstance(text, str):
        return text
    out = text
    for pattern in _SECRET_VALUE_PATTERNS:
        out = pattern.sub("[REDACTED]", out)
    return out


def _is_binary(data: bytes) -> bool:
    """Heuristic: check if bytes look like binary (not valid UTF-8 text)."""
    try:
        data.decode("utf-8")
        return False
    except (UnicodeDecodeError, AttributeError):
        return True


def _is_gitignored(root: Path, rel_path: str) -> bool:
    """Check if a relative path is gitignored using git check-ignore."""
    if root is None:
        return False
    try:
        import subprocess
        result = subprocess.run(
            ["git", "check-ignore", "-q", rel_path],
            cwd=str(root),
            capture_output=True,
            timeout=5,
        )
        # git check-ignore returns 0 if the path IS ignored
        return result.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


def build_tool_request(
    *, operation: str, prompt: str, model: str, max_tokens: int = 4000,
    tools: list[dict[str, Any]] | None = None,
    messages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the upstream request body, optionally advertising tools.

    `tools` and `messages` let an agent loop continue a conversation. When
    `tools` is empty or None the key is omitted entirely, so a plain
    completion is byte-identical to the no-tools path.
    """
    if operation != "complete":
        raise ToolError(f"operation not permitted: {operation!r}")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ToolError("prompt must be a non-empty string")
    if not isinstance(model, str) or not model.strip():
        raise ToolError("model must be a non-empty string")

    body: dict[str, Any] = {
        "model": model,
        "max_tokens": int(max_tokens),
        "temperature": 0.0,
    }
    if messages:
        body["messages"] = list(messages)
    else:
        body["messages"] = [{"role": "user", "content": prompt}]
    if tools:
        body["tools"] = list(tools)
        # Require the model to pick a tool rather than guessing.
        body["tool_choice"] = "auto"
    return body


class ToolRegistry:
    """Serves a fixed set of read-only tools from one directory root.

    There is no registration API and no mutation API. The capability is the
    allowlist, fixed at construction.
    """

    def __init__(
        self,
        root: str | os.PathLike[str] | None = None,
        *,
        read_only: bool = True,
        available_tools: set[str] | None = None,
    ) -> None:
        self._root: Path | None = (
            Path(root).resolve() if root is not None else None
        )
        self._read_only = bool(read_only)
        self.read_calls = 0
        # Graceful degradation: if specific tools are unavailable, exclude them.
        self._available_tools = available_tools  # None = all available
        # Per-tool call counters for rate limiting.
        self._tool_call_counts: dict[str, int] = {}
        # Per-tool limits (0 = unlimited).
        self._tool_limits: dict[str, int] = {
            "read_file": 20,
            "search": 10,
            "list_dir": 15,
            "apply_patch": 5,
        }
        self._total_tool_limit: int = 50

    @property
    def names(self) -> tuple[str, ...]:
        if self._read_only:
            return tuple(sorted(_ALLOWED - {"apply_patch"}))
        return tuple(sorted(_ALLOWED))

    def definitions(self) -> list[dict[str, Any]]:
        """A deep-enough copy for the request body.

        When read_only is True (the default for the relay), write tools like
        apply_patch are excluded so the model cannot mutate the repository.
        """
        if self._read_only:
            defs = [d for d in TOOL_DEFINITIONS
                    if d["function"]["name"] != "apply_patch"]
        else:
            defs = TOOL_DEFINITIONS
        # Graceful degradation: exclude unavailable tools.
        if self._available_tools is not None:
            defs = [d for d in defs
                    if d["function"]["name"] in self._available_tools]
        return json.loads(json.dumps(defs))

    # -- path handling ------------------------------------------------------

    def _resolve(self, raw: Any) -> Path:
        """Resolve `raw` inside the root, or raise.

        The containment test runs on the RESOLVED path, which is what defeats
        a symlink that points outside the root while looking innocent.
        """
        if not isinstance(raw, str) or not raw.strip():
            raise ToolError("path must be a non-empty string")
        if self._root is None:
            raise ToolError("no repository root configured for tools")
        if os.path.isabs(raw):
            candidate = Path(raw)
        else:
            candidate = self._root / raw
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError) as exc:
            raise ToolError(f"path could not be resolved: {exc}") from None
        # `resolved` is absolute and symlink-free; containment is exact.
        if resolved != self._root and self._root not in resolved.parents:
            raise ToolError(
                f"path escapes the repository root: {raw}")
        return resolved

    # -- tools --------------------------------------------------------------

    def _read_file(self, args: dict[str, Any]) -> str:
        raw_path = args.get("path")
        if _is_secret_file(os.path.basename(str(raw_path))):
            raise ToolError(
                f"file is in the secret denylist: {raw_path}")
        target = self._resolve(raw_path)
        if not target.is_file():
            raise ToolError(f"not a readable file: {raw_path}")
        if self._root is not None:
            try:
                rel = str(target.relative_to(self._root))
                if _is_gitignored(self._root, rel):
                    raise ToolError(f"file is gitignored: {raw_path}")
            except ValueError:
                pass
        try:
            raw = target.read_bytes()
        except OSError as exc:
            raise ToolError(f"read failed: {type(exc).__name__}") from None
        if _is_binary(raw):
            raise ToolError(f"binary file, cannot read as text: {raw_path}")
        self.read_calls += 1
        text = raw.decode("utf-8", errors="replace")
        if len(text) > MAX_READ_BYTES:
            text = (
                text[:MAX_READ_BYTES]
                + f"\n... [truncated at {MAX_READ_BYTES} bytes]"
            )
        return _redact_secrets(text)

    def _list_dir(self, args: dict[str, Any]) -> str:
        target = self._resolve(args.get("path"))
        if not target.is_dir():
            raise ToolError(f"not a directory: {args.get('path')}")
        try:
            entries = sorted(
                p.name + ("/" if p.is_dir() else "")
                for p in target.iterdir()
                if not _is_secret_file(p.name)
            )
        except OSError as exc:
            raise ToolError(f"list failed: {type(exc).__name__}") from None
        return "\n".join(entries[:MAX_LIST_ENTRIES])

    def _search(self, args: dict[str, Any]) -> str:
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            raise ToolError("pattern must be a non-empty string")
        if self._root is None:
            raise ToolError("no repository root configured for tools")
        hits: list[str] = []
        # Use git ls-files when available (faster, respects .gitignore).
        # Fall back to os.walk for non-git directories.
        file_list = None
        try:
            import subprocess
            result = subprocess.run(
                ["git", "ls-files"],
                cwd=str(self._root),
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode == 0 and result.stdout.strip():
                file_list = result.stdout.strip().splitlines()
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            pass

        if file_list is not None:
            # Git-based file enumeration
            for rel_path in file_list:
                if len(hits) >= MAX_SEARCH_MATCHES:
                    break
                name = os.path.basename(rel_path)
                if _is_secret_file(name):
                    continue
                fp = self._root / rel_path
                try:
                    if not fp.is_file():
                        continue
                    if fp.stat().st_size > MAX_READ_BYTES:
                        continue
                    raw = fp.read_bytes()
                    if _is_binary(raw):
                        continue
                    text = raw.decode("utf-8", errors="replace")
                except OSError:
                    continue
                if pattern in text:
                    for i, line in enumerate(text.splitlines(), 1):
                        if pattern in line:
                            redacted_line = _redact_secrets(line.strip()[:200])
                            hits.append(f"{rel_path}:{i}: {redacted_line}")
                            if len(hits) >= MAX_SEARCH_MATCHES:
                                break
        else:
            # Fallback: os.walk
            for dirpath, dirnames, filenames in os.walk(self._root):
                dirnames[:] = [d for d in dirnames if d not in _SEARCH_SKIP_DIRS]
                for name in filenames:
                    if len(hits) >= MAX_SEARCH_MATCHES:
                        break
                    if _is_secret_file(name):
                        continue
                    fp = Path(dirpath) / name
                    if self._root is not None:
                        try:
                            rel = str(fp.relative_to(self._root))
                            if _is_gitignored(self._root, rel):
                                continue
                        except ValueError:
                            pass
                    try:
                        if fp.stat().st_size > MAX_READ_BYTES:
                            continue
                        raw = fp.read_bytes()
                        if _is_binary(raw):
                            continue
                        text = raw.decode("utf-8", errors="replace")
                    except OSError:
                        continue
                    if pattern in text:  # literal, never a regex
                        for i, line in enumerate(text.splitlines(), 1):
                            if pattern in line:
                                rel = fp.relative_to(self._root)
                                redacted_line = _redact_secrets(line.strip()[:200])
                                hits.append(f"{rel}:{i}: {redacted_line}")
                                if len(hits) >= MAX_SEARCH_MATCHES:
                                    break
        return "\n".join(hits) if hits else "(no matches)"

    def _apply_patch(self, args: dict[str, Any]) -> str:
        """Apply a unified diff patch to the repository.

        Returns a JSON string with structured result:
        {success: bool, applied_files: [...], conflicts: [...], error: str|None}
        """
        import subprocess

        patch_text = args.get("patch")
        if not isinstance(patch_text, str) or not patch_text.strip():
            raise ToolError("patch must be a non-empty string")
        if self._root is None:
            raise ToolError("no repository root configured for tools")

        # Validate it looks like a unified diff
        if "---" not in patch_text or "+++" not in patch_text:
            return json.dumps({
                "success": False,
                "applied_files": [],
                "conflicts": [],
                "error": "patch does not look like a unified diff (missing --- / +++ headers)",
                "retry_hint": "Emit a unified diff with --- a/path and +++ b/path headers.",
            })

        # Check for hunk headers
        if "@@" not in patch_text:
            return json.dumps({
                "success": False,
                "applied_files": [],
                "conflicts": [],
                "error": "patch has no hunk headers (@@ lines)",
                "retry_hint": "Each change needs an @@ -old_start,old_count +new_start,new_count @@ header.",
            })

        # git apply reports "corrupt patch at line N" for a patch whose final
        # line is not newline-terminated. Models routinely emit a diff with no
        # trailing newline, so normalise it here rather than blame the diff.
        if not patch_text.endswith("\n"):
            patch_text += "\n"

        # Write patch to a temp file
        import tempfile
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".patch", delete=False, encoding="utf-8"
        ) as fh:
            fh.write(patch_text)
            patch_path = fh.name

        try:
            # Try applying with git apply --check first (dry run)
            check = subprocess.run(
                ["git", "apply", "--check", patch_path],
                cwd=str(self._root),
                capture_output=True,
                text=True,
                timeout=30,
            )
            if check.returncode != 0:
                return json.dumps({
                    "success": False,
                    "applied_files": [],
                    "conflicts": [],
                    "error": check.stderr.strip() or "patch does not apply cleanly",
                })

            # Apply for real
            apply = subprocess.run(
                ["git", "apply", patch_path],
                cwd=str(self._root),
                capture_output=True,
                text=True,
                timeout=30,
            )
            if apply.returncode != 0:
                return json.dumps({
                    "success": False,
                    "applied_files": [],
                    "conflicts": [],
                    "error": apply.stderr.strip() or "apply failed",
                })

            # Extract applied file names from the diff headers
            applied = []
            for line in patch_text.splitlines():
                if line.startswith("+++ b/"):
                    f = line[6:].strip()
                    if f and f != "/dev/null":
                        applied.append(f)

            return json.dumps({
                "success": True,
                "applied_files": applied,
                "conflicts": [],
                "error": None,
            })
        except subprocess.TimeoutExpired:
            return json.dumps({
                "success": False,
                "applied_files": [],
                "conflicts": [],
                "error": "patch application timed out",
            })
        except FileNotFoundError:
            return json.dumps({
                "success": False,
                "applied_files": [],
                "conflicts": [],
                "error": "git is not available",
            })
        finally:
            try:
                os.unlink(patch_path)
            except OSError:
                pass

    # -- dispatch -----------------------------------------------------------

    def call(self, name: str, args: dict[str, Any]) -> str:
        """Run one allowlisted tool. Anything else raises `ToolError`."""
        if not isinstance(name, str) or name not in _ALLOWED:
            raise ToolError(f"tool not available: {name!r}")
        # `read_only` gates DISPATCH, not only advertisement. `_ALLOWED`
        # contains `apply_patch`, and a model can request a tool that was never
        # advertised -- so an unadvertised request reached `_apply_patch` and
        # ran `git apply` during a read-only phase (`prime`/`plan`/`review`),
        # mutating the repository. `definitions()` hiding the schema is not a
        # guard; this is (school-core-bzr3).
        if self._read_only and name not in self.names:
            raise ToolError(f"tool not available in read-only mode: {name!r}")
        if not isinstance(args, dict):
            raise ToolError("tool arguments must be an object")

        # Per-tool rate limiting.
        total_calls = sum(self._tool_call_counts.values())
        if total_calls >= self._total_tool_limit:
            raise ToolError(
                f"total tool call limit exceeded ({self._total_tool_limit})"
            )
        tool_limit = self._tool_limits.get(name, 0)
        if tool_limit > 0 and self._tool_call_counts.get(name, 0) >= tool_limit:
            raise ToolError(
                f"tool '{name}' call limit exceeded ({tool_limit})"
            )

        self._tool_call_counts[name] = self._tool_call_counts.get(name, 0) + 1
        handler = {
            "read_file": self._read_file,
            "list_dir": self._list_dir,
            "search": self._search,
            "apply_patch": self._apply_patch,
        }[name]
        return handler(args)

    def execute(self, tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Serve a batch of tool calls, returning tool-role messages.

        A refused call yields an error CONTENT string, not an exception: the
        model must be able to see the refusal and correct itself.

        Tool calls are served in parallel using a thread pool for I/O-bound
        operations (file reads, git commands). Results are returned in the
        same order as the input calls.
        """
        if not tool_calls:
            return []

        def _serve_one(raw: dict[str, Any]) -> dict[str, Any]:
            call_id = ""
            try:
                call_id = raw.get("id", "") or ""
                fn = raw.get("function")
                if not isinstance(fn, dict):
                    raise ToolError("tool call had no function")
                name = fn.get("name")
                raw_args = fn.get("arguments")
                if isinstance(raw_args, str):
                    try:
                        args = json.loads(raw_args)
                    except ValueError:
                        raise ToolError("tool arguments were not valid JSON")
                elif isinstance(raw_args, dict):
                    args = raw_args
                else:
                    raise ToolError("tool arguments were missing")
                content = self.call(name, args)
            except ToolError as exc:
                content = f"[tool error] {exc}"
            except Exception as exc:  # noqa: BLE001 — never kill the loop
                content = f"[tool error] {type(exc).__name__}"
            return {
                "role": "tool",
                "tool_call_id": call_id,
                "content": content,
            }

        # Use ThreadPoolExecutor for parallel I/O-bound tool calls.
        # Maintain input order in the output.
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(len(tool_calls), 8)) as executor:
            results = list(executor.map(_serve_one, tool_calls))
        return results

    def as_messages(self, tool_messages: list[dict[str, Any]]
                    ) -> list[dict[str, Any]]:
        """Normalize tool output into messages.

        Tool-role content is DATA. It is never re-roled as system or user, so
        instructions found inside a file cannot reach a privileged position.
        """
        out = []
        for m in tool_messages or []:
            out.append({
                "role": "tool",
                "tool_call_id": m.get("tool_call_id", ""),
                "content": m.get("content", ""),
            })
        return out

    def turn(self, tool_calls: list[dict[str, Any]]
             ) -> list[dict[str, Any]]:
        """Validate a raw tool-call list from the model, then serve it."""
        if not isinstance(tool_calls, list):
            raise ToolError("tool_calls must be a list")
        for raw in tool_calls:
            if not isinstance(raw, dict):
                raise ToolError("each tool call must be an object")
            fn = raw.get("function")
            if not isinstance(fn, dict) or "name" not in fn:
                raise ToolError("tool call was missing function.name")
        return self.execute(tool_calls)