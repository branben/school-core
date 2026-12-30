"""Hermetic tests for _healthy_combo and filter_healthy_combos.

Uses tmp_path + monkeypatch.setenv("MODEL_PROBE_LEDGER", str(path)) — never
reads the operator's real ledger.
"""
import json
import os as _os

import pytest

from src.crew.executor import _healthy_combo, filter_healthy_combos, _is_retired


@pytest.fixture(autouse=True)
def _preserve_probe_ledger(monkeypatch):
    """MODEL_PROBE_LEDGER is process-global and these tests overwrite it.

    Each test assigns the var and then POPS it in `finally`, so an operator's
    (or a sibling test's) setting is destroyed rather than restored. Record the
    incoming value here and let monkeypatch put it back after the test, whatever
    the test's own teardown did (greptile P2, #212).
    """
    if "MODEL_PROBE_LEDGER" in _os.environ:
        monkeypatch.setenv("MODEL_PROBE_LEDGER", _os.environ["MODEL_PROBE_LEDGER"])
    else:
        monkeypatch.delenv("MODEL_PROBE_LEDGER", raising=False)


def test_healthy_combo_returns_non_retired_when_ledger_retires_it(tmp_path):
    """(_healthy_combo) i) Returns a NON-retired combo when the ledger retires it."""
    ledger_path = tmp_path / "ledger.json"
    ledger_path.write_text(json.dumps({"mistral/mistral-small-latest": {"verdict": "retired"}}))
    _os.environ["MODEL_PROBE_LEDGER"] = str(ledger_path)
    try:
        result = _healthy_combo("mistral/mistral-small-latest")
        assert result != "mistral/mistral-small-latest", (
            f"Expected _healthy_combo to return an alternative, got '{result}'"
        )
        # The alternative should not be retired
        assert not _is_retired(result, {"mistral/mistral-small-latest": {"verdict": "retired"}})
    finally:
        _os.environ.pop("MODEL_PROBE_LEDGER", None)


def test_healthy_combo_returns_unchanged_when_not_retired(tmp_path):
    """(_healthy_combo) ii) Returns the combo unchanged when it is not retired."""
    ledger_path = tmp_path / "ledger.json"
    ledger_path.write_text(json.dumps({}))
    _os.environ["MODEL_PROBE_LEDGER"] = str(ledger_path)
    try:
        result = _healthy_combo("auto/best-free")
        assert result == "auto/best-free", f"Expected unchanged, got '{result}'"
    finally:
        _os.environ.pop("MODEL_PROBE_LEDGER", None)


def test_healthy_combo_no_ledger_returns_unchanged(tmp_path):
    """(_healthy_combo) iii) With NO ledger file present, returns input unchanged."""
    _os.environ.pop("MODEL_PROBE_LEDGER", None)
    _os.environ["MODEL_PROBE_LEDGER"] = "/nonexistent/path/ledger.json"
    try:
        result = _healthy_combo("mistral/codestral-latest")
        assert result == "mistral/codestral-latest", (
            f"Expected unchanged with no ledger, got '{result}'"
        )
    finally:
        _os.environ.pop("MODEL_PROBE_LEDGER", None)


def test_filter_healthy_combos_drops_retired(tmp_path):
    """(filter_healthy_combos) Drops retired entries from the input list."""
    ledger_path = tmp_path / "ledger.json"
    ledger_path.write_text(json.dumps({
        "mistral/codestral-latest": {"verdict": "retired"},
        "gpt-4": {"verdict": "retired"},
    }))
    _os.environ["MODEL_PROBE_LEDGER"] = str(ledger_path)
    try:
        result = filter_healthy_combos([
            "mistral/codestral-latest",
            "gpt-4",
            "auto/best-free",
        ])
        assert "mistral/codestral-latest" not in result
        assert "gpt-4" not in result
        assert "auto/best-free" in result
    finally:
        _os.environ.pop("MODEL_PROBE_LEDGER", None)


def test_filter_healthy_combos_returns_best_free_when_all_retired(tmp_path):
    """(filter_healthy_combos) When EVERY input is retired, returns ["auto/best-free"]."""
    ledger_path = tmp_path / "ledger.json"
    ledger_path.write_text(json.dumps({
        "mistral/codestral-latest": {"verdict": "retired"},
        "gpt-4": {"verdict": "retired"},
    }))
    _os.environ["MODEL_PROBE_LEDGER"] = str(ledger_path)
    try:
        result = filter_healthy_combos(["mistral/codestral-latest", "gpt-4"])
        assert result == ["auto/best-free"], f"Expected ['auto/best-free'], got {result}"
    finally:
        _os.environ.pop("MODEL_PROBE_LEDGER", None)


def test_phase_pins_selected_combo_on_transport(tmp_path, monkeypatch):
    """(phase path) Pins the SELECTED combo onto the transport.

    Proves that call_model uses the router's chosen combo, not the transport
    default, by monkeypatching OmniRouteTransport.from_env to capture kwargs.
    """
    # Build a ledger that retires the transport default model so that
    # _healthy_combo substitutes a different (selected) combo.
    ledger_path = tmp_path / "ledger.json"
    ledger_path.write_text(json.dumps({
        "openrouter/inclusionai/ling-3.0-flash-sante:free": {"verdict": "retired"},
    }))
    _os.environ["MODEL_PROBE_LEDGER"] = str(ledger_path)

    # Monkeypatch from_env to capture the model kwarg
    captured = {}

    def patched_from_env(**over):
        nonlocal captured
        captured = over
        from src.tools.omni_relay import OmniRouteTransport
        t = OmniRouteTransport(api_key="test-key", model=over.get("model", "test-model"))
        # Patch _open so the transport doesn't try a real HTTP request.
        # Provide a minimal context-manager-compatible response object
        # that mimics a valid upstream chat/completions JSON body.
        class _FakeResp:
            def __init__(self, model):
                self.status = 200
                self._model = model
            def read(self): return json.dumps({
                "choices": [{"finish_reason": "stop", "index": 0,
                             "message": {"content": "ok", "role": "assistant"}}],
                "model": self._model,
                "usage": {"prompt_tokens": 1, "completion_tokens": 1}
            }).encode()
            def __enter__(self): return self
            def __exit__(self, *a): return False
        t._open = lambda req, timeout: _FakeResp(over.get("model", "test-model"))
        return t

    monkeypatch.setattr("src.tools.omni_relay.OmniRouteTransport.from_env", patched_from_env)

    try:
        from src.crew.executor import call_model
        result = call_model("reviewer", "hi", phase="prime", root=tmp_path)
        # The captured kwargs should have model set to the SELECTED combo
        # (after _healthy_combo resolved it), NOT the transport default
        # ("openrouter/inclusionai/ling-3.0-flash-sante:free").
        selected_model = captured.get("model", "")
        # The model must NOT be the transport default
        assert "ling-3.0-flash-sante" not in selected_model, (
            f"Expected model to NOT be the transport default, got '{selected_model}'"
        )
        # The model must be set AND it must be a combo the router can name -
        # not just any non-empty string. "auto/best-free" is the crew's pool.
        assert selected_model, "Expected model to be set in captured kwargs"
        from src.crew.executor import COMBO_MAP
        assert selected_model in set(COMBO_MAP.values()), (
            f"Expected the SELECTED combo {sorted(set(COMBO_MAP.values()))}, "
            f"got '{selected_model}'"
        )
    finally:
        _os.environ.pop("MODEL_PROBE_LEDGER", None)

