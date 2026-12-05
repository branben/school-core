#!/usr/bin/env python3
"""test_framework.py — Auto-detect test framework and generate run command.

Scans a repository to determine which test framework is used and
returns the appropriate command to run tests.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional


def detect_test_framework(root: Path | str) -> str:
    """Detect the test framework used in a repository.

    Returns one of: pytest, jest, vitest, mocha, go, cargo, none.
    """
    root = Path(root)
    if not root.exists():
        return "none"

    # Check for Python pytest
    if (root / "pytest.ini").exists() or (root / "pyproject.toml").exists():
        if _has_pytest_config(root):
            return "pytest"
    if (root / "setup.cfg").exists():
        content = (root / "setup.cfg").read_text(errors="replace")
        if "pytest" in content:
            return "pytest"

    # Check for package.json (JS/TS)
    pkg_json = root / "package.json"
    if pkg_json.exists():
        try:
            import json
            pkg = json.loads(pkg_json.read_text())
            deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
            scripts = pkg.get("scripts", {})
            if "vitest" in deps:
                return "vitest"
            if "jest" in deps:
                return "jest"
            if "mocha" in deps:
                return "mocha"
            # Check scripts
            for script in scripts.values():
                if "vitest" in script:
                    return "vitest"
                if "jest" in script:
                    return "jest"
                if "mocha" in script:
                    return "mocha"
        except (json.JSONDecodeError, OSError):
            pass

    # Check for Go
    if (root / "go.mod").exists():
        return "go"

    # Check for Rust
    if (root / "Cargo.toml").exists():
        return "cargo"

    # Check for Python test files
    for f in root.rglob("test_*.py"):
        return "pytest"
    for f in root.rglob("*_test.py"):
        return "pytest"

    return "none"


def _has_pytest_config(root: Path) -> bool:
    """Check if pyproject.toml has pytest config."""
    pyproject = root / "pyproject.toml"
    if pyproject.exists():
        content = pyproject.read_text(errors="replace")
        if "pytest" in content or "[tool.pytest" in content:
            return True
    # Check for conftest.py
    if (root / "conftest.py").exists():
        return True
    if (root / "tests" / "conftest.py").exists():
        return True
    return False


def get_test_command(
    root: Path | str,
    framework: str | None = None,
    test_path: str | None = None,
) -> list[str]:
    """Generate the command to run tests.

    Args:
        root: Repository root.
        framework: Override auto-detection.
        test_path: Specific test file or directory.

    Returns:
        Command as a list of strings.
    """
    if framework is None:
        framework = detect_test_framework(root)

    root = Path(root)
    target = test_path or "tests/"

    commands = {
        "pytest": ["python3", "-m", "pytest", "-q", target],
        "jest": ["npx", "jest", target],
        "vitest": ["npx", "vitest", "run", target],
        "mocha": ["npx", "mocha", target],
        "go": ["go", "test", "./..."],
        "cargo": ["cargo", "test"],
    }

    return commands.get(framework, ["echo", "no test framework detected"])