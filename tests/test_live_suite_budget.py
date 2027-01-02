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

from src.tools.omni_relay import OmniRouteTransport, resolve_max_tool_turns

_LIVE_FILE = Path(__file__).parent / "test_live_golden_path.py"


def _load_live_module():
    """Load the live test module by path (independent of pytest import mode).

    With the reachability probes DISABLED for the duration of the load. The
    module evaluates `@pytest.mark.skipif(not _omniroute_reachable(), ...)` at
    import time and each probe opens a real connection to the gateway; these
    budget guards are deliberately hermetic, and a gateway that accepts the
    connection but never answers stalls collection for the probe's whole
    timeout (greptile P2, #212). The probe's RESULT is irrelevant here -- a
    budget guard only needs the module's constants -- so it is stubbed out
    rather than waited on.
    """
    import urllib.request

    real_urlopen = urllib.request.urlopen

    def _refuse_network(*args, **kwargs):
        raise OSError("network access is disabled while loading the live module")

    spec = importlib.util.spec_from_file_location("_live_golden_path_under_test", _LIVE_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    urllib.request.urlopen = _refuse_network
    try:
        spec.loader.exec_module(module)
    finally:
        urllib.request.urlopen = real_urlopen
    return module


_LIVE = None

def setup_module(module):
    global _LIVE
    _LIVE = _load_live_module()


def test_live_suite_timeout_exceeds_one_phase_worst_case():
    """A phase must be able to use its whole worst-case budget and still finish."""
    params = inspect.signature(OmniRouteTransport.__init__).parameters
    worst_case = float(params["timeout"].default) * int(resolve_max_tool_turns())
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


def _whole_run_worst_case_s() -> float:
    """The seconds one full live run is allowed to take, read from the code.

    The marker is a WHOLE-TEST cutoff, while `run_all_phases` walks every phase
    and re-walks the sequence up to `max_retries` times -- so a budget sized for
    one phase kills a slow run before it can report its result (greptile P2,
    #212). Derived from both objects' own defaults, never hand-written.
    """
    from src.crew.phase_orchestrator import PHASES, PhaseOrchestrator

    params = inspect.signature(OmniRouteTransport.__init__).parameters
    per_phase = (
        float(params["timeout"].default) * int(resolve_max_tool_turns())
    )
    attempts = int(inspect.signature(PhaseOrchestrator.__init__).parameters[
        "max_retries"].default)
    return per_phase * len(PHASES) * attempts


def test_live_timeout_is_derived_not_hand_written():
    """The budget must track the transport's config if that config changes."""
    assert _LIVE.LIVE_TIMEOUT_S == math.ceil(_whole_run_worst_case_s() * 1.25)


def test_live_timeout_marker_covers_a_whole_run():
    """A marker sized for ONE phase kills a run that is merely slow, not hung."""
    needed = _whole_run_worst_case_s()
    assert _LIVE.LIVE_TIMEOUT_S >= needed, (
        f"LIVE_TIMEOUT_S={_LIVE.LIVE_TIMEOUT_S}s is a whole-test marker but one "
        f"run can need {needed}s; the run would be killed before it could "
        f"report its result (greptile P2, #212)"
    )


def test_loading_the_live_module_opens_no_socket(monkeypatch):
    """Collecting the offline budget guards must not contact the gateway.

    The live module evaluates `@pytest.mark.skipif(not _omniroute_reachable(),
    ...)` at import time and each probe opens a real connection; a gateway that
    accepts but never answers stalls collection for the probe's whole timeout
    (greptile P2, #212).
    """
    import urllib.request

    calls: list = []

    def _record(*args, **kwargs):
        calls.append(args)
        raise OSError("blocked")

    monkeypatch.setattr(urllib.request, "urlopen", _record)

    _load_live_module()

    assert calls == [], (
        f"loading the live test module opened {len(calls)} connection(s) to the "
        f"gateway; the offline budget guards must be hermetic"
    )


def test_live_suite_measures_a_route_the_crew_actually_serves():
    """The live suite must drive the CREW's route, not a private slug.

    Measured 2027-01-01 on origin/main: the live golden path failed every phase
    with the relay's own tool-loop guard on `nous/upstage/solar-mini-4-5:free`
    -- and that slug appears NOWHERE in `src/`, `scripts/` or `.github/`. It is
    this suite's own hardcoded pin, and the suite builds its own transport from
    it and injects that transport into the orchestrator, so it BYPASSES the
    crew's route selection entirely.

    The cost is a false verdict in both directions: the crew's real route
    (`auto/best-free`, the SAFE_DEFAULT_COMBO and four roles' assignment) was
    never measured, and a route the crew never uses was reported as a live
    failure. A green live suite then says nothing about what the crew serves.

    This guard is deliberately hermetic: it compares the suite's DEFAULT to the
    crew's own candidate pool, with no gateway contact. The env override
    (`OMNIROUTE_WIRING_MODEL`) is untouched -- it is how a specific slug gets
    measured on purpose -- but the DEFAULT must be a route the crew can pick.
    """
    from src.crew.executor import COMBO_MAP
    from src.core.router_experience import combo_candidates_from

    pool = set(combo_candidates_from(COMBO_MAP))
    default_model = getattr(_LIVE, "LIVE_WIRING_MODEL_DEFAULT", None)

    assert default_model is not None, (
        "the live suite has no crew-derived default model: it pins a literal "
        "slug that the crew's own route selection never produces, so a live "
        "run measures a route the crew does not serve"
    )
    assert default_model in pool, (
        f"the live suite defaults to {default_model!r}, which is NOT in the "
        f"crew's candidate pool {sorted(pool)} -- a live run would measure a "
        f"route the crew can never pick"
    )
