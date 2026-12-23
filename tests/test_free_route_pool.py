"""The crew must have MORE THAN ONE live free route.

Why this test exists
--------------------
The combos the router can draw from are `combo_candidates_from(COMBO_MAP)` -
the distinct VALUES of COMBO_MAP. Measured 2026-12-22: every one of those
values was either a retired slug or the single bursty pool `auto/best-free`,
so the crew had exactly ONE live route. One 503 burst = every phase dead.

Two things were unreachable to the router even though they were healthy:
`auto/best-coding` and `openrouter/auto` (ledger verdict=ok, tool-call
probes answered) had recorded experience in `data/router_experience.json`
but were not in the candidate pool - and `RouterExperience.record_outcome`
DROPS outcomes for combos outside the pool, so their experience could never
grow either. The NVIDIA NIM route (reconnected 2026-12-22, tool-call probe
answered) was absent from both the pool and the ledger.

These tests are hermetic: the ledger is a tmp file, never the operator's.
"""
import json
import os as _os

from src.crew.executor import COMBO_MAP, _is_retired, filter_healthy_combos
from src.core.router_experience import combo_candidates_from

#: Free routes observed to answer a TOOL-CALL request (not prose) on
#: 2026-12-21/22 against the local gateway.
REQUIRED_FREE_ROUTES = [
    "auto/best-coding",
    "openrouter/auto",
    "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b",
    "nvidia/nvidia/nemotron-3-ultra-550b-a55b",
    "nvidia/poolside/laguna-xs-2.1",
    "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b",
    "groq/qwen3.8-27b",
]


def _pool() -> list:
    """Combos the crew can actually select (a2a/ is an agent protocol, not a model route)."""
    return [c for c in combo_candidates_from(COMBO_MAP) if not c.startswith("a2a/")]


def test_required_free_routes_are_in_the_candidate_pool():
    """Every healthy, tool-capable free route must be selectable by the router."""
    pool = _pool()
    missing = [c for c in REQUIRED_FREE_ROUTES if c not in pool]
    assert not missing, (
        f"these free routes are NOT selectable by the crew: {missing} (pool={pool})"
    )


def test_pool_keeps_at_least_two_live_routes_when_known_bad_retire(tmp_path):
    """The comparator: even after the known-bad slugs retire, >=2 routes must remain.

    Before the fix this pool collapsed to a single route, so one bursty
    provider took the whole crew down with it.
    """
    ledger = {
        "auto/best-free": {"verdict": "retired"},
        "agy/gemini-3.5-flash-high": {"verdict": "retired"},
        "agy/claude-sonnet-4-6": {"verdict": "retired"},
        "mistral/mistral-small-latest": {"verdict": "retired"},
        "mistral/codestral-latest": {"verdict": "retired"},
    }
    ledger_path = tmp_path / "ledger.json"
    ledger_path.write_text(json.dumps(ledger))
    _os.environ["MODEL_PROBE_LEDGER"] = str(ledger_path)
    try:
        live = [c for c in filter_healthy_combos(_pool()) if not _is_retired(c, ledger)]
    finally:
        _os.environ.pop("MODEL_PROBE_LEDGER", None)
    assert len(live) >= 2, (
        f"the crew is down to {len(live)} live route(s) {live} - one provider "
        f"outage takes every phase with it"
    )
