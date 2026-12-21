#!/usr/bin/env python3
"""test_inner_loop_e2e.py — End-to-end integration test for the inner loop.

Exercises the core components: tools, retry loop, budget, review,
run record, and phase prompts in a simulated inner loop.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest


def test_tools_read_and_search(tmp_path):
    """Tools can read files and search in a temp repo."""
    (tmp_path / "hello.py").write_text("def hello():\n    return 'world'\n")
    (tmp_path / "test_hello.py").write_text("def test_hello():\n    assert True\n")

    from src.tools.omni_relay_tools import ToolRegistry
    tools = ToolRegistry(root=tmp_path, read_only=True)
    assert "read_file" in tools.names
    assert "apply_patch" not in tools.names

    content = tools.call("read_file", {"path": "hello.py"})
    assert "def hello" in content

    search_result = tools.call("search", {"pattern": "def hello"})
    assert "hello.py" in search_result


def test_tools_apply_patch(tmp_path):
    """apply_patch works in read_write mode."""
    (tmp_path / "hello.py").write_text("def hello():\n    return 'world'\n")
    import subprocess
    subprocess.run(["git", "init"], cwd=str(tmp_path), capture_output=True)
    subprocess.run(["git", "add", "."], cwd=str(tmp_path), capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(tmp_path), capture_output=True)

    from src.tools.omni_relay_tools import ToolRegistry
    tools = ToolRegistry(root=tmp_path, read_only=False)
    assert "apply_patch" in tools.names

    patch = """--- a/hello.py
+++ b/hello.py
@@ -1,2 +1,2 @@
 def hello():
-    return 'world'
+    return 'universe'
"""
    result = tools.call("apply_patch", {"patch": patch})
    import json
    data = json.loads(result)
    assert data["success"] is True

    content = (tmp_path / "hello.py").read_text()
    assert "universe" in content


def test_retry_loop_basic():
    """RetryLoop runs phases and retries on failure."""
    from src.crew.retry_loop import RetryLoop, PhaseResult

    loop = RetryLoop(max_retries=2)
    attempt_count = [0]

    def phase_fn():
        attempt_count[0] += 1
        if attempt_count[0] == 1:
            raise ValueError("first attempt fails")
        return PhaseResult(phase="implement", success=True)

    result = loop.run_with_retry("implement", phase_fn)
    assert result.success is True
    assert attempt_count[0] == 2


def test_budget_enforcement():
    """Budget envelope enforces limits."""
    from src.crew.budget_envelope import BudgetEnvelope, BudgetExhausted

    env = BudgetEnvelope(total_budget=1000)
    env.charge("implement", 500)
    assert env.total_used == 500

    with pytest.raises(BudgetExhausted):
        env.charge("implement", 600)


def test_review_criteria():
    """Review criteria scoring works."""
    from src.crew.review_criteria import create_review_result

    r = create_review_result(
        compiles=True, tests_pass=True, security_clean=True,
        matches_spec=True, style_clean=True, new_tests=True,
    )
    assert r.passed is True
    assert r.quality_score == 1.0


def test_run_record():
    """Run record captures phases."""
    import os
    from src.crew.run_record import RunRecorder

    d = tempfile.mkdtemp()
    rec = RunRecorder(output_dir=os.path.join(d, "records"))
    rec.start_run(bead_id="e2e-test")
    rec.record_phase("prime", success=True, tokens_in=100, tokens_out=50)
    final = rec.finalize_run(success=True)
    assert final.total_tokens == 150
    assert final.success is True


def test_phase_prompts():
    """Phase prompts are available for all phases."""
    from src.crew.phase_prompts import get_phase_prompt, get_phase_tools
    from src.crew.phase_orchestrator import PHASES

    # Derive from the orchestrator's PHASES so a new phase cannot ship
    # without a prompt. A hand-written list here let 'pr' ship with no
    # prompt at all — it looped tools until the turn budget and failed
    # every live run while this test stayed green.
    for phase in PHASES:
        prompt = get_phase_prompt(phase)
        assert len(prompt) > 100, f"phase '{phase}' has no substantive prompt"
        assert "## Finishing" in prompt, f"phase '{phase}' lacks the Finishing block"
        tools = get_phase_tools(phase)
        assert "read_file" in tools


def test_secret_scanning():
    """Secret scanning redacts sensitive content."""
    from src.tools.omni_relay_tools import _redact_secrets, _is_secret_file

    assert _is_secret_file(".env") is True
    assert _is_secret_file("hello.py") is False

    text = "api_key = sk-abcdefghijklmnopqrstuvwxyz"
    redacted = _redact_secrets(text)
    assert "sk-" not in redacted or "REDACTED" in redacted


def test_context_dedup():
    """Context dedup removes duplicates."""
    from src.core.context_dedup import dedup_context_parts

    parts = ["hello world foo", "hello world foo", "bar baz qux"]
    result = dedup_context_parts(parts)
    assert len(result) == 2


def test_test_framework_detection():
    """Test framework detection works."""
    from src.crew.test_framework import detect_test_framework

    fw = detect_test_framework(Path("."))
    assert fw == "pytest"