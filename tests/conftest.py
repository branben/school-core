"""Shared fixtures for school-core tests."""

import json
import os
from pathlib import Path

import pytest

from src.core.scoring import ScoreStore


def _is_git_broker_wrapper(entry: str) -> bool:
    """True when ``entry/git`` is a script shim, not the real git binary.

    The Paperclip runtime prepends a Node credential-broker wrapper (a
    ``#!/usr/bin/env node`` script named ``git``) to PATH. It strips
    ``GIT_AUTHOR_*``/``GIT_COMMITTER_*`` from the child env and re-sets them to
    the empty string, repopulating them only when its GitHub broker answers.
    A real git is a compiled binary (ELF/Mach-O), never a ``#!`` script.
    """
    candidate = Path(entry) / "git"
    try:
        if not candidate.is_file():
            return False
        with candidate.open("rb") as handle:
            head = handle.read(64)
    except OSError:
        return False
    return head.startswith(b"#!") and b"node" in head


@pytest.fixture(autouse=True)
def hermetic_git_identity(monkeypatch):
    """Make every git subprocess independent of the ambient runtime identity.

    Two independent hazards in the Paperclip agent environment make the seam
    suite red in a clean shell's absence:

    1. ``GIT_AUTHOR_NAME``/``GIT_AUTHOR_EMAIL``/``GIT_COMMITTER_NAME``/
       ``GIT_COMMITTER_EMAIL`` (and ``GIT_CONFIG_COUNT``) are exported
       **empty-but-set**. Git honours an empty (set) identity and refuses to
       commit: ``fatal: empty ident name (for <>) not allowed`` (exit 128).
    2. A Node git credential-broker wrapper sits first on PATH and re-zeroes
       the identity whenever its broker is unavailable — even when the caller
       passes an explicit ``GIT_AUTHOR_*`` or a ``git -c user.name`` override.

    Tests must not depend on either: this fixture clears the empty identity
    vars and drops the broker wrapper from PATH so ``git`` resolves to the real
    binary. The suite never needs brokered GitHub credentials.
    """
    for var in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        "GIT_CONFIG_COUNT",
    ):
        monkeypatch.delenv(var, raising=False)

    raw_path = os.environ.get("PATH", "")
    entries = [entry for entry in raw_path.split(os.pathsep) if entry]
    kept = [entry for entry in entries if not _is_git_broker_wrapper(entry)]
    if len(kept) != len(entries):
        monkeypatch.setenv("PATH", os.pathsep.join(kept))


@pytest.fixture
def store(tmp_path):
    """Temp ScoreStore so production code never writes the live data/scores.json.

    Any test that exercises a path which persists scores MUST inject this
    (e.g. bridge_issues(..., store=store)) to avoid polluting real data.
    """
    scores_file = tmp_path / "scores.json"
    scores_file.write_text(json.dumps({
        "foundry-coder-7b": {"_default": 25.0, "debugging": 40.0, "code-implementation": 30.0},
        "foundry-coder-1.5b": {"_default": 20.0, "debugging": 40.0},
    }))
    return ScoreStore(file_path=str(scores_file))


@pytest.fixture(autouse=True)
def isolate_data_dirs(tmp_path, monkeypatch):
    """Redirect every live data/*.json writer to a temp dir.

    Production modules default their persistence paths to the repo's
    data/ directory (scores.json, activity_log.json, decision_log.json,
    escalation_log.json). Without this, importing/using those modules in a
    test silently writes test noise into the real data files. Point all of
    them (and the cached singletons) at tmp_path so local test runs never
    pollute the live dashboard data.
    """
    import src.sensors.activity_log as activity_log
    import bookbag
    import src.sensors.decision_log as decision_log
    import src.sensors.escalation_log as escalation_log
    import src.core.scoring as scoring
    import src.crew.sleep_state as sleep_state
    import src.sensors.trajectory as trajectory
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(activity_log, "ACTIVITY_LOG_PATH", data_dir / "src.sensors.activity_log.json")
    monkeypatch.setattr(decision_log, "DECISION_LOG_PATH", data_dir / "src.sensors.decision_log.json")
    monkeypatch.setattr(escalation_log, "LOG_PATH", data_dir / "src.sensors.escalation_log.json")
    monkeypatch.setattr(sleep_state, "SCORES_PATH", data_dir / "scores.json")

    # Redirect trajectory and bookbag writes to temp so tests that
    # exercise real director.run_task() paths don't leak persistent
    # artifacts into the repo or the developer's home directory.
    traj_dir = tmp_path / "trajectories"
    traj_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(trajectory, "TRAJECTORY_DIR", traj_dir)
    monkeypatch.setattr(bookbag, "BOOKBAG_DIR", Path(tmp_path / "bookbag"))

    # Reset cached singletons so they pick up the redirected paths.
    activity_log._default_log = None
    decision_log._default_log = None

    # Isolate crew_runs.json so tests that exercise dispatch_crew /
    # issue_bridge paths never pollute the real data/crew_runs.json.
    # Tests that need a specific path still pass it explicitly via monkeypatch.
    import src.crew.crew_dispatch as crew_dispatch
    import issue_bridge

    # Bridge tests must never use pr_creator's independent `gh` subprocess
    # boundary. Tests that exercise publication failures override this seam.
    monkeypatch.setattr(
        issue_bridge,
        "create_pr_for_issue",
        lambda **kwargs: "https://github.com/test/repo/pull/1",
    )
    monkeypatch.setattr(crew_dispatch, "CREW_RUNS_FILE", data_dir / "crew_runs.json")
    monkeypatch.setattr(issue_bridge, "CREW_RUNS_FILE", data_dir / "crew_runs.json")

    monkeypatch.setattr(crew_dispatch, "FM_HOME", tmp_path / "fm-home")
    monkeypatch.setattr(crew_dispatch, "STATE_DIR", tmp_path / "fm-home" / "state")
    monkeypatch.setattr(crew_dispatch, "DATA_DIR", tmp_path / "fm-home" / "data")

    # Bulletproof scores isolation: any ScoreStore() created WITHOUT an
    # explicit file_path (e.g. mcp_server's module-level store, director
    # fallbacks, autonomous_loop) is redirected to tmp. An explicitly passed
    # file_path is always preserved, so production behaviour is untouched.
    tmp_scores = data_dir / "scores.json"
    orig_init = scoring.ScoreStore.__init__

    def _isolated_init(self, file_path=None, *a, **kw):
        if file_path is None:
            file_path = str(tmp_scores)
        return orig_init(self, file_path, *a, **kw)

    monkeypatch.setattr(scoring.ScoreStore, "__init__", _isolated_init)


@pytest.fixture(autouse=True)
def disable_live_vault(monkeypatch):
    """Disable live Obsidian vault reads during tests.

    context_orchestrator adds an Obsidian (live vault) probe whenever
    OBSIDIAN_API_KEY is set in the environment. Tests that assert "all
    sources down → empty" would become non-deterministic if the developer's
    shell has that key exported. Unset it (and its friends) by default so the
    suite is hermetic; tests that exercise live vault reads set the key via
    monkeypatch themselves.
    """
    monkeypatch.delenv("OBSIDIAN_API_KEY", raising=False)
    monkeypatch.delenv("OBSIDIAN_BASE_URL", raising=False)
    monkeypatch.delenv("OBSIDIAN_SOCKS5", raising=False)


@pytest.fixture(autouse=True)
def isolate_fleet_ledger(tmp_path, monkeypatch):
    """Redirect the relay's fleet-health ledger to a temp file.

    `omni_relay._exchange` reports an observed model retirement to
    `~/.hermes/fleet/model-probe.json` -- the operator's REAL ledger, which
    drives live pool selection (`src/crew/executor.py:106-108`). Hermetic tests
    drive that production path, so without this a test run could retire a real
    model slug for the crew.

    Same rule as `isolate_data_dirs`: a test run must never write the live
    state. Tests that assert on the ledger set the path themselves; their
    `setattr` runs after this fixture and wins.
    """
    import src.tools.omni_relay as omni_relay

    monkeypatch.setattr(
        omni_relay,
        "_FLEET_LEDGER_PATH",
        str(tmp_path / "fleet" / "model-probe.json"),
        raising=True,
    )


def _model_gateway_ports() -> set:
    """Ports that carry the model gateway: the default AND any env override.

    The gateway base is env-overridable now (a container or a tunnelled
    gateway), so refusing only port 20128 would let an unpatched test open a
    real socket to a REMOTE gateway. Resolved at connect time so a test that
    sets the env is guarded by the value it set.
    """
    ports = {20128}
    try:
        from urllib.parse import urlparse

        from src.crew.executor import a2a_base, omniroute_base
        # BOTH bases are env-overridable now, and the crew falls back to A2A
        # when the model gateway is unreachable -- so a guard that refuses only
        # the model port still lets an unpatched test open a real socket to a
        # REMOTE A2A endpoint (greptile P2, #212).
        for base in (omniroute_base(), a2a_base()):
            parsed = urlparse(base)
            # `.port` is None unless the URL spells the port out, so fall back
            # to the scheme default (https://host/v1 -> 443).
            port = parsed.port or {"https": 443, "http": 80}.get(parsed.scheme)
            if port:
                ports.add(port)
    except Exception:
        pass
    return ports


@pytest.fixture(autouse=True)
def block_live_model_calls(monkeypatch, request):
    """Make the live model endpoint unreachable from tests.

    ``executor.OMNIROUTE_BASE`` is hardcoded to ``http://localhost:20128/v1``.
    Any test that fails to patch the model seam therefore opens a real socket
    to whatever happens to be listening on that port. Two failure modes, both
    observed on this repo:

    * No server listening  -> ``URLError`` raised, so the test fails for a
      reason unrelated to what it asserts.
    * Server listening but not answering -> the test blocks in
      ``socket.recv_into`` until ``--timeout`` kills the *whole session*. A
      killed session prints no summary line, so the run reports "no tests ran"
      and any consumer parsing "N passed" concludes nothing was verified.

    The second mode is the dangerous one: one unpatched seam makes an entire
    suite silently unverifiable, and it looks like a formatting bug downstream.

    Raising here converts a hang into an immediate, named failure that says
    which seam to patch. Ports other than the model endpoint are untouched, so
    tests that stand up their own local server still work.

    Tests marked ``live`` are exempt: CI runs them in a separate job
    (``pytest -m live tests/test_orca_execution.py``) whose whole purpose is to
    touch the real service. Blocking there would turn a genuine integration
    check into a false failure.
    """
    if request.node.get_closest_marker("live"):
        return

    import socket

    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def _port_of(address):
        try:
            return address[1]
        except (TypeError, IndexError, KeyError):
            return None

    def _refuse(address):
        return ConnectionRefusedError(
            f"test opened a live model connection to {address!r}. "
            "OMNIROUTE_BASE is http://localhost:20128/v1 -- patch the model "
            "seam instead: issue_bridge.call_model, "
            "src.crew.executor.call_model, or src.core.director.call_model."
        )

    def _guarded_connect(self, address, *args, **kwargs):
        if _port_of(address) in _model_gateway_ports():
            raise _refuse(address)
        return real_connect(self, address, *args, **kwargs)

    def _guarded_connect_ex(self, address, *args, **kwargs):
        if _port_of(address) in _model_gateway_ports():
            raise _refuse(address)
        return real_connect_ex(self, address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _guarded_connect_ex)


@pytest.fixture(autouse=True)
def verify_lens_module_loads():
    """Verify the lenses module loads correctly after the load-order fix.

    The constants are now defined before the LENS_PROMPTS dict, so a simple
    import should work. This fixture acts as a smoke test.
    """
    from lenses import get_lens_prompt
    from src.review.adversarial_reviewer import LensType

    assert get_lens_prompt(LensType.CORRECTNESS)
    assert get_lens_prompt(LensType.SECURITY)
    assert get_lens_prompt(LensType.COMPLETENESS)


# ── school-core-8mar: a skip is not a pass ───────────────────────────────────
#
# `pytest -m live` with the gateway down skips every test and exits 0, which
# reads as "live suite green" while nothing ran. A live-marked run that produced
# neither a pass nor a failure is VACUOUS, not successful, and must not be
# allowed to satisfy the gate.


def _live_run_is_vacuous(markexpr: str, stats: dict) -> bool:
    """True when a live-marked run produced neither a pass nor a failure.

    The default suite runs with ``-m "not live"``; that is the NON-live run and
    must not trigger this. Only a mark expression that SELECTS ``live`` counts.
    """
    tokens = (markexpr or "").replace("(", " ").replace(")", " ").split()
    if "live" not in tokens or "not" in tokens:
        return False
    passed = len(stats.get("passed", []))
    failed = len(stats.get("failed", [])) + len(stats.get("error", []))
    skipped = len(stats.get("skipped", []))
    return passed == 0 and failed == 0 and skipped > 0


def pytest_sessionfinish(session, exitstatus):  # pragma: no cover - pytest hook
    """Force a non-zero exit when a live run only skipped (school-core-8mar)."""
    if exitstatus != 0:
        return
    reporter = session.config.pluginmanager.getplugin("terminalreporter")
    stats = getattr(reporter, "stats", {}) if reporter is not None else {}
    markexpr = getattr(session.config.option, "markexpr", "") or ""
    if _live_run_is_vacuous(markexpr, stats):
        session.exitstatus = 1
        if reporter is not None:
            reporter.write_line(
                "LIVE RUN ERROR: every live test skipped — a skip is not a pass "
                "(school-core-8mar)",
                red=True,
            )
