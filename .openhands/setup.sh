#!/usr/bin/env bash
# .openhands/setup.sh
# Runs at the start of EVERY agent session on this repo (OpenHands Cloud sandbox,
# Agent Canvas, or a local clone). Goal: the agent's first act is "run the tests",
# not "figure out how to install the world".
# Idempotent and cheap when the venv already exists (warm-sandbox pattern).
set -uo pipefail

cd "$(dirname "$0")/.." || exit 1
ROOT="$(pwd)"
echo "[setup] school-core @ $ROOT"

# 1) Cloud sandboxes clone as a different uid -> git refuses to operate on the tree.
git config --global --add safe.directory "$ROOT" 2>/dev/null || true

# 2) venv + dependencies. requirements.txt is deliberately tiny (PyYAML, pytest,
#    pytest-timeout, pytest-cov, python-dotenv, pytest-xdist) so this is seconds.
if [ ! -x .venv/bin/python ]; then
  echo "[setup] creating .venv"
  python3 -m venv .venv || { echo "[setup] FAILED: python3 -m venv unavailable"; exit 1; }
fi
.venv/bin/python -m pip install --quiet --upgrade pip 2>/dev/null || true
if ! .venv/bin/python -m pip install --quiet -r requirements.txt; then
  echo "[setup] WARNING: dependency install failed - the agent can still read/grep the repo,"
  echo "[setup]          but do NOT claim test results you did not execute."
fi

# 3) Prove the suite COLLECTS. Catches import-chain breakage in seconds instead of
#    minutes. Never block the agent on it: report loudly, keep going.
if .venv/bin/python -m pytest -q --collect-only -m "not live" >/dev/null 2>&1; then
  echo "[setup] test collection OK"
else
  echo "[setup] WARNING: pytest collection FAILED - the suite is broken before your change."
  echo "[setup]          Report it; do not work around it."
fi

cat <<'EOF'

[setup] school-core is ready.
  tests   .venv/bin/python -m pytest -q -m "not live" --durations=20 -n auto
  tdd     .venv/bin/python scripts/check_tdd.py
  beads   bd show <id>          # acceptance criteria live in the bead
          (if `bd` is not on PATH, use the issue text you were handed)
  live    tests marked `live` are deliberately excluded from the normal suite -
          do not re-enable them and do not deselect your own new tests.
  nix     `nix develop` is the maintainer's box only; use the venv above.
EOF
