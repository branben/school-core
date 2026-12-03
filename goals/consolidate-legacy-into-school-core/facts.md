# Facts

- Legacy directories src/core, src/crew, src/tools, src/sensors, src/review, src/bridge, and src/math no longer exist.
- Root-level src/entire_review.py and src/agentmail_poller.py no longer exist; their code lives under school_core.
- No Python file under src/ or tests/ imports the legacy top-level packages (core, crew, tools, sensors, review, bridge, math) or their src.-prefixed forms; all resolve to school_core.*.
- school_core/director/__init__.py contains no legacy re-export block; all names come from school_core submodules.
- No backward-compat shim modules remain for the moved packages.
- src/math no longer shadows stdlib math; factorial is importable from school_core.math.
- tests/conftest.py monkeypatch paths point at the new school_core.* module locations.
- Application directories (adapters, staff, lenses, scripts, curricula, benchmark, training) remain in place; only their imports were updated.
- Config/script references to moved modules were updated; prose docs were not edited.
- The full pytest suite (tests/) passes with zero failures and zero collection errors after consolidation.
- ruff reports no new violations on changed files.
- All changes land in a single squashed commit.
- Each phase's affected tests pass before the next phase begins.
