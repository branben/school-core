"""Guards for the live suite's budgets.

school-core-gadn: the repo-wide `pytest.ini` timeout of 60s killed the live
golden-path run inside a socket read, so AC-4 was unreachable without knowing
two undocumented overrides.

school-core-q49d: the live suite's default token budget of 800 truncated the
implement phase (finish=length) before the model could emit a tool call.

These guards are deliberately NOT live-marked: the whole point is to fail
during the hermetic suite, before a live run is silently killed or silently
truncated. Each expected value is derived from the transport's own
configuration, never hand-written, so it cannot drift from the code that
actually runs.
"""
from __future__ import annotations

import importlib.util
import inspect
import math
from pathlib import Path

from src.tools.omni_relay import OmniRouteTransport

_LIVE_FILE = Path(__file__).parent / "test_live_golden_path.py"


def _load_live_module():
    """Load the live test module by path (independent of pytest import mode)."""
    spec = importlib.util.spec_from_file_location("_live_golden_path_under_test", _LIVE_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_LIVE = _load_live_module()


def test_live_suite_timeout_exceeds_one_phase_worst_case():
    """A phase must be able to use its whole worst-case budget and still finish."""
    params = inspect.signature(OmniRouteTransport.__init__).parameters
    worst_case = float(params["timeout"].default) * int(params["max_tool_turns"].default)
    assert _LIVE.LIVE_TIMEOUT_S > worst_case, (
        f"live timeout {_LIVE.LIVE_TIMEOUT_S}s does not exceed one phase's "
        f"worst case {worst_case}s — the default invocation would kill the run"
    )


def test_live_tests_carry_a_timeout_marker():
    """Removing the marker silently reinstates the 60s kill. Fail loudly instead."""
    marks = list(getattr(_LIVE, "pytestmark", []))
    names = [getattr(m, "name", None) for m in marks]
    assert "timeout" in names, (
        f"live tests lost their timeout marker (markers seen: {names}) — "
        f"the repo-wide pytest.ini timeout would kill the run"
    )


def test_live_suite_token_budget_is_above_the_floor():
    """The truncation bug (finish=length at 800) must not be able to come back."""
    assert _LIVE.LIVE_MAX_TOKENS >= _LIVE.LIVE_TOKEN_FLOOR, (
        f"live token budget {_LIVE.LIVE_MAX_TOKENS} is below the floor "
        f"{_LIVE.LIVE_TOKEN_FLOOR} — the implement phase would truncate "
        f"(finish=length) before emitting a tool call"
    )


def test_live_token_floor_matches_the_transport_default():
    """The floor is the transport's own default, not a number someone invented."""
    params = inspect.signature(OmniRouteTransport.__init__).parameters
    assert _LIVE.LIVE_TOKEN_FLOOR == int(params["max_tokens"].default)


def test_live_timeout_is_derived_not_hand_written():
    """The budget must track the transport's config if that config changes."""
    params = inspect.signature(OmniRouteTransport.__init__).parameters
    worst_case = float(params["timeout"].default) * int(params["max_tool_turns"].default)
    assert _LIVE.LIVE_TIMEOUT_S == math.ceil(worst_case * 1.25)
