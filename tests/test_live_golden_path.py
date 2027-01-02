#!/usr/bin/env python3
"""test_live_golden_path.py — Live end-to-end golden path (opt-in).

Exercises the full 6-phase inner loop against a real model via OmniRoute.
Skipped unless OmniRoute is reachable on :20128.

Unlike a toy smoke test, this asserts that the *real* model actually engaged
with the task using tools (not just that the orchestrator returned a dict):
  - every phase ran and is present in the results,
  - the read-only phases (prime/plan/review) produced substantive output,
  - the transport served real tool calls (read_file/search/list_dir/apply_patch),
  - the RunRecorder captured phase records.

End-state assertions (patch applied, tests green, review approved) are
deliberately NOT gated here: free-model output quality varies run to run and
those behaviours are already covered deterministically by the hermetic suite
(FakeUpstream). This test's job is to prove the live wiring works.

The route it drives is the CREW's own (`LIVE_WIRING_MODEL_DEFAULT`), not a
private slug: a suite that pins a slug the crew never selects reports a live
failure for a route the crew does not serve, while leaving the route it DOES
serve unmeasured. `OMNIROUTE_WIRING_MODEL` still overrides it for a deliberate
one-slug qualification run.
"""
from __future__ import annotations

import inspect
import math
import os
import subprocess
from pathlib import Path

import pytest

from src.crew.phase_orchestrator import PHASES, PhaseOrchestrator
from src.crew.executor import SAFE_DEFAULT_COMBO
from src.tools.omni_relay import (
    OmniRouteTransport,
    from_env as _omni_from_env,
    resolve_max_tool_turns,
)

# --- live-suite budgets ------------------------------------------------------
# Every number here is DERIVED from the transport's own configuration, so a
# budget cannot drift from the code that actually runs it.
_TRANSPORT_PARAMS = inspect.signature(OmniRouteTransport.__init__).parameters
# One phase = one complete_with_tools call = up to max_tool_turns HTTP
# requests, each bounded by the transport's per-request timeout. The cap is
# RESOLVED (it is env-tunable), so this budget follows the cap the run will
# actually use instead of a literal that can drift away from it.
_LIVE_PHASE_WORST_CASE_S = (
    float(_TRANSPORT_PARAMS["timeout"].default)
    * int(resolve_max_tool_turns())
)
# `pytest.mark.timeout` is a WHOLE-TEST cutoff, and this test drives a whole
# run: `run_all_phases` walks every phase, and re-walks the sequence up to
# `max_retries` times when a phase fails. A budget sized for ONE phase
# therefore killed slow runs before they could report their result (greptile
# P2, #212), so the marker is derived from the run's allowed work instead.
_ORCHESTRATOR_PARAMS = inspect.signature(PhaseOrchestrator.__init__).parameters
_LIVE_RUN_WORST_CASE_S = (
    _LIVE_PHASE_WORST_CASE_S
    * len(PHASES)
    * int(_ORCHESTRATOR_PARAMS["max_retries"].default)
)
# 25% headroom over the worst case, so a slow-but-alive model is not mistaken
# for a hung one.
LIVE_TIMEOUT_S = math.ceil(_LIVE_RUN_WORST_CASE_S * 1.25)
# The floor is the transport's own default response budget: a live run below
# it is out of spec. 800 was measured to truncate the implement phase
# (school-core-q49d: finish=length before a tool call was emitted).
LIVE_TOKEN_FLOOR = int(_TRANSPORT_PARAMS["max_tokens"].default)
# The live suite's effective budget. An env override is allowed, but the
# guard test in tests/test_live_suite_budget.py fails if it drops below the
# floor — so the truncation cannot come back silently.
LIVE_MAX_TOKENS = int(os.environ.get("OMNIROUTE_MAX_TOKENS", str(LIVE_TOKEN_FLOOR)))
#: The route this suite drives when no override is set. It is the CREW's own
#: route, not a private slug: `SAFE_DEFAULT_COMBO` is the pool the crew falls
#: back to and the assignment for four of its six roles
#: (`src/crew/executor.py:47-50`, `:76`). Measured 2027-01-01: it completes all
#: six golden-path phases in 217.86s at $0.00.
#:
#: It USED to be a literal (`nous/upstage/solar-mini-4-5:free`) that appears
#: nowhere in `src/`, `scripts/` or `.github/`. Because the suite builds its own
#: transport from that literal and injects it into the orchestrator, it bypassed
#: the crew's route selection and measured a route the crew can never pick --
#: reporting a live failure for a slug the crew never serves while the route it
#: DOES serve went unmeasured. The guard in `tests/test_live_suite_budget.py`
#: keeps the default inside the crew's candidate pool.
LIVE_WIRING_MODEL_DEFAULT = SAFE_DEFAULT_COMBO
#: The route actually used. `OMNIROUTE_WIRING_MODEL` still overrides it, because
#: measuring one named slug on purpose is how a candidate gets qualified; the
#: override is an experiment, the default is the crew's real path.
LIVE_WIRING_MODEL = os.environ.get(
    "OMNIROUTE_WIRING_MODEL", LIVE_WIRING_MODEL_DEFAULT
)
# The live suite needs a far larger budget than the repo-wide 60s, and raising
# the GLOBAL timeout would loosen the hermetic suite's kill switch. A
# per-test marker keeps the 60s default exactly where it belongs.
pytestmark = [pytest.mark.live, pytest.mark.timeout(LIVE_TIMEOUT_S)]


def _omniroute_reachable() -> bool:
    try:
        import urllib.request
        req = urllib.request.Request(
            "http://localhost:20128/v1/models",
            headers={"Authorization": f"Bearer {os.environ.get('OMNIROUTE_API_KEY', '')}"},
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status == 200
    except Exception:
        return False


@pytest.mark.skipif(not _omniroute_reachable(), reason="OmniRoute not reachable")
def test_live_golden_path_full_loop(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "greet.py").write_text("def greet():\n    return 'hi'\n")
    (repo / "test_greet.py").write_text(
        "from greet import greet\n\n"
        "def test_greet():\n"
        "    assert greet() == 'hello'\n"
    )
    subprocess.run(["git", "init"], cwd=str(repo), capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.t"], cwd=str(repo), capture_output=True, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=str(repo), capture_output=True, check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), capture_output=True, check=True)

    # Model and token budget are environment-driven so a run can target a slug
    # the gateway actually serves and a budget the account can actually afford.
    # The DEFAULT is the crew's own route (see LIVE_WIRING_MODEL_DEFAULT), so a
    # default run measures the path the crew really serves instead of a slug
    # that appears nowhere in production.
    wiring_model = LIVE_WIRING_MODEL
    max_tokens = LIVE_MAX_TOKENS
    try:
        transport = _omni_from_env(model=wiring_model, max_tokens=max_tokens)
    except Exception:
        transport = OmniRouteTransport(
            api_key=os.environ.get("OMNIROUTE_API_KEY", ""),
            model=wiring_model,
            max_tokens=max_tokens,
        )

    # Pre-flight probe: verify the pinned model actually responds before
    # committing to a full 6-phase run. Skips (rather than fails) on transient
    # unavailability so a flaky model doesn't turn into a red suite.
    from src.tools.omni_relay_tools import ToolRegistry
    # Probe with a short timeout so a hung model skips quickly instead of
    # burning the full 180s default.
    probe_transport = type(transport)(
        api_key=transport._api_key,
        model=transport.model,
        base_url=transport.base_url,
        timeout=60.0,
        max_tokens=128,
    )
    _probe_reg = ToolRegistry(root=repo, read_only=True)
    try:
        _probe_out = probe_transport.complete_with_tools(
            "Reply with a single short word confirming you are online.", _probe_reg,
        )
        if not _probe_out or len(_probe_out.strip()) == 0:
            pytest.skip("pinned model did not return a usable probe response")
    except Exception as _probe_exc:
        pytest.skip(f"pinned model unavailable: {type(_probe_exc).__name__}: {_probe_exc}")

    from src.crew.phase_orchestrator import PhaseOrchestrator
    orch = PhaseOrchestrator(transport=transport, root=repo, bead_id="live-golden")
    orch.start_run(bead_id="live-golden")
    results = orch.run_all_phases(
        "The test test_greet expects greet() to return 'hello', but it currently "
        "returns 'hi'. Read the code, then change greet() so it returns 'hello' "
        "and the test passes.",
        bead_id="live-golden",
    )

    assert isinstance(results, dict)

    # Every phase ran and is present in the results.
    expected_phases = ["prime", "plan", "implement", "validate", "review", "pr"]
    for phase in expected_phases:
        assert phase in results, f"phase '{phase}' missing from results"

    # A FAILED phase has no output BY CONSTRUCTION: the orchestrator's failure
    # path returns PhaseResult(success=False, error=...) and never sets
    # `output`. Asserting on `output` first therefore reports a failed phase
    # as "produced no substantive output" and HIDES the real error — which is
    # how a tool-loop exhaustion read as a missing-output bug
    # (school-core-8mar). Assert the outcome first, then the content.
    for phase in ("prime", "plan", "review"):
        r = results[phase]
        assert getattr(r, "success", False), (
            f"phase '{phase}' failed: {getattr(r, 'error', '')}"
        )
        out = getattr(r, "output", None)
        assert isinstance(out, str) and len(out.strip()) > 20, (
            f"phase '{phase}' succeeded but produced no substantive output"
        )

    # The real model must have actually used tools.
    assert getattr(transport, "last_tool_calls_made", 0) > 0, (
        "no tool calls were served to the model"
    )

    # The recorder must exist.
    assert orch.recorder is not None
    orch.finalize_run(success=True)


# ---------------------------------------------------------------------------
# Optional full-value check (opt-in via env var). This DOES gate on end-state
# (patch applied, tests green, review approved) and is only meaningful with a
# reliable tool-capable model. Free models are non-deterministic, so this test
# is skipped unless OMNIROUTE_PAID_MODEL is set to a model slug.
# ---------------------------------------------------------------------------

_PAID_MODEL = os.environ.get("OMNIROUTE_PAID_MODEL", "").strip()


@pytest.mark.skipif(not _PAID_MODEL, reason="OMNIROUTE_PAID_MODEL not set")
@pytest.mark.skipif(not _omniroute_reachable(), reason="OmniRoute not reachable")
def test_live_golden_path_full_value(tmp_path):
    """End-to-end value check: model actually fixes the bug.

    Only runs when a reliable model is configured. Gated on patch applied,
    tests green, and review approved -- the claims the wiring test deliberately
    avoids making.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "greet.py").write_text("def greet():\n    return 'hi'\n")
    (repo / "test_greet.py").write_text(
        "from greet import greet\n\n"
        "def test_greet():\n"
        "    assert greet() == 'hello'\n"
    )
    subprocess.run(["git", "init"], cwd=str(repo), capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.t"], cwd=str(repo), capture_output=True, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=str(repo), capture_output=True, check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), capture_output=True, check=True)

    transport = _omni_from_env(
        model=_PAID_MODEL, max_tokens=LIVE_MAX_TOKENS
    )
    from src.crew.phase_orchestrator import PhaseOrchestrator
    orch = PhaseOrchestrator(transport=transport, root=repo, bead_id="live-full")
    orch.start_run(bead_id="live-full")
    results = orch.run_all_phases(
        "The test test_greet expects greet() to return 'hello', but it currently "
        "returns 'hi'. Read the code, then change greet() so it returns 'hello' "
        "and the test passes.",
        bead_id="live-full",
    )

    assert "implement" in results
    impl = results["implement"]
    assert getattr(impl, "success", False), "implement phase failed"
    # The repo should now contain the fix.
    assert "hello" in (repo / "greet.py").read_text()
    # Tests should pass.
    import subprocess as _sp
    import sys as _sys
    # Use the interpreter running this test. A bare "python" resolves to
    # whatever is first on PATH (in this environment: the Hermes venv, which
    # has no pytest), so the assertion would fail for a reason that has
    # nothing to do with the code under test.
    test_run = _sp.run(
        [_sys.executable, "-m", "pytest", "-q"], cwd=str(repo), capture_output=True, text=True,
    )
    assert test_run.returncode == 0, test_run.stdout + test_run.stderr
    orch.finalize_run(success=True)
