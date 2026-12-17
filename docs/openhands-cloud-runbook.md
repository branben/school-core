# OpenHands Cloud runbook — keeping the School Core SDLC warm daily

> `measured 2026-12-15 · live runs @ app.all-hands.dev · 1 claim inferred (warm-sandbox attach), flagged inline`
> Endpoint shapes below were exercised with a real credential unless marked otherwise.

## The shape that keeps it consistent

Separate the three roles. Today they are tangled, which is why "warm" drifts.

| Role | Who | Contract |
|---|---|---|
| **Driver** (does the work) | OpenHands Cloud (Slack app or REST API) | `.openhands/` in this repo |
| **Judge** (decides if it is good) | School Core's review spine — two-judge review, verify gate, evidence-carrying PR body | `bd` bead acceptance criteria + CI |
| **Fallback** (works when the driver can't) | School Core's own crew on the free providers | `src/crew/executor.py` combo pins |

Consistency comes from the **contract living in git**, not from who is driving:

- `.openhands/setup.sh` — runs every time an agent starts on this repo. Prepares the
  environment (venv + deps) so the agent's first act is not "figure out how to run the tests".
- `.openhands/microagents/school-core-sdlc.md` — the house SDLC rules, auto-loaded by any
  OpenHands agent on this repo (and readable by Claude Code / Codex / the crew).

Because the rules are in the repo, a Slack-driven agent and the local crew obey the same
contract. That is what "consistent day to day" means here.

## Implemented in this repo

`src/crew/openhands_cloud.py` — the crew-side backend (bead `school-core-kjme`):

- `OpenHandsCloudClient.run(OpenHandsCloudRequest(...))` starts a conversation, waits for
  the sandbox to be READY, waits for the run to finish, and returns
  `OpenHandsCloudResult` (conversation id, `execution_status`, changed files, pull
  requests, cost).
- Credential is **env-only** (`OPENHANDS_API_KEY`); with no key it raises
  `OpenHandsCloudBlocked` — fail closed, never a silent no-op.
- It has **no merge / approve / push surface**, and `would_merge` is always `False`: a
  cloud agent produces a *proposal*; the review spine decides whether it ships.
- Escalation wiring: `src/core/director.py::_try_a2a_fallback` tries OpenHands Cloud
  first (only when a key is present), then the local A2A path. It is reached **only after**
  the primary role fails or is not ready, so it is off the critical path.

## Free-tier reality

- **The sandbox is included on the free Individual tier** — "no free VM" is not the blocker.
- **The account's active agent profile is `openhands/deepseek-v4-flash`** served by
  OpenHands' managed proxy (`api_key_set: false`) — i.e. the free DeepSeek route is the
  default; no BYOK needed to start.
- **Measured cost: ~$0.009 per read-only conversation** (`metrics.accumulated_cost`).
- Reported cap (secondary source, not confirmed): **10 conversations/day** on Individual.

## Two ways to drive it

### A. Slack (no API key needed — the app is already linked)

The All-Hands-managed Slack app starts a conversation on a connected repo and posts the
result back to the channel. Daily rhythm:

1. Pick a bead (`bd ready`).
2. Ask the agent to implement **that bead id**, referencing the SDLC contract.
3. It opens a PR. School Core's review spine grades it like any other PR.
4. `bd close` only after the verdict, never on the agent's say-so.

### B. REST API — measured shapes

Base URL `https://app.all-hands.dev` (NOT `api.all-hands.dev`, which does not resolve).
All requests: `Authorization: Bearer $OPENHANDS_API_KEY`.

```
POST /api/v1/app-conversations
  {
    "initial_message": {"content": [{"type": "text", "text": "<task + bead id>"}]},
    "selected_repository": "branben/school-core",
    "selected_branch": "main",
    "title": "<short label>"
  }
  -> {"id": "<start task id>", "status": "WORKING"}      # async: NOT the conversation

GET  /api/v1/app-conversations/start-tasks?ids=<start task id>
  -> [ {"status": "SETTING_UP_SKILLS" | "WAITING_FOR_SANDBOX" | "READY" | "ERROR",
        "app_conversation_id": "<id>"} ]                  # NOTE: a JSON LIST

GET  /api/v1/app-conversations?ids=<app_conversation_id>
  -> [ { "execution_status": "finished" | "running" | "error" | ...,
         "sandbox_status": "RUNNING",
         "pr_number": [...], "pull_requests": [...],
         "metrics": {"accumulated_cost": 0.009...},
         "conversation_ui_url": "https://app.all-hands.dev/canvas/conversations/<id>" } ]

GET  /api/v1/app-conversations/<app_conversation_id>/git/changes
  -> [ {"status": "UPDATED", "path": ".openhands/memory/MEMORY.md"} ]

GET  /api/v1/app-conversations/<app_conversation_id>/git/diff?path=<path>
POST /api/v1/app-conversations/<app_conversation_id>/send-message
```

Notes measured the hard way:

- **The `?ids=` poll endpoints return a JSON *array*, not an object** — both
  `/start-tasks?ids=` and `/app-conversations?ids=` respond with `[{...}]`
  (see the shapes above). The adapter tolerates a bare dict or an `items` array,
  but the live API returns arrays; don't model the meaner shape as a dict.
- The start task lives **only** on the `start-tasks` endpoint; the conversation's own state
  is read via `?ids=` (the bare `/api/v1/app-conversations/<id>` path returns the SPA HTML).
- `git/changes` is also a JSON **array** of `{status, path}` entries. A non-array
  payload should be treated as an API failure, not as "no changes" — the adapter
  fails closed on that.
- Two fields matter: **`execution_status`** (is the run over?) and **`pull_requests`**
  (what to review). Babysit those, not the prose.
- `GET /api/v1/git/repositories/search` lists the repos the key can see — the API key
  carries your GitHub identity, so `branben/school-core` and `branben/sound-royale-ny`
  both resolve (checked).

## The warm-sandbox pattern (this is the "keep it warm" answer)

A fresh sandbox per conversation means a fresh clone and dependency install every time.
The conversation object exposes a `sandbox_id`, and the spec's `POST /api/v1/sandboxes`
creates one explicitly.

**INFERRED (not yet measured):** passing an existing `sandbox_id` when starting a
conversation so the clone + `setup.sh` persist across days. The `sandbox_id` field exists on
the start payload in the published spec and on the conversation object, but attaching a
second conversation to a live sandbox has not been exercised. Verify before relying on it.

## What is NOT in scope for OpenHands

- **The judge.** Keep school-core's two-judge review + verify gate as the quality gate.
  OpenHands writes code; school-core decides whether it ships. Do not let a cloud agent
  self-approve its own PR.
- **The local crew.** It runs on free providers (`openrouter/auto` for the coder,
  `nous/upstage/solar-mini-4-5:free` for the A2A fallback) on the `*/5` cron, and depends
  on no OpenHands credits at all.

## Related

- Bead: `school-core-kjme` — the crew-side backend (implemented; see "Implemented in this
  repo" above).
- `.openhands/microagents/school-core-sdlc.md` — the SDLC contract itself.
- `src/crew/openhands_cloud.py` — the adapter; `tests/test_crew_openhands_cloud.py` — its
  tests (scripted transport, no network).
