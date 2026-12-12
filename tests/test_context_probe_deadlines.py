"""Guard tests for the context-probe deadlines.

Two unbounded waits stacked up in ``enrich_prompt``:

1. ``pool.map`` has **no deadline**. One stuck probe blocked every caller
   forever (measured: the school-core suite aborted at 87%, exit 1, with
   ``concurrent/futures/_base.py:449 result()`` -> ``waiter.acquire()``).
2. The Serena probe compounded it. ``_serena_context`` starts a **fresh MCP
   server per candidate symbol**, so the per-call timeout multiplied by the
   candidate count -- 3 candidates x ~85s.

The contract in the ``enrich_prompt`` docstring is "non-blocking by design"
and "returns empty string on any failure". These tests pin that contract:

- a probe that never returns must not block ``enrich_prompt``;
- a slow probe must not multiply the budget across candidates;
- probes still run in parallel and still render in a deterministic order
  (guarded separately in ``test_context_packet_cache.py``).

Time budgets here are wall-clock assertions against a generous ceiling, so a
loaded CI box does not turn these into flakes.
"""

import threading
import time

import src.core.context_orchestrator as context
import src.tools.serena_adapter as serena_adapter


def test_enrich_prompt_returns_when_a_probe_never_finishes(monkeypatch, tmp_path):
    """A hung probe must not block enrich_prompt."""
    release = threading.Event()

    def hung_probe(*args, **kwargs):
        release.wait(15)
        return None

    monkeypatch.setattr(context, "_serena_context", hung_probe)
    monkeypatch.setattr(context, "_cocoindex_context", lambda *a, **k: "coco")
    monkeypatch.setattr(context, "_engram_context", lambda *a, **k: None)
    monkeypatch.setattr(context, "CONTEXT_POOL_DEADLINE_S", 1.0, raising=False)

    try:
        started = time.monotonic()
        result = context.enrich_prompt(
            domain="python-testing",
            prompt="Write tests for the widget service",
            vault_path=tmp_path,
            repo_path=tmp_path,
        )
        elapsed = time.monotonic() - started
    finally:
        # Let the stuck worker thread exit so it cannot delay suite teardown.
        release.set()

    assert elapsed < 6, f"enrich_prompt blocked for {elapsed:.1f}s on a hung probe"
    assert "coco" in result, "probes that did finish must still be used"


def test_serena_probe_budget_stops_the_candidate_loop(monkeypatch, tmp_path):
    """The per-call timeout must not multiply across candidate symbols."""
    calls = []

    def slow_find_symbol(name, project_path=None, **kwargs):
        calls.append(name)
        time.sleep(1.0)
        return None

    monkeypatch.setattr(serena_adapter, "serena_available", lambda: True)
    monkeypatch.setattr(serena_adapter, "find_symbol", slow_find_symbol)
    monkeypatch.setattr(context, "SERENA_PROBE_BUDGET_S", 0.5, raising=False)

    started = time.monotonic()
    result = context._serena_context(
        "WidgetFactory and widget_helper and widget_registry",
        repo_path=tmp_path,
        top_k=3,
    )
    elapsed = time.monotonic() - started

    # Three candidates at 1s each would be ~3s; the budget must cut it short.
    assert elapsed < 2.5, f"serena probe ran {elapsed:.1f}s despite its budget"
    assert len(calls) == 1, f"budget did not stop the candidate loop: {calls}"
    assert result is None
