# Worst-Day-Ever: OpenHands Cloud escalation path

> Adversarial audit of the PR-B escalation path (director `_try_a2a_fallback` /
> `_try_openhands_cloud` + `src/crew/openhands_cloud.py`), following the
> same 8-dimension methodology as `school-core-worst-day-ever.md`.
> Mode: dry-run design/implementation review of the code as changed in this
> PR. Severity-ranked; each row names the boundary node and its disposition.

## D1 — Input Boundary

| Worst day | Boundary node | Disposition |
|---|---|---|
| A crafted issue body is concatenated into `task` and sent to a remote provider; RTL-override/hostile text executes in the cloud sandbox. | `_try_openhands_cloud` builds `task = system_prompt + prompt`; `prompt` is the same text the local crew sees, `system_prompt` is the **base role prompt only** (the private retrieved context is snapshotted out). | **FIXED by this PR** — the cloud never receives vault/engram/prior-trajectory blobs. |
| The context string itself (the fixing data) is large → blows the cloud request. | `proposal_text` caps re-serialized diffs at `_CLOUD_DIFF_BUDGET` (12k). | **Guarded** — incoming prompt size is still unbounded (pre-existing, local too). |

## D2 — State Machine Torture

| Worst day | Boundary node | Disposition |
|---|---|---|
| Start accepted; a polling/timeout failure is read as "cloud unavailable" → caller starts a *second* backend → the same task runs twice. | `OpenHandsCloudRunAccepted` subtype; `run()` wraps every post-accept failure; `_try_openhands_cloud` returns an error tuple; both escalation call sites stop (no local A2A re-run, no second conversation). | **FIXED by this PR** — regression-tested (`test_cloud_run_accepted_returns_error_tuple_not_fallback`, `test_run_accepted_failure_is_distinct`). |
| Escalation "succeeds" but response is a one-line summary; the review spine judges a status string, not the patch. | `proposal_text(diffs)` carries changed files + bounded diffs + PR links into the bookbag/judge/verify payload. | **FIXED by this PR** — regression-tested (`test_proposal_text_carries_changed_files_and_diff`). |
| Two `run_task`s for the same task both escalate → two cloud conversations. | No idempotency key ties the task to a conversation id. | **Known gap** (pre-existing single-loop design; the executor skip prevents *duplicate work within one run*). |

## D3 — Temporal / Timing

| Worst day | Boundary node | Disposition |
|---|---|---|
| `_wait_for_ready` spins forever. | Monotonic deadline, bounded poll count. | **Guarded**; timeout → `OpenHandsCloudError` → wrapped `RunAccepted` if start already accepted. |
| Cloud run finishes but the diff fetch for N paths takes forever. | `get_diff` has a 30s per-call timeout; iterating `result.changes` is bounded by the diff budget (short-circuits at `budget <= 0`). | **Guarded**. |

## D4 — AuthN/Z Shadow

| Worst day | Boundary node | Disposition |
|---|---|---|
| A 3xx points the `Authorization: Bearer $KEY` at another origin; urllib follows and replays the header → key exfiltration. | `_NoRedirectHandler` raises on any 3xx; `UrllibTransport` returns the 3xx to the caller. | **FIXED by this PR** — regression-tested against a live local HTTP 302. |
| The API key reaches a log/trace. | Key is read env-only; transport errors truncate bodies to 200 chars; no key value is echoed. `OmniRouteTransport.evidence` redacts (separate module). | **Guarded**. |

## D5 — Data Integrity Cascade

| Worst day | Boundary node | Disposition |
|---|---|---|
| `git/changes` returns a wrong-shaped 200 → read as "empty" → review grades nothing. | `get_changes` raises `OpenHandsCloudError` on non-list payload (fail closed). | **FIXED by this PR** — regression-tested. |
| The escalation backend name (`openhands-cloud`) gets a persisted score → `route_task` routes to an unexecutable agent. | `_is_routable_role` guards in director (error path) and `score_finalizer` (skip escalation-non-routable). | **FIXED by this PR** — regression-tested (`test_ghost_agent_not_scored`). |
| Trajectory records the failed primary, not the backend that delivered. | Error-path re-captures the trajectory with the delivering backend. | **FIXED by this PR**. |

## D6 — Concurrent Load

| Worst day | Boundary node | Disposition |
|---|---|---|
| The key is shared; many sandboxes at once hit the free tier's 10/day cap. | No burst limiter. | **Known gap** — documented in the runbook (free-tier cap); the EscalationLog can be mined as telemetry. |

## D7 — External Dependency Failure

| Worst day | Boundary node | Disposition |
|---|---|---|
| app.all-hands.dev down → escalation path raises through `run_task` and kills a student run. | All cloud exceptions are caught (`OpenHandsCloudError`/`OpenHandsCloudBlocked`/generic) → `None` (local fallback) or a RunAccepted error tuple; worker never re-dispatch. | **Guarded**. |
| Sandbox boots but the model inside dies on its output budget. | `run()` still returns after `execution_status` terminal; the *proposal text* lets the review spine see a low-quality artifact and reject it. | **Guarded** (review spine decides). |

## D8 — Brownfield Mining

| Worst day | Boundary node | Disposition |
|---|---|---|
| Replay the measured 2026-12-15 failure (start task returned, conversation id absent). | `_wait_for_ready` raises when READY carries no `app_conversation_id`. | **Guarded** (pre-existing). |
| The measured `?ids=` shape was an object, not a list. | Adapter parses list-or-`items`; runbook corrected to state the live API returns arrays. | **FIXED by this PR** (docs). |

## Verdict

- **Fixed in this PR:** D1 (private context), D2 (double-run + summary-bypasses-review), D4 (redirect key leak), D5 (fail-open changes, ghost agent, trajectory).
- **Known gaps (reported, not fixed):** D2 idempotency across concurrent runs; D6 burst limiting.
- **Measured separately (PR #201 scope):** retired-combo selection still reaches the router (`test_executor_pin_and_experience.py`); phase transport pin is honored but outcome attribution uses the router combo.