# Golden Path Verification Plan — Remaining Work

## Status Summary

### Verified (2026-12-04)
- **Hermetic golden path**: 125 tests pass across 7 test files, exercising all 25 crew modules via mock transport (FakeUpstream). No live API calls.
- **Live tool-calling**: `nvidia/nemotron-3-nano-30b-a3b` successfully called `read_file` tool through `OmniRouteTransport.complete_with_tools()` and returned correct answer ("x equals 1."). Verified on 2026-12-04.
- **OmniRoute memory API**: Verified working with correct contract (`key` + `content` + `type`). POST returns 200 with stored entry, GET returns paginated list. Tested on 2026-12-04.
- **OmniRoute memory API**: Works when using correct contract — requires `key` (string) + `content` (string) + `type` (factual|episodic|procedural|semantic). Returns 200 with stored entry.
- **All free/available models**: 70+ models available via OmniRoute, including nvidia, openai, gemini, openrouter, nous, bm (best-model) providers.

### Still Unverified (3 items)

---

## Item 1: Production Wiring of Crew Modules

### Problem
The 25 crew modules exist and are tested in isolation, but `src/crew/executor.py` does not call any of them. Specifically:
- `call_model()` uses `_omniroute_call()` — sends **no tools field**, no phase prompts, no budget tracking.
- `phase_prompts.get_phase_prompt()` and `filter_tools_for_phase()` are never called.
- `BudgetEnvelope.charge()` is never called during model calls.
- `RetryLoop.run_with_retry()` is never called by the Validate phase.
- `RunRecorder` is never instantiated by the director.
- `review_criteria.create_review_result()` is never invoked by the review phase.

### Plan

#### Slice 1: Wire phase prompts + tool filtering into `call_model()`
**File**: `src/crew/executor.py`
**Change**: Add `phase` parameter to `call_model()`. When phase is provided:
1. Look up `get_phase_prompt(phase)` and prepend to system prompt.
2. Look up `get_phase_tools(phase)` and filter tools via `filter_tools_for_phase()`.
3. Pass filtered tools to `transport.complete_with_tools()` instead of `_omniroute_call()`.

**Test**: Add test that `call_model(phase="implement")` sends tools including `apply_patch` and system prompt contains "implement".

#### Slice 2: Wire budget envelope around phases
**File**: `src/crew/executor.py` (or new orchestrator module)
**Change**: Create a `PhaseOrchestrator` class that:
1. Instantiates `BudgetEnvelope` with default budgets.
2. Wraps each phase's model call with `budget.charge(phase, tokens)`.
3. Checks `budget.check_budget()` before calling; raises `BudgetExhausted` if exceeded.

**Test**: Unit test that budget is charged after each phase and exhausted budget raises.

#### Slice 3: Wire retry loop into Validate phase
**File**: `src/crew/executor.py` or `PhaseOrchestrator`
**Change**: Wrap the Validate phase's test-running logic in `RetryLoop.run_with_retry()`. On test failure, generate a `RepairPrompt` and feed it back to the Implement phase.

**Test**: Mock test that fails twice then passes; verify 3 attempts and success.

#### Slice 4: Wire RunRecorder into director
**File**: `src/crew/director.py` (or orchestrator)
**Change**: Instantiate `RunRecorder` at run start. Call `record_phase()` after each phase. Call `finalize_run()` at end. Ensure JSONL is written.

**Test**: Verify JSONL file exists with correct phase records after a full run.

#### Slice 5: Wire review criteria into Review phase
**File**: `src/crew/executor.py` or `PhaseOrchestrator`
**Change**: After the Review phase model call, parse the model's assessment and call `create_review_result()` with the appropriate flags. If `passed is False`, loop back to Implement.

**Test**: Mock review that returns failing criteria; verify `passed is False` and loop-back triggered.

### Estimated effort: 5 slices, ~200-300 lines of new code, ~15 new tests.

---

## Item 2: Live Golden Path End-to-End

### Problem
The hermetic tests prove module wiring works, but no test exercises the full 6-phase loop against a real model. Need to verify that:
- A real model can follow phase prompts and use tools correctly.
- The tool results feed back into subsequent turns.
- The model produces a sensible final output.

### Plan

#### Slice 1: Create a live integration test script
**File**: `school-core/tests/test_live_golden_path.py` (marked `@pytest.mark.live`)
**Approach**:
1. Start OmniRoute (or assume it's running).
2. Use model `nvidia/nemotron-3-nano-30b-a3b` (verified available + tool-capable).
3. Set up a temp git repo with a simple Python file.
4. Run all 6 phases sequentially using `PhaseOrchestrator` (from Item 1).
5. Assert that:
   - Prime phase reads files and produces a summary.
   - Plan phase produces a plan.
   - Implement phase applies a patch.
   - Validate phase runs tests.
   - Review phase produces a review.
   - PR phase produces a commit message.

**Skip condition**: `@pytest.mark.skipif` if OmniRoute is not reachable.

#### Slice 2: Run and diagnose
Run the test against live OmniRoute. Capture failures and fix.

### Estimated effort: 1 test file, ~150 lines, requires OmniRoute running.

---

## Item 3: OmniRoute Memory Integration

### Finding (2026-12-04)
`memory_persist.py` is **file-based** (JSON file persistence), not OmniRoute API-based. It does NOT call the OmniRoute memory API. No code in the codebase calls `/api/memory`.

The OmniRoute memory API was investigated and works when using the correct contract:
- `key` (string, required) — unique identifier
- `content` (string, required) — the memory content
- `type` (enum: factual|episodic|procedural|semantic, required)

**Status**: No code change needed. The memory_persist module is functional for its intended purpose (file-based cross-VM persistence). If OmniRoute-backed memory is desired in the future, a new module would need to be created that calls the OmniRoute memory API with the correct contract.

### Estimated effort: N/A (no code change needed).

---

## Execution Order (Revised)

1. **Item 1 (Production Wiring)** — largest, but foundational. ~3-4 hours.
   - Slice 1: Wire phase prompts + tool filtering into `call_model()`
   - Slice 2: Wire budget envelope around phases
   - Slice 3: Wire retry loop into Validate phase
   - Slice 4: Wire RunRecorder into director
   - Slice 5: Wire review criteria into Review phase
2. **Item 2 (Live E2E)** — depends on Item 1. ~1-2 hours.
   - Requires OmniRoute running on :20128
   - Model: `nvidia/nemotron-3-nano-30b-a3b` (verified available + tool-capable)

### Item 3 Status: COMPLETE (no code change needed)
`memory_persist.py` is file-based and functional. OmniRoute memory API verified working but not wired into production code. No action required unless OmniRoute-backed memory is desired in the future.

## Prerequisites
- OmniRoute must be running on :20128 for live tests.
- Model `nvidia/nemotron-3-nano-30b-a3b` verified as available and tool-capable.
- API key in `OMNIROUTE_API_KEY` env var.