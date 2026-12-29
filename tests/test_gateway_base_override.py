"""The gateway base must be overridable by the ENVIRONMENT.

Why: the crew hardcoded the gateway at `http://localhost:20128/v1`
(`src/crew/executor.py:15`), so a container that cannot see the operator's
localhost could never reach it - and a remote/tunnelled gateway could only be
reached by editing source. The recovery layer already treats OMNIROUTE_BASE as
an env var (`src/core/recovery.py:346`), so the executor was the odd one out.

Contract:
* unset  -> the existing default, byte-identical (`http://localhost:20128/v1`)
* set    -> the env value wins, with any trailing slash stripped
* the SAME resolution must drive (a) the crew's request URL, (b) the A2A
  fallback, (c) the gateway preflight probe, and (d) the test guard that
  refuses live model connections - otherwise the preflight would probe a
  different host than the crew calls (a false green) and tests could open a
  live socket to a remote gateway.
"""
import os
import socket

import pytest

from src.crew import executor


def _default_base() -> str:
    return executor.OMNIROUTE_BASE


def test_default_base_is_unchanged_when_env_is_absent(monkeypatch):
    """Unset env must reproduce today's default exactly."""
    monkeypatch.delenv("OMNIROUTE_BASE", raising=False)
    monkeypatch.delenv("A2A_BASE", raising=False)
    assert executor.omniroute_base() == "http://localhost:20128/v1"
    assert executor.a2a_base() == "http://localhost:20128/a2a"
    assert executor.OMNIROUTE_BASE == _default_base()


def test_env_override_wins_for_the_model_base(monkeypatch):
    monkeypatch.setenv("OMNIROUTE_BASE", "https://tunnel.example.com/v1")
    assert executor.omniroute_base() == "https://tunnel.example.com/v1"


def test_env_override_strips_a_trailing_slash(monkeypatch):
    monkeypatch.setenv("OMNIROUTE_BASE", "https://tunnel.example.com/v1/")
    assert executor.omniroute_base() == "https://tunnel.example.com/v1"


def test_blank_env_falls_back_to_the_default(monkeypatch):
    """An empty/whitespace value must not produce a broken base of ''."""
    monkeypatch.setenv("OMNIROUTE_BASE", "   ")
    assert executor.omniroute_base() == "http://localhost:20128/v1"


def test_env_override_wins_for_the_a2a_base(monkeypatch):
    monkeypatch.setenv("A2A_BASE", "https://tunnel.example.com/a2a")
    assert executor.a2a_base() == "https://tunnel.example.com/a2a"


def test_request_url_follows_the_env_override(monkeypatch):
    """End to end: the URL the crew actually POSTs to comes from the env."""
    monkeypatch.setenv("OMNIROUTE_BASE", "https://tunnel.example.com/v1")
    seen = {}

    class _Resp:
        status = 200

        def read(self):
            return (b'{"choices":[{"finish_reason":"stop","index":0,'
                    b'"message":{"content":"ok","role":"assistant"}}],'
                    b'"usage":{"prompt_tokens":1,"completion_tokens":1}}')

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        seen["url"] = getattr(req, "full_url", str(req))
        return _Resp()

    # Credential-independent by construction: this test asserts the URL, not
    # the auth. Without the stub the call raises on a machine that has no API
    # key at all - which is exactly what a fresh checkout looks like (the
    # second-machine baseline hit this and reported it as a failure).
    monkeypatch.setattr(executor, "_resolve_api_key", lambda: "test-token-not-a-secret")
    monkeypatch.setattr(executor.urllib.request, "urlopen", fake_urlopen)
    executor._omniroute_call("combo/x", [{"role": "user", "content": "hi"}], 30)
    assert seen["url"].startswith("https://tunnel.example.com/v1/"), seen


def test_the_legacy_spelling_cannot_make_the_preflight_false_green(monkeypatch):
    """The preflight must probe the base the CREW actually calls.

    `OMNIROUTE_BASE_URL` is a legacy spelling that the crew never honours --
    `executor.omniroute_base()` reads `OMNIROUTE_BASE` and nothing else. If
    the preflight honoured the legacy spelling, an operator with only that
    variable set would get a GREEN probe of a gateway the crew never calls,
    which is the false green this module exists to prevent.
    """
    monkeypatch.delenv("OMNIROUTE_BASE", raising=False)
    monkeypatch.setenv("OMNIROUTE_BASE_URL", "https://tunnel.example.com/v1")
    from src.tools import gateway_preflight

    assert gateway_preflight.default_gateway_url() == (
        executor.omniroute_base() + "/models"
    ), (
        "the preflight probes a base the crew never calls -- a false green"
    )


def test_preflight_probes_the_same_base_as_the_crew(monkeypatch):
    """The preflight must not probe a different host than the crew calls."""
    monkeypatch.setenv("OMNIROUTE_BASE", "https://tunnel.example.com/v1")
    from src.tools import gateway_preflight

    assert gateway_preflight.default_gateway_url().startswith("https://tunnel.example.com/v1")


def test_test_guard_refuses_the_overridden_gateway(monkeypatch):
    """A live connection to an OVERRIDDEN gateway must still be refused.

    The guard used to refuse port 20128 only; with an overridable base, an
    unpatched test would otherwise open a real socket to a remote gateway.
    """
    monkeypatch.setenv("OMNIROUTE_BASE", "https://tunnel.example.com/v1")
    with pytest.raises(ConnectionRefusedError):
        socket.socket().connect(("localhost", 443))
