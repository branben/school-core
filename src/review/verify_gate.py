"""verify_gate.py — Execute untrusted student code inside an OS sandbox and Nix shell.

This is the missing stage in the Agent School pipeline. campus.md principle #3
says "the compiler runs before the critic speaks" — but issue_bridge only judged
the student's *prose*. This module actually RUNS the code.

Safety model (read before changing):
  - We only run declared repository verification commands.
  - Repository symlinks are checked before manifests are read; targets outside
    the repo or inside excluded paths are rejected before the scratch copy.
  - The cached clone is copied to a writable temp scratch dir; dependency files
    are copied, never hardlinked, so verification cannot mutate the shared clone.
  - Nix initializes the tool environment first; each declared command then
    runs inside macOS Seatbelt with writes confined to scratch and network
    denied. Nix is only the tool environment.
  - Unsupported hosts fail closed and report a skipped verification.
  - Timeouts bound every command; non-zero exit => failure finding.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import copy
import hashlib
from pathlib import Path
from typing import Optional

from src.crew.execution_sandbox import sandbox_exec_path, write_sandbox_profile

ALLOWED_CONFIG_NAMES = ("project_verify.yaml", "package.json", "pyproject.toml")


_EXT_TO_LANG = {
    ".py": "python", ".pyi": "python",
    ".rs": "rust",
    ".go": "go",
    ".ts": "typescript", ".tsx": "typescript",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript",
    ".yaml": "yaml", ".yml": "yaml",
    ".json": "json",
    ".md": "markdown",
    ".sh": "bash", ".bash": "bash",
    ".toml": "toml",
    ".c": "c", ".h": "c",
    ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp",
    ".java": "java",
    ".rb": "ruby",
    ".php": "php",
}


#: Readable paths for the verify gate's confined sandbox.
#:
#: Each entry is granted as `(subpath ...)`. A subtree grant does NOT grant
#: its PARENT directory entry, and toolchains resolve their own paths by
#: stat'ing the parent first: node lstat()s the parent of the nix store
#: path and dies with "EPERM: operation not permitted, lstat '/nix'".
#: That killed every `pnpm lint` / `pnpm test` verify command with a
#: CRITICAL verify_failed finding, so no PR could ever be accepted.
#:
#: `/nix` is deliberately NOT listed here. A `(subpath "/nix")` entry is a
#: `file-read*` grant, so it permits readdir AND read of everything beneath
#: it - including `/nix/var`, which holds the nix daemon's state (profiles,
#: gcroots, the store database). Candidate-declared verify commands must not
#: be able to read that. The parent ENTRY the resolver needs is granted by
#: `write_sandbox_profile`'s ancestor handling (`file-read-metadata` per
#: ancestor), so the read surface stops at the toolchain: `/nix/store`.
VERIFY_READABLE_PATHS = [
    Path("/nix/store"),
    Path("/System"),
    Path("/usr"),
    Path("/bin"),
    Path("/sbin"),
    Path("/dev"),
]


def _language_for_path(path: str) -> Optional[str]:
    """Map a single file path to its language tag, or None if unrecognised."""
    lowered = path.strip().lower()
    for ext, lang in _EXT_TO_LANG.items():
        if lowered.endswith(ext):
            return lang
    return None


def _detect_languages_from_diff(diff_text: str) -> set[str]:
    """Detect programming languages from a diff/code block.

    Returns a set of language tags: python, rust, go, typescript, javascript,
    yaml, json, markdown, bash, etc.
    """
    languages: set[str] = set()
    # Look for file paths in the diff (e.g., "diff --git a/file.py b/file.py" or "# file.py")
    import re
    for match in re.finditer(r'(?:diff --git a/(\S+)|# ([^\s]+\.\w+))', diff_text):
        path = match.group(1) or match.group(2) or ""
        lang = _language_for_path(path)
        if lang:
            languages.add(lang)
    # Also detect from code block language tags (```python, ```rust, etc.)
    for match in re.finditer(r'```(\w+)', diff_text):
        lang = match.group(1).lower()
        if lang in ("python", "rust", "go", "typescript", "javascript", "yaml", "json", "bash", "toml", "markdown", "md"):
            languages.add(lang)
    return languages


def _discover_commands(
    repo_path: Path,
    project_verify: Optional[Path],
    languages: Optional[set[str]] = None,
) -> list[dict]:
    """Discover declared verify commands from explicit manifest or project files.

    When *languages* is provided, only returns commands whose ``languages``
    list intersects with the detected languages. Commands with no ``languages``
    key are always included (they are language-agnostic).
    """
    commands: list[dict] = []
    if project_verify is None:
        default_manifest = repo_path / "project_verify.yaml"
        project_verify = default_manifest if default_manifest.exists() else None

    if project_verify and project_verify.exists():
        try:
            data = json.loads(project_verify.read_text()) if project_verify.suffix == ".json" else _yaml_load(project_verify)
            if not isinstance(data, dict) or not isinstance(data.get("verify"), list):
                raise ValueError("manifest must contain a verify list")
            for entry in data["verify"]:
                if not isinstance(entry, dict):
                    raise ValueError("verify entry must be an object")
                cmd_languages = set(entry.get("languages", []))
                # If languages are specified, filter; otherwise include all
                if languages is not None and cmd_languages:
                    if not (cmd_languages & languages):
                        continue
                commands.append({
                    "name": entry.get("name", entry.get("cmd", "?")),
                    "cmd": entry["cmd"],
                    "cwd": entry.get("cwd", "."),
                })
            return commands
        except Exception as exc:  # pragma: no cover - defensive manifest parsing
            raise ValueError(f"project_verify parse failed: {exc}") from exc

    if (repo_path / "package.json").exists():
        packages = sorted(repo_path.rglob("package.json"))
    else:
        packages = []
    for package in packages:
        if "node_modules" in package.parts:
            continue
        try:
            scripts = json.loads(package.read_text()).get("scripts", {})
        except Exception:
            continue
        sub = package.parent.relative_to(repo_path)
        if (package.parent / "pnpm-lock.yaml").exists():
            runner = "pnpm"
        elif (package.parent / "yarn.lock").exists():
            runner = "yarn"
        else:
            runner = "npm"
        for name in ("typecheck", "lint", "test", "check"):
            if name in scripts:
                cmd = f"{runner} run {name}" if runner != "pnpm" else f"pnpm {name}"
                commands.append({"name": f"{sub}/{runner}:{name}", "cmd": cmd, "cwd": str(sub) or "."})

    if (repo_path / "pyproject.toml").exists():
        configs = sorted(repo_path.rglob("pyproject.toml"))
    else:
        configs = []
    for config in configs:
        if ".venv" in config.parts or "site-packages" in config.parts:
            continue
        text = config.read_text(errors="replace")
        sub = config.parent.relative_to(repo_path)
        if "pytest" in text:
            commands.append({"name": f"{sub}/pytest", "cmd": "pytest -q", "cwd": str(sub) or "."})
        if "[tool.ruff]" in text:
            commands.append({"name": f"{sub}/ruff", "cmd": "ruff check .", "cwd": str(sub) or "."})
    return commands


_VERIFY_COPY_IGNORE = shutil.ignore_patterns(
    ".git", ".hg", ".svn", ".venv", "venv", "env",
    ".env", ".env.*", ".npmrc", ".yarnrc", ".yarnrc.yml", ".pypirc", ".netrc",
    ".ssh", ".aws", ".kube", ".docker",
    "__pycache__", ".tox", ".nox", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", ".hypothesis", ".coverage", "htmlcov", ".DS_Store",
    ".codegraph",
    # Audio/video assets are not read by typecheck/test/lint commands, and they
    # dominate the copy: measured 2026-12-31 on sound-royale-ny, `backend/media`
    # was 1.5 GB of a 4.2 GB scratch copy -- 1,340 MB of it in just 307 `.mp3`
    # files. Keyed on EXTENSION, never on `.gitignore`: that repo gitignores
    # live source (`backend/gaia/*.py`, `scripts/*.sh`), so an ignore-file-based
    # policy would silently stop verifying code. Images are deliberately NOT
    # excluded -- snapshot and asset checks read them, and they are small.
    "*.mp3", "*.wav", "*.m4a", "*.aac", "*.flac", "*.ogg", "*.opus",
    "*.aiff", "*.aif", "*.wma",
    "*.mp4", "*.mov", "*.webm", "*.mkv", "*.avi", "*.m4v", "*.mpg", "*.mpeg",
    # Sibling of the already-excluded .codegraph: a search index cache.
    ".cocoindex_code",
    # .envit/repos/* are deliberate out-of-tree symlinks into ~/.envit/store
    # (pinned read-only dependency checkouts, see AGENTS.md). They are not
    # repo content; copying them would either duplicate large trees or trip
    # the symlink-escape guard and fail EVERY verification on this repo.
    ".envit",
    # .agents/skills/<name> and .claude/* are likewise repo-tracked out-of-tree
    # symlinks into ~/.agents/skills (global agent skills). Copied verbatim
    # they pull outside content into scratch and trip the escape guard, which
    # failed EVERY verification on sound-royale-ny (and would on school-core).
    # Agent skills are not needed by verification commands, so skip them.
    ".agents",
    ".claude",
)


def _has_node_modules(repo_path: Path) -> bool:
    """Check if the repo has a pre-installed node_modules directory."""
    return (repo_path / "node_modules").is_dir()


def _node_modules_measure(repo_path: Path) -> int:
    """Size of the dependency tree as the 500 MiB copy cap measures it.

    ``Path.rglob`` does NOT descend into directory symlinks, so pnpm's
    ``node_modules/<pkg> -> .pnpm/...`` links are never counted. This is the
    measure the cap uses, and it is ~5.2x weaker than the copy cost it claims
    to bound when the copy FOLLOWS those links (bead ``school-core-sc1m``
    tracks the stale measure; the threshold is unchanged here).
    """
    node_modules = Path(repo_path) / "node_modules"
    if not node_modules.is_dir():
        return 0
    return sum(file.stat().st_size for file in node_modules.rglob("*") if file.is_file())


def _validate_copy_symlinks(repo_path: Path) -> None:
    """Reject copied symlinks that escape the repo or bypass copy exclusions."""
    repo_root = Path(repo_path).resolve(strict=True)
    directories = [Path(repo_path)]

    while directories:
        directory = directories.pop()
        with os.scandir(directory) as scan:
            entries = list(scan)
        names = [entry.name for entry in entries]
        ignored = set(_VERIFY_COPY_IGNORE(str(directory), names))

        for entry in entries:
            if entry.name in ignored:
                continue
            source = directory / entry.name
            if entry.is_symlink():
                try:
                    resolved_target = source.resolve(strict=False)
                    relative_target = resolved_target.relative_to(repo_root)
                except (OSError, RuntimeError, ValueError) as exc:
                    raise ValueError(
                        f"symlink escapes repository or cannot be resolved: {source}"
                    ) from exc

                target_path = repo_root
                for part in relative_target.parts:
                    target_path = target_path / part
                    if _VERIFY_COPY_IGNORE(str(target_path.parent), [target_path.name]):
                        raise ValueError(
                            f"symlink targets excluded path: {source} -> {resolved_target}"
                        )
            if not entry.is_symlink() and entry.is_dir(follow_symlinks=False):
                directories.append(source)


def _node_modules_dirs(repo_path: Path) -> list[Path]:
    """Every REAL ``node_modules`` directory in the repo, outermost first.

    Symlinked directories are not descended into (a link is not a tree we
    own), ignored directories are skipped (the same set the copy uses), and a
    ``node_modules`` found is NOT descended into either -- a ``node_modules``
    nested inside another one belongs to that outer tree and is copied with
    it. The result is therefore a list of pairwise non-nested directories.

    A NESTED ``node_modules`` (a workspace package's own dependency tree) is
    a separate copy unit: it is excluded from pass 1 and copied with its
    symlinks preserved in pass 2, so nothing is dropped and no dependency
    tree is read twice.
    """
    found: list[Path] = []
    stack: list[Path] = [Path(repo_path)]
    while stack:
        directory = stack.pop()
        try:
            with os.scandir(directory) as scan:
                entries = list(scan)
        except OSError:
            continue
        names = [entry.name for entry in entries]
        ignored = set(_VERIFY_COPY_IGNORE(str(directory), names))
        for entry in entries:
            if entry.name in ignored or entry.is_symlink():
                continue
            if not entry.is_dir(follow_symlinks=False):
                continue
            child = directory / entry.name
            if entry.name == "node_modules":
                found.append(child)
            else:
                stack.append(child)
    return found


class UnsafeDependencyTree(ValueError):
    """A dependency tree contains a link that would escape the scratch copy.

    Raised when an ABSOLUTE symlink is found under ``node_modules``. Pass 2
    preserves links verbatim, so an absolute link would keep pointing at the
    shared cached clone. This is a distinct type so the gate can fail CLOSED
    on it (a visible skipped verification) without also swallowing unrelated
    copy failures (disk full, permissions) as if they were the same thing.
    """


def _reject_absolute_symlinks_under(directory: Path) -> None:
    """Reject ABSOLUTE symlinks inside a dependency tree.

    Pass 2 preserves symlinks, so a RELATIVE link keeps resolving inside the
    scratch copy. An ABSOLUTE link would keep pointing at the SOURCE tree --
    and a verify command writing through it would mutate the shared cached
    clone, which is exactly what this module promises never to allow. Such a
    link is therefore rejected rather than copied. This fails CLOSED: the
    gate reports a skipped verification instead of copying a link that
    reaches outside the scratch tree.

    The scan does not follow symlinked directories, so it visits each link
    exactly once and never descends into a link's target.

    Raises :class:`UnsafeDependencyTree`, which the gate catches separately
    from a generic copy failure so an unsafe tree is never silently
    downgraded to a soft skip.
    """
    for dirpath, dirnames, filenames in os.walk(directory, followlinks=False):
        for name in list(dirnames) + list(filenames):
            candidate = Path(dirpath) / name
            if not candidate.is_symlink():
                continue
            try:
                target = os.readlink(candidate)
            except OSError:
                continue
            if os.path.isabs(target):
                raise UnsafeDependencyTree(
                    f"absolute symlink under node_modules would escape the "
                    f"scratch copy: {candidate} -> {target}"
                )


def _copy_repo_to_scratch(
    repo_path: Path,
    work: Path,
    *,
    copy_function=shutil.copy2,
) -> Path:
    """Validate symlinks, then copy the repository with gate exclusions.

    The copy runs in TWO passes so that symlink preservation is scoped to the
    dependency tree and nothing else.

    Pass 1 copies the repository with ``symlinks=False`` -- the historical
    behaviour, unchanged for every symlink outside ``node_modules``: a
    symlink is MATERIALISED as a regular file holding its target's contents.
    That is why the pre-existing guard
    ``tests/test_verify_gate_copy_invariants.py::
    test_copy_preserves_safe_in_repo_file_symlink_contents`` still holds, and
    why an in-repo absolute link outside ``node_modules`` stays safe: its
    content is copied, so the link never reaches back into the source.

    Pass 2 copies each ``node_modules`` tree with ``symlinks=True``. A pnpm
    ``node_modules`` is mostly RELATIVE symlinks into ``.pnpm/``, many
    resolving to the SAME payload, and ``symlinks=False`` FOLLOWS them and
    re-reads that payload once per link.

    Measured on the real cached clone (sound-royale-ny), counting the copy's
    own ``copy_function`` calls (READ cost -- the harness writes no payload).
    With the SAME ``_VERIFY_COPY_IGNORE`` set on both sides:

        base  node_modules subtree (links followed): 2321.6 MiB / 227,477 file-copies
        new   node_modules subtree (links preserved):  446.7 MiB /  48,109 file-copies
        base  whole repository:                       2327.8 MiB / 228,089 file-copies
        new   whole repository:                        452.9 MiB /  48,721 file-copies

    -- a 5.20x amplification removed. (A subtree copy with NO ignore at all
    reads 2321.6 MiB / 227,500 and 446.7 MiB / 48,116; the small differences
    are the ``_VERIFY_COPY_IGNORE`` exclusions -- ``env`` and ``.claude``
    directories and ``.env.*`` files that live inside ``node_modules``.)

    The 500 MiB copy cap NEVER FIRED. Its measure is
    ``sum(f.stat().st_size for f in node_modules.rglob("*") if f.is_file())``
    = 468,446,350 bytes = 446.7 MiB against a 500 MiB (524,288,000 byte)
    cap, so the gate logged "node_modules will be copied" and PROCEEDED.
    ``Path.rglob`` does not descend into directory symlinks, so pnpm's
    ``node_modules/<pkg> -> .pnpm/...`` links are never counted. The defect
    was a cap whose MEASURE is ~5.2x weaker than the copy cost it claims to
    bound -- a fail-open guard, not a veto. What was excessive was the COPY
    cost (5.2x), which is what this change removes; the threshold is
    unchanged (bead ``school-core-sc1m`` tracks the stale measure).

    Isolation inside ``node_modules``: a preserved link is copied VERBATIM, so
    a RELATIVE link resolves inside the scratch copy and a verify command
    writing through it lands in the scratch ``.pnpm``, never in the shared
    clone. An ABSOLUTE link would still point back at the source, so
    ``_reject_absolute_symlinks_under`` rejects it outright -- absolute links
    under ``node_modules`` are refused, not sanitised.
    """
    _validate_copy_symlinks(repo_path)
    repo_path = Path(repo_path)
    work = Path(work)

    node_modules_dirs = _node_modules_dirs(repo_path)

    # Scan for absolute links BEFORE copying anything: an unsafe tree must be
    # refused without first spending the copy, and the refusal must happen
    # before a link that reaches back into the source is ever written to disk.
    for node_modules in node_modules_dirs:
        _reject_absolute_symlinks_under(node_modules)

    excluded = {os.path.normpath(os.fspath(path)) for path in node_modules_dirs}

    def _ignore(src, names):
        """_VERIFY_COPY_IGNORE, plus the dependency trees (pass 2's job).

        ``_VERIFY_COPY_IGNORE`` is a ``shutil.ignore_patterns`` CALLABLE and
        is left untouched -- other tests assert on what it ignores. The
        wrapper only ADDS the ``node_modules`` directories that pass 2 copies
        with symlinks preserved. Anything else (including a NESTED
        ``node_modules`` that belongs to an outer dependency tree) stays
        exactly as the historical copy left it.
        """
        ignored = set(_VERIFY_COPY_IGNORE(src, names))
        for name in names:
            candidate = os.path.normpath(os.path.join(os.fspath(src), name))
            if candidate in excluded:
                ignored.add(name)
        return ignored

    shutil.copytree(
        repo_path,
        work,
        ignore=_ignore,
        symlinks=False,
        copy_function=copy_function,
    )

    for node_modules in node_modules_dirs:
        shutil.copytree(
            node_modules,
            work / node_modules.relative_to(repo_path),
            ignore=_VERIFY_COPY_IGNORE,
            symlinks=True,
            copy_function=copy_function,
        )
    return work


def scratch_base_path() -> Path:
    """Writable scratch base, configurable for machines with a larger temp disk."""
    env = os.environ.get("SCHOOL_VERIFY_SCRATCH", "").strip()
    return Path(env) if env else Path(tempfile.gettempdir())


def _find_nix() -> Optional[str]:
    """Locate nix on PATH or in the standard Determinate Nix path."""
    which = shutil.which("nix")
    if which:
        return which
    determinate = Path("/nix/var/nix/profiles/default/bin/nix")
    return str(determinate) if determinate.exists() else None


def _skipped_verdict(cmd: str, reason: str) -> dict:
    """Return a visible non-pass when verification cannot be safely executed."""
    failures = [{"cmd": cmd, "exit": None, "stderr": reason}]
    if os.environ.get("VERIFY_GATE_STRICT") == "1":
        failures[0]["stderr"] += (
            "\n[VERIFY_GATE_STRICT] Escalation: verification could not run, "
            "so this issue cannot pass."
        )
        return {
            "passed": False, "skipped": False, "strict_escalated": True,
            "failures": failures, "ran": 0, "results": [],
            "telemetry": {"shell_starts": 0, "commands": 0, "copied_bytes": 0},
        }
    return {
        "passed": False, "skipped": True, "failures": failures, "ran": 0,
        "results": [],
        "telemetry": {"shell_starts": 0, "commands": 0, "copied_bytes": 0},
    }


def _flake_ref(flake_path: Path) -> Path:
    """Return the directory-form flake reference `nix develop` accepts."""
    flake_path = Path(flake_path)
    if flake_path.is_file():
        return flake_path.parent
    if (flake_path / "flake.nix").exists():
        return flake_path
    return flake_path / "flake.nix"


#: Flake output attributes that may hold a repo's verification shell, in
#: preference order. The gate used to hardcode ``#verifyShell``, so a repo
#: whose flake names its shell anything else (``devShells.verify``, the shape
#: used by sound-royale-ny) made nix fail with "does not provide attribute" --
#: the check never ran, and the non-zero exit surfaced as a CRITICAL
#: ``verify_failed`` that rejected the issue on its merits. One hardcoded
#: attribute name failed 100% of the time for every repo not named exactly
#: that.
VERIFY_SHELL_CANDIDATES = ("verifyShell", "verify", "checks", "check")

#: ``devShells.<name>`` / ``devShell.<name>`` assignments in a flake. The
#: optional ``${...}`` segment covers the ``devShells.${system}.verifyShell``
#: shape that school-core's own flake uses.
_DEV_SHELL_RE = re.compile(
    r"\bdevShells?(?:\.\$\{[^}]*\})?\.(?P<name>[A-Za-z_][A-Za-z0-9_'-]*)\s*="
)


def _flake_text(flake_path: Path) -> str:
    """The flake's own source, or "" when it cannot be read."""
    flake_file = Path(flake_path)
    if flake_file.is_dir():
        flake_file = flake_file / "flake.nix"
    try:
        return flake_file.read_text(encoding="utf-8")
    except OSError:
        return ""


def _flake_dev_shells(flake_path: Path) -> list[str]:
    """Names of the development shells the flake's own source declares.

    A textual scan, deliberately: evaluating the flake to list its outputs
    needs the network (nixpkgs) and turns a cheap local read into a slow,
    network-dependent step. The scan only needs to find the ASSIGNMENT, so a
    shell defined in a helper function is still found by name.
    """
    names: list[str] = []
    for match in _DEV_SHELL_RE.finditer(_flake_text(flake_path)):
        name = match.group("name")
        if name not in names:
            names.append(name)
    return names


def _resolve_verify_shell_attr(flake_path: Path) -> str:
    """The flake output attribute that holds this repo's verification shell.

    Always returns an attribute. When the flake declares no ``devShells.<name>``
    this scan can read, the legacy ``verifyShell`` is used: a flake may build
    its shells from a helper (flake-utils' eachDefaultSystem) without naming
    them textually, and skipping such a repo would silence its checks.
    """
    shells = _flake_dev_shells(flake_path)
    for candidate in VERIFY_SHELL_CANDIDATES:
        if candidate in shells:
            return candidate
    if shells:
        # No verify-shaped shell, but the flake DOES declare one: use it
        # rather than inventing an attribute nix will reject.
        return shells[0]
    return VERIFY_SHELL_CANDIDATES[0]


def _yaml_load(path: Path) -> dict:
    """Parse YAML faithfully; missing parser must not change command semantics."""
    text = path.read_text()
    # Try JSON first (JSON is a subset of YAML, and many manifests are JSON)
    try:
        return json.loads(text) or {}
    except json.JSONDecodeError:
        pass
    # Fall back to PyYAML for non-JSON YAML files
    try:
        import yaml  # type: ignore
    except ImportError:
        return {}
    return yaml.safe_load(text) or {}


def freeze_verification_contract(repo_path: Path) -> dict:
    """Supervisor-only snapshot. Call before giving the candidate any tools."""
    root = Path(repo_path)
    _validate_copy_symlinks(root)
    files = {}
    for name in ALLOWED_CONFIG_NAMES:
        for path in root.rglob(name):
            rel = path.relative_to(root)
            if any(part in {".git", "node_modules", ".venv", "venv", ".envit"} for part in rel.parts):
                continue
            files[str(rel)] = hashlib.sha256(path.read_bytes()).hexdigest()
    return {"commands": copy.deepcopy(_discover_commands(root, None)), "files": files}


def run_verify_gate(
    repo_path: Path,
    project_verify: Optional[Path] = None,
    flake_path: Path | None = None,
    timeout: int = 300,
    diff_text: str = "",
    trusted_contract: Optional[dict] = None,
) -> dict:
    """Run each declared check in a fresh copy inside a network-denied OS sandbox.

    diff_text is retained for caller compatibility but never narrows checks.
    A crew supplies trusted_contract frozen before candidate tool access.
    Policy-file changes require a separate supervisor review, not auto-pass.
    """
    repo_path = Path(repo_path)
    try:
        _validate_copy_symlinks(repo_path)
    except (OSError, RuntimeError, ValueError) as exc:
        return _skipped_verdict("(copy)", f"Unsafe repository symlink: {exc}")

    flake_path = Path(flake_path) if flake_path else Path.cwd()
    # Response prose is candidate-controlled, never a verification selector.
    # Crew callers freeze this list from the supervisor checkout before launch.
    try:
        if trusted_contract is not None:
            current = freeze_verification_contract(repo_path)
            if current["files"] != trusted_contract["files"]:
                raise ValueError("candidate changed verification policy files; supervisor review required")
            commands = copy.deepcopy(trusted_contract["commands"])
        else:
            # No supervisor-frozen contract: an UNRUNNABLE gate, not a failed
            # one. Never discover commands from the candidate's repo (that is
            # candidate self-verification), but do not manufacture a hard
            # "verified-failed" verdict either — that turned every unrunnable
            # direct/manual gate into a CRITICAL build finding and zeroed the
            # adversarial score. Report the soft-skip the callers already
            # surface loudly (bridge log, director finding). The GATE keeps its
            # visible non-pass; acceptance fail-closes on it independently —
            # `verification_skipped` is a blocking class in
            # src/core/acceptance.py, so a skipped gate refuses acceptance by
            # DEFAULT and VERIFY_GATE_STRICT only escalates the SEVERITY.
            return _skipped_verdict(
                "(contract)",
                "No frozen verification contract — candidate cannot self-verify. "
                "Supervisor must freeze contract before candidate runs.",
            )
        if not isinstance(commands, list):
            raise ValueError("verify commands must be a list")
        for command in commands:
            if not isinstance(command, dict):
                raise ValueError("verify entry must be an object")
            for key in ("cmd", "cwd"):
                value = command.get(key, "." if key == "cwd" else None)
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"verify {key} must be a nonempty string")
                command[key] = value
            cwd = (repo_path / command["cwd"]).resolve()
            cwd.relative_to(repo_path.resolve())
    except (OSError, TypeError, ValueError, KeyError, AttributeError) as exc:
        result = _skipped_verdict("(manifest)", f"Invalid verification contract: {exc}")
        result.update(skipped=False, strict_escalated=True)
        return result
    if not commands:
        return _skipped_verdict("(discovery)", "No typecheck/test/lint commands discovered in repo.")

    nix_bin = _find_nix()
    if nix_bin is None:
        return _skipped_verdict("(nix)", "Nix not found — verify gate SKIPPED.")
    sandbox_bin = sandbox_exec_path()
    if sandbox_bin is None:
        return _skipped_verdict(
            "(sandbox)",
            "OS sandbox unavailable — verification SKIPPED; commands were not run. "
            "macOS sandbox-exec is required.",
        )

    flake_ref = _flake_ref(flake_path)
    if not Path(flake_ref).exists() and not (Path(flake_path) / "flake.nix").exists():
        return _skipped_verdict("(flake)", f"No flake.nix found at {flake_path} — verify gate SKIPPED.")

    verify_shell = _resolve_verify_shell_attr(flake_path)

    scratch_base = scratch_base_path()
    scratch_base.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="school-verify-", dir=str(scratch_base)))
    try:
        work = scratch / "repo"
        isolated_home, isolated_tmp = scratch / "home", scratch / "tmp"
        isolated_home.mkdir()
        isolated_tmp.mkdir()
        sandbox_profile = write_sandbox_profile(
            scratch / "verify.sb",
            writable_paths=[scratch],
            allow_network=False,
            confine_reads=True,
            readable_paths=list(VERIFY_READABLE_PATHS),
        )
        copied_bytes = 0

        def copy_file(src, dst, *, follow_symlinks=True):
            nonlocal copied_bytes
            try:
                copied_bytes += max(0, Path(src).stat().st_size)
            except OSError:
                pass
            return shutil.copy2(src, dst, follow_symlinks=follow_symlinks)

        if _has_node_modules(repo_path):
            size = _node_modules_measure(repo_path)
            if size < 500 * 1024 * 1024:
                sys.stderr.write(
                    f"[verify_gate] node_modules will be copied ({size / 1024 / 1024:.1f} MiB)\n"
                )
            else:
                return _skipped_verdict(
                    "(node_modules)",
                    "Dependencies exceed the 500 MiB isolated-copy limit (500MB).",
                )

        try:
            _copy_repo_to_scratch(repo_path, work, copy_function=copy_file)
        except UnsafeDependencyTree as exc:
            # A dependency tree contains an ABSOLUTE link that would keep
            # pointing at the shared cached clone. Fail CLOSED: a visible
            # skipped verification, never a copy that reaches back into the
            # source. Only this specific condition is downgraded -- an
            # unrelated copy failure (disk full, permissions) must keep
            # propagating so it surfaces as a gate ERROR, not a soft skip.
            return _skipped_verdict("(copy)", f"Unsafe dependency tree: {exc}")
        # TOCTOU fix: verify hashes on copied files, not before copy.
        # A candidate could modify files between the pre-copy hash check
        # and the actual copy. Re-verify on the copied files.
        if trusted_contract is not None:
            for rel_path, expected_hash in trusted_contract["files"].items():
                copied_file = work / rel_path
                if not copied_file.exists():
                    result = _skipped_verdict(
                        "(toctou)",
                        f"Copied file missing: {rel_path}",
                    )
                    result.update(skipped=False, strict_escalated=True)
                    return result
                actual_hash = hashlib.sha256(copied_file.read_bytes()).hexdigest()
                if actual_hash != expected_hash:
                    result = _skipped_verdict(
                        "(toctou)",
                        f"Copied file hash mismatch: {rel_path}",
                    )
                    result.update(skipped=False, strict_escalated=True)
                    return result
        failures, results = [], []
        for command in commands:
            cwd = (work / command["cwd"]).resolve()
            try:
                cwd.relative_to(work.resolve())
            except ValueError:
                failures.append({"cmd": command["cmd"], "exit": None, "stderr": "cwd escapes scratch"})
                continue
            # The parent owns status. No candidate stdout is parsed as evidence.
            env_args = [sandbox_bin, "-f", str(sandbox_profile), "/usr/bin/env", "-i",
                        f"HOME={isolated_home}", f"TMPDIR={isolated_tmp}", f"TMP={isolated_tmp}",
                        f"npm_config_userconfig={isolated_home / '.npmrc'}", "CI=1"]
            # Expand only Nix's PATH. All other values are shell literals.
            path_assignment = "PATH=" + shlex.quote(str(work / "node_modules" / ".bin")) + ':"$PATH"'
            shell = "exec " + " ".join(map(shlex.quote, env_args)) + " " + path_assignment
            # Use absolute path for timeout to prevent candidate shim bypass.
            # A candidate-controlled node_modules/.bin/timeout could exit 0
            # without running the check. If timeout is not available (e.g.,
            # macOS), run the command directly — the subprocess timeout will
            # still kill it if it takes too long.
            timeout_bin = shutil.which("timeout")
            if timeout_bin is not None:
                shell += " " + " ".join(map(shlex.quote, [
                    timeout_bin, f"{int(timeout)}s", "/bin/bash", "-c", command["cmd"]]))
            else:
                shell += " " + " ".join(map(shlex.quote, [
                    "/bin/bash", "-c", command["cmd"]]))
            argv = [nix_bin, "develop", f"{flake_ref}#{verify_shell}", "--command",
                    "/bin/bash", "-c", shell]
            started = time.monotonic()
            try:
                result = subprocess.run(argv, cwd=str(cwd), capture_output=True,
                                        text=True, timeout=timeout + 30, check=False)
                exit_code = result.returncode
                output = (result.stdout or "") + (result.stderr or "")
            except subprocess.TimeoutExpired:
                exit_code, output = 124, "verify command timed out"
            except OSError as exc:
                exit_code, output = None, str(exc)
            status = "pass" if exit_code == 0 else "fail"
            results.append({"name": command.get("name") or command["cmd"],
                            "cmd": command["cmd"], "exit": exit_code,
                            "status": status, "duration_s": time.monotonic() - started})
            if status != "pass":
                failures.append({"cmd": command["cmd"], "exit": exit_code,
                                 "stderr": output[-1500:] or "verify command failed"})
        return {"passed": not failures and len(results) == len(commands),
                "failures": failures, "ran": len(results), "results": results,
                "telemetry": {"shell_starts": len(results), "commands": len(results),
                              "copied_bytes": copied_bytes}}

    finally:
        shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd()
    result = run_verify_gate(path)
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["passed"] else 1)
