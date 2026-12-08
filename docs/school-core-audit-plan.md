# School-Core Comprehensive Audit & Task Plan

> Generated: 2026-07-22  
> Last re-validated: 2026-12-04  
> Method: Full codebase audit (25+ modules), dependency graph analysis, blast-radius mapping

---

## Architecture Snapshot (Current State)

```
conductor.py ───── Principal CLI
  └── director.py ─── routing + system prompts + review orchestration
        ├── executor.py ─── OmniRoute/A2A transport layer
        ├── scoring.py ─── EMA score store + gate thresholds
        ├── bookbag.py ─── student output persistence
        ├── adversarial_reviewer.py ─── CTO+COO engine
        │     └── lenses/*.py ─── correctness, security, completeness prompts
        ├── context_orchestrator.py ─── vault/engram/skills/bookbag injection
        │     ├── engram_adapter.py ─── persistent memory
        │     └── 03-Skills/ (KnowledgeCore) ─── CE workflows
        ├── anchor_loader.py ─── semantic anchors from config/anchors.yaml
        ├── trajectory.py ─── persistent trajectory logging
        └── sleep_state.py ─── session sleep/wake
```

---

## Dependency Map

### Layer 1: Foundation (zero internal dependencies)
| Module | Dependencies | Notes |
|--------|-------------|-------|
| `bookbag.py` | stdlib only | Stable, proven |
| `engram_adapter.py` | `engram` CLI binary | Thin wrapper |
| `decision_log.py` | stdlib only | Stable |
| `activity_log.py` | stdlib only | Stable |
| `escalation_log.py` | stdlib only | Stable |
| `lenses/*.py` | `LensType` enum | Pure string constants |
| `anchor_loader.py` | `yaml` lib + dataclasses | Stable |
| `verify_gate.py` | stdlib only | Wired into director (B1 done) |
| `triage_classifier.py` | stdlib only | Imported but triage_issue() never called in run_task (G1) |

### Layer 2: Utilities (depend on Layer 1)
| Module | Dependencies |
|--------|-------------|
| `scoring.py` | `execution_scorer`, `heuristic_scorer` |
| `trajectory.py` | `engram_adapter` |
| `context_orchestrator.py` | `engram_adapter`, `bookbag` |
| `consolidation_writer.py` | `engram_adapter` |
| `sleep_state.py` | `engram_adapter` |

### Layer 3: Core Logic (depend on Layer 2)
| Module | Dependencies |
|--------|-------------|
| `executor.py` | OmniRoute HTTP, A2A HTTP (stdlib + urllib) |
| `adversarial_reviewer.py` | `lenses/*.py` |
| `director.py` | `executor`, `scoring`, `context_orchestrator`, `anchor_loader`, `adversarial_reviewer`, `trajectory`, `bookbag`, `decision_log`, `triage_classifier` |
| `routing.py` | `scoring` |

### Layer 4: Entry Points (depend on Layer 3)
| Module | Dependencies |
|--------|-------------|
| `conductor.py` | `director`, `scoring`, `bookbag` |
| `mcp_server.py` | `director`, `routing`, `scoring`, `executor`, `context_orchestrator`, `trajectory` |
| `autonomous_loop.py` | `director`, `scoring` |
| `cli.py` | `scoring` |
| `issue_bridge.py` | `scoring`, `triage_classifier` |
| `staff/plugins/*.py` | `scoring` |

---

## Identified Tasks (Ordered by Workstream)

### Workstream A: MCP Server Modernization
**Blast radius:** `mcp_server.py` only (no other files change)  
**Risk:** Low — self-contained file, no callers depend on internals  
**Effort:** Small (~50 lines changed)  
**Skills to invoke:** `code-review-and-quality`, `api-and-interface-design`, `source-driven-development`  
**PREREQUISITE:** Register `agent-school` in `~/.hermes/config.yaml` `mcp_servers:` and restart Hermes. Currently NOT deployed (mcp_servers lists engram, serena, cocoindex, agentmail only). Until deployed, A1-A4 have zero consumer.

| # | Task | Files | Depends On |
|---|------|-------|------------|
| A1 | Switch MCP server from `SYSTEM_PROMPTS` to `ROLE_SYSTEM_PROMPTS` | `mcp_server.py` | Nothing | ✅ DONE |
| A2 | Add `role` parameter to `enrich_prompt` call in `school_execute` | `mcp_server.py` | A1 | ✅ DONE |
| A3 | Inject semantic anchors via `_anchor_context()` in MCP handlers | `mcp_server.py` | A1 | ✅ DONE |
| A4 | Remove dead "Foundry" backend reference from `_backend_for_agent` | `mcp_server.py` | Nothing | ✅ DONE |

### Workstream B: Verify Gate → Review Pipeline
**Blast radius:** ~2 files (`director.py` + potentially `verify_gate.py`)  
**Risk:** Low — additive change, existing review flow unchanged  
**Effort:** Small (~30 lines added)  
**Skills to invoke:** `test-driven-development`, `observability-and-instrumentation`  
**Status:** DONE (B1 and B2 both implemented). `run_verify_gate()` called in `_run_two_judge_review()` with full failure-to-CRITICAL-finding feeding, env-gated via `REVIEW_RUN_VERIFY_GATE` (defaults to "1").  
**Remaining follow-up:** Verify `REVIEW_RUN_VERIFY_GATE` is not disabled in CI, `.env`, or shell.

| # | Task | Files | Depends On |
|---|------|-------|------------|
| B1 | Call `verify_gate.run_verify_gate()` inside `_run_two_judge_review()` when domain has executable output | `director.py`, `verify_gate.py` | Nothing |
| B2 | Feed execution failures as CRITICAL findings into CTO review | `director.py` | B1 |

### Workstream C: Dead Code Cleanup (prompt_composer)
**Blast radius:** Low — nothing depends on these in production  
**Effort:** Medium (~30 test references to remove + file deletion)  
**Skills to invoke:** `deprecation-and-migration`, `code-simplification`, `test-driven-development`  
**Note:** `prompt_composer.py` has 0 production importers. Tests reference it ~30 times but those tests exercise dead code. Delete the tests, don't migrate them.

| # | Task | Files | Depends On |
|---|------|-------|------------|
| C1 | Fix `test_anchor_loader.py` — remove `from prompt_composer import compose_prompt` | `tests/test_anchor_loader.py` | Nothing | ✅ DONE |
| C2 | Fix `test_role_loader.py` — remove `from prompt_composer import ROLE_ANCHORS` | `tests/test_role_loader.py` | Nothing | ✅ DONE |
| C3 | Delete `prompt_composer.py` | `prompt_composer.py` | C1, C2 | ✅ DONE |
| C4 | Delete dead `prompt_composer.py` reference in `anchor_loader.py` docstring | `anchor_loader.py` | Nothing | ✅ DONE |

### Workstream D: Browser Role Anchors
**Blast radius:** `config/anchors.yaml` + `director.py`  
**Risk:** Low — additive only  
**Effort:** Small (~5 anchors)  
**Skills to invoke:** `spec-driven-development`, `api-and-interface-design`  
**Note:** D1 requires a design decision on which methodologies fit web-automation. This is an interview task, not a checkbox. Invoke the user before writing anchors.

| # | Task | Files | Depends On |
|---|------|-------|------------|
| D1 | Add web-automation domain anchors to `config/anchors.yaml` (e.g., `Page Object Model`, `Selector Strategy`, `Wait Strategy`) | `config/anchors.yaml` | Nothing |
| D2 | Add `web-automation` domain to browser's `ROLE_ANCHOR_DOMAINS` | `director.py` | D1 |

### Workstream E: Auth Token Security
**Blast radius:** `executor.py`  
**Risk:** Low — env var read only  
**Effort:** Tiny (~3 lines)  
**Skills to invoke:** `security-and-hardening`  
**Status:** DONE — `API_KEY = os.environ.get("OMNIROUTE_API_KEY", "").strip()`. Pure env read, no hardcoded fallback (done better than plan suggested).  
**Remaining follow-up:** Audit other modules for hardcoded secrets. Use `security-and-hardening` skill.

| # | Task | Files | Depends On |
|---|------|-------|------------|
| E1 | Read API_KEY from env var with fallback to hardcoded value | `executor.py` | Nothing |

### Workstream F: Documentation Sync
**Blast radius:** `campus.md`  
**Risk:** Trivial  
**Effort:** Small  
**Skills to invoke:** `documentation-and-adrs`, `write-better`

| # | Task | Files | Depends On |
|---|------|-------|------------|
| F1 | Update `campus.md` to reflect current Principal→CTO+COO architecture (the aspirational table was last updated — verify it matches) | `campus.md` | Nothing | ✅ DONE |
| F2 | Document the 5 specialized roles, bookbag schema, and Orca dispatch flow | `campus.md` | F1 | ✅ DONE |

### Workstream G: Underutilized Tools (NEW)
**Blast radius:** Varies per tool  
**Risk:** Low — each tool is isolated with tests  
**Effort:** Small per tool  
**Skills to invoke:** `deprecation-and-migration`, `code-review-and-quality`, `code-simplification`  
**Note:** These tools are built and tested but have zero production callers. Either wire into the pipeline or delete. Do not leave orphaned code.

| # | Task | Files | Depends On | Status | Skill |
|---|------|-------|------------|--------|-------|
| G1 | Wire `triage_issue()` into `director.run_task()` OR remove the function and its import | `director.py` | Nothing | ✅ DONE (removed) | `code-simplification` |
| G2 | Wire `principal_doubt` into the teacher/review flow OR delete the module + tests | `src/tools/principal_doubt.py` | Nothing | ✅ DONE (wired: used in conductor.py) | `deprecation-and-migration` |
| G3 | Wire `school_grader` + `school_scheduler` into the pipeline OR delete both modules + tests | `src/tools/school_grader.py`, `src/tools/school_scheduler.py` | Nothing | ✅ DONE (wired: used in issue_bridge.py) | `deprecation-and-migration` |
| G4 | Wire `merge_coordinator` into the PR/merge flow OR delete module + tests | `src/tools/merge_coordinator.py` | Nothing | ✅ DONE (deleted) | `deprecation-and-migration` |
| G5 | Wire `worktree_gc` into the worktree lifecycle OR delete module + tests | `src/tools/worktree_gc.py` | Nothing | ✅ DONE (deleted) | `deprecation-and-migration` |
| G6 | Audit `gateway_preflight` callers — confirm it is actually invoked in worktree creation path | `src/tools/gateway_preflight.py` | Nothing | ✅ DONE (CLI tool, not library — no import callers needed) | `code-review-and-quality` |

**Verification per tool:** `grep -rn "<tool_name>" src/ | grep -v "src/tools/<tool_name>.py"` should show at least 1 production caller, or the module should be deleted.

---

## Parallelization Matrix

```
              A1  A2  A3  A4  B1  B2  C1  C2  C3  C4  D1  D2  E1  F1  F2
A1 (mcp role)  ─   ▶   ▶   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆
A2 (mcp role)  ─   ─   ▶   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆
A3 (mcp role)  ─   ─   ─   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆
A4 (foundry)   ─   ─   ─   ─   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆
B1 (verify)    ◆   ◆   ◆   ◆   ─   ▶   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆
B2 (verify)    ◆   ◆   ◆   ◆   ─   ─   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆
C1 (test fix)  ◆   ◆   ◆   ◆   ◆   ◆   ─   ◆   ▶   ◆   ◆   ◆   ◆   ◆   ◆
C2 (test fix)  ◆   ◆   ◆   ◆   ◆   ◆   ◆   ─   ▶   ◆   ◆   ◆   ◆   ◆   ◆
C3 (delete)    ◆   ◆   ◆   ◆   ◆   ◆   ▶   ▶   ─   ◆   ◆   ◆   ◆   ◆   ◆
C4 (doc fix)   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ─   ◆   ◆   ◆   ◆   ◆
D1 (anchors)   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ─   ▶   ◆   ◆   ◆
D2 (anchors)   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ─   ─   ◆   ◆   ◆
E1 (auth)      ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ─   ◆   ◆
F1 (docs)      ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ─   ▶
F2 (docs)      ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ◆   ─   ─

▶ = must be sequential (depends on)
◆ = safe to parallelize (no shared code)
```

### Optimal Execution Order

**Phase 1 — Parallel (safe to run all at once):**
| Batch | Tasks | Files changed |
|-------|-------|--------------|
| Batch 1 | A1, A4 (MCP role switch + Foundry removal) | `mcp_server.py` |
| Batch 2 | B1 (Verify gate wiring) | `director.py` |
| Batch 3 | C1, C2, C4 (Test fixes + docstring fix) | `tests/test_anchor_loader.py`, `tests/test_role_loader.py`, `anchor_loader.py` |
| Batch 4 | D1 (Anchors YAML) | `config/anchors.yaml` |
| Batch 5 | E1 (Auth token env var) | `executor.py` |
| Batch 6 | F1 (Campus docs) | `campus.md` |

**Phase 2 — Sequential (depends on Phase 1):**
| Batch | Tasks | Depends on |
|-------|-------|------------|
| Batch 7 | A2, A3 (MCP role param + anchors) | Batch 1 (A1) |
| Batch 8 | B2 (Execution failures as findings) | Batch 2 (B1) |
| Batch 9 | C3 (Delete prompt_composer.py) | Batch 3 (C1, C2) |
| Batch 10 | D2 (Browser domain mapping) | Batch 4 (D1) |
| Batch 11 | F2 (Detailed docs) | Batch 6 (F1) |

---

## What NOT To Do (Out of Scope)

| Thing | Why |
|-------|-----|
| Wire Serena/CodeGraph MCP into executor.py | Massive architectural change — needs MCP client integration, not a quick wiring |
| Rebuild student execution pipeline | The current text-completion-only model is a design choice; changing it is a v2 problem |
| Add web-automation anchors for browser | D1 covers this, but the actual *anchors content* needs you to decide which methodologies fit |
| Add new roles or domains | Would require new seeds, new prompts, new COMBO_MAP entries — beyond audit scope |
| Refactor scoring.py EMA weights | Would change existing agent behavior — needs validation against real data |
| Auto-register mcp_server without testing | Deploy first, verify, then modernize (A1-A4) |
| Leave orphaned tools in place | Wire or delete — no third option (G1-G6) |
| Migrate prompt_composer tests instead of deleting | Tests exercise dead code; delete them |

---

## Recommendation: Optimal Order

### If you want maximum parallel speed (6 agents in parallel):
```
Wave 1 (parallel): A4  │  C1+C2+C4  │  G1  │  G6  │  F1
Wave 2 (parallel): A1  │  C3  │  G2+G3+G4+G5  │  F2
Wave 3 (sequential): A2+A3 (needs A1)  │  D1->D2 (needs design input)
```
Note: B1, B2, E1 are already done. Do not re-do them.

### If you want to do it yourself, start with:
```
1. C1, C2, C4 (dead imports + docstring) — 5 minutes
2. C3 (delete prompt_composer.py) — 1 minute after C1/C2
3. A4 (remove Foundry dead refs) — 2 minutes
4. G1 (wire or remove triage_issue) — 10 minutes
5. G2-G5 (wire or delete orphaned tools) — 30 minutes
6. Register mcp_server in Hermes config, then A1-A3 — 20 minutes
7. Run all tests -> D1 (needs design input) + D2 + F1 + F2
```
Note: B1, B2, E1 are already done. Do not re-do them.

---

## Blast Radius by File

| File | How many imports it | Who imports it | Can it change alone? |
|------|---------------------|----------------|----------------------|
| `mcp_server.py` | 0 (no one imports it) | — | ✅ Yes, fully isolated |
| `executor.py` | 6 files | director, mcp_server, routing | ⚠️ Needs test pass after |
| `director.py` | 4 files | conductor, mcp_server, autonomous_loop, issue_bridge | ⚠️ Needs test pass after |
| `prompt_composer.py` | 2 test files | test_anchor_loader, test_role_loader | ✅ Can delete cleanly |
| `config/anchors.yaml` | 1 file | anchor_loader (runtime) | ✅ Yes, additive only |
| `verify_gate.py` | 0 (unused) | — | ✅ Yes, fully isolated |
| `campus.md` | 0 | — | ✅ Yes, docs only |
| `anchor_loader.py` | 1 file | director | ⚠️ Needs test pass |
