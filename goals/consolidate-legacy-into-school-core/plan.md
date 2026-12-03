# Plan: Consolidate legacy src/ modules into school_core

## Solution approach
Move each legacy top-level package under src/ into src/school_core/ as a subpackage (school_core.core, school_core.crew, school_core.tools, school_core.sensors, school_core.review, school_core.bridge, school_core.math), plus move root-level entire_review.py and agentmail_poller.py into school_core. Then mechanically repoint imports (bare `X.y` → `school_core.X.y`, and `src.X.y` → `src.school_core.X.y`), update conftest monkeypatch targets and issue_bridge references, remove the legacy re-export block in director/__init__.py, delete legacy dirs, and verify. One squashed commit.

## Ordered steps

### Phase 0 — Inventory (no code change)
- Confirm mapping table: core→school_core.core, crew→school_core.crew, tools→school_core.tools, sensors→school_core.sensors, review→school_core.review, bridge→school_core.bridge, math→school_core.math.
- Identify all consumers (src/, tests/, top-level scripts, adapters, staff, lenses, scripts, curricula, benchmark, training) via grep.
- Verify: grep counts recorded; no surprises.

### Phase 1 — review + math (smallest)
- `git mv src/review src/school_core/review`, `git mv src/math src/school_core/math`.
- Update imports in consumers + internal cross-imports.
- Run: `pytest tests/test_adversarial_reviewer.py tests/test_verify_gate.py tests/test_factorial.py -q`.
- Risk: math stdlib shadowing removed; check nothing relied on `src/math` as `math`.

### Phase 2 — sensors
- `git mv src/sensors src/school_core/sensors`.
- Update conftest `src.sensors.*` references and monkeypatch targets.
- Run: `pytest tests/test_activity_log.py tests/test_decision_log.py tests/test_escalation.py -q`.

### Phase 3 — bridge
- `git mv src/bridge src/school_core/bridge`.
- Update imports across src/, tests/, scripts.
- Run: `pytest tests/test_bridge_seams.py tests/test_candidate_pr.py tests/test_pr_creator.py -q`.

### Phase 4 — crew
- `git mv src/crew src/school_core/crew`.
- Update conftest (`src.crew.sleep_state`, `src.crew.crew_dispatch`) and issue_bridge references.
- Run: `pytest tests/test_sleep_state.py tests/test_crew_dispatch.py tests/test_orca_executor_repo_path.py -q`.

### Phase 5 — tools
- `git mv src/tools src/school_core/tools`.
- Update imports in top-level scripts (conductor.py, issue_bridge.py, onboard.py), adapters/, staff/, lenses/, scripts/, curricula/, benchmark/, training/, src/, tests/.
- Run: `pytest tests/test_cli_coverage.py tests/test_teacher.py tests/test_pipeline_metrics.py -q`.

### Phase 6 — core
- `git mv src/core src/school_core/core`.
- Update internal cross-imports in leaf.py, anchor_loader.py.
- Run: `pytest tests/test_leaf.py tests/test_anchor_loader.py tests/test_scoring*.py -q`.

### Phase 7 — root-level files
- `git mv src/entire_review.py src/school_core/entire_review.py`, same for agentmail_poller.py.
- Update imports.
- Run affected tests.

### Phase 8 — Remove legacy shims
- Delete the legacy re-export block in school_core/director/__init__.py; repoint to school_core.*.
- Remove any stub/shim modules.
- Update @patch/monkeypatch targets to the module owning __globals__.
- Run: `pytest tests/ -q` (full).

### Phase 9 — Cleanup & verify
- Delete legacy dirs (already moved; ensure empty).
- Grep for remaining legacy references in .py (and config/scripts per nonpy-sweep answer).
- Run full suite: `pytest tests/ -q` (expect 0 failures/errors).
- Run ruff: `ruff check src/ tests/`.
- Single squashed commit.

## Verification
- Per phase: targeted pytest subset green before proceeding.
- Final: `pytest tests/ -q` → 0 failures, 0 errors; `ruff check src/ tests/` clean; grep for `from (core|crew|tools|sensors|review|bridge|math).` and `from src.(core|crew|tools|sensors|review|bridge|math).` returns nothing in src/ and tests/.

## Risks / open questions
- @patch targets may silently no-op if not repointed to the module owning __globals__.
- conftest autouse fixtures monkeypatch legacy module globals; must be repointed or isolation breaks.
- src/math shadowing stdlib math; moving removes shadow — verify no code depended on it.
- Large mechanical change; per-phase test runs are the safety net.
- External callers (outside repo) importing old paths will break (shims removed by decision).
