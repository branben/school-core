# Glossary

school-core uses **several words for one idea** and **one word for two ideas**.
That is the single biggest thing that makes the code hard to read from the
outside: an error message or a function signature assumes you already know
which vocabulary layer you are in.

This file names each term once, says what it means **here** (not in general),
and points at the file where it lives. Read the meaning, not the word.

Every citation below is a `file:line` pointer verified against `origin/main`
(commit `9e2b4ccc`). Line numbers drift with every change to the file they
point at — if a pointer looks wrong, search for the SYMBOL it names.

---

## People and jobs

**Agent** — one worker that does one job.
`src/crew/executor.py:207` takes an `agent_name`.

**Role** — the name of an agent's job (`coder`, `searcher`). Same thing as
"agent".
`src/core/router_experience.py:107` calls it a "routing context (role name)".

**Context** — the router's word for the same thing again: a role, plus
optionally a domain.
`src/core/router_experience.py:167` builds the key `stats[context][combo]`.

> **Agent / role / context are three names for one thing.** This is why a
> function's signature and its own docstring can look like they disagree.

**Combo** — a named route to a model, written `provider/model`, e.g.
`mistral/codestral-latest`. Despite the name it is **not** a combination of
things; it is one addressable way to reach a model.
`src/crew/executor.py:43` (`COMBO_MAP`).

**Combo map** — the table of which combo each role starts on.
`src/crew/executor.py:43`.

**Router** — the thing that picks a combo for a role. It is *epsilon-greedy*:
it usually picks the best-known combo, and occasionally tries another to keep
learning. `src/crew/executor.py:207` (`select_combo`),
`src/core/router_experience.py:258`.

---

## How a call reaches a model

**Gateway** — the local HTTP service that sits in front of the model
providers. `src/crew/executor.py:15` (`OMNIROUTE_BASE =
http://localhost:20128/v1`).

**Protocol** — the *shape* of an API call. Two exist: `chat` (an OpenAI-style
`/chat/completions` request) and `a2a` (a JSON-RPC `message/send` request).
Same gateway, same credential, different request format.
Both branches are in the code, not added by one PR: the a2a branch is
`src/crew/executor.py:309` (`A2A = "a2a"`) and
`src/crew/executor.py:367` (`_a2a_call`); the chat branch is
`src/crew/executor.py:324` (`_omniroute_call`).

**A2A** — "agent to agent". A JSON-RPC protocol the gateway exposes at
`/a2a`. Exactly **one** combo uses it: `a2a/antigravity`.
`src/crew/executor.py:16` (`A2A_BASE`),
`src/crew/executor.py:69` and `src/crew/executor.py:70` (the two roles that
map to it).

**Transport** — the object that actually carries a request to the gateway and
can serve tools. **Not** the same as protocol.
`src/crew/phase_orchestrator.py:44`; it is the `transport` parameter of
`call_model`, declared at `src/crew/executor.py:533`.

> **`transport` and `protocol` are different words, and conflating them costs
> a reader.** PR #214 named its new "protocol" concept off `transport`
> precisely because `transport` was already taken.

---

## The pipeline

**Phase** — one step of the work: `prime`, `plan`, `implement`, `validate`,
`review`, `pr`. `src/crew/phase_orchestrator.py:19` (`PHASES`).

**Crew** — the set of agents dispatched together to finish one issue.
`src/crew/crew_dispatch.py:1`.

**Bead** — a tracked task, managed with the `bd` command. `AGENTS.md:3`.

**Acceptance criteria** — the checklist a bead must meet before it can be
closed. `AGENTS.md:3` (`bd prime` for the workflow).

**Acceptance predicate** — the one code path that decides whether work is
accepted. It used to exist in three places that disagreed by construction.
`src/core/acceptance.py:1`.

---

## Checks and reviews

**Gate** — a script that exits **non-zero** when a rule is broken. A rule
written in prose is *not* a gate until something checks it. 33 Python scripts
live directly in `scripts/` (there are also 13 shell scripts there); 7 of the 33 are wired
into a gate, and the other 26 are not.
`tests/test_enforcement_is_wired.py:14`.

**Review gate** — the mechanical PR check. It deliberately does not ask a
model "does this look good?", because an opinion is not a merge criterion.
`scripts/review_gate.py:4`.

**Verify gate** — runs the student's code in a sandbox *before* the critic
judges it: "the compiler runs before the critic speaks".
`src/review/verify_gate.py:4`.

**Lens** — one axis a reviewer judges on: correctness, security,
completeness. `lenses/__init__.py:70`.

**Adversarial review** — two judges hunting for defects in a student's output:
a CTO on correctness and security, a COO on completeness.
`src/core/director.py:422`.

---

## Working vocabulary

**Slug** — a GitHub `owner/name` identifier, e.g. `branben/school-core`.
**Not** a model name. `src/core/repo_reader.py:25`.

**Worktree** — a second checkout of the repository, so two pieces of work can
proceed without overwriting each other. `src/core/leaf.py:149`.

**RED / GREEN** — RED: a test that fails *for the right reason*, proving the
defect exists. GREEN: the same test passing once the fix lands. A test that
was already green proves nothing. `scripts/check_tdd.py:2`.

**Commit / push / pull request** — a commit is a saved change; a push sends
commits to the remote; a pull request asks for them to be merged. `AGENTS.md:89`.

---

## Reading an error message here

Two errors account for most of the confusion.

**`TypeError: float() argument must be a string or a real number, not
'NoneType'`**
Means: something passed "no value" where a number was expected, and the code
tried to convert it. `src/tools/omni_relay.py:366` does `float(timeout)`, so
the thing that was missing was a **timeout** — not the code. Fixed by PR #212
(bead `school-core-jqaf`); open at the time of writing.

**`ExecutorError: OMNIROUTE_API_KEY is not set ...`**
Means: no credential for the local gateway was found, so the request never
left the machine. `src/crew/executor.py:303`.

**The general rule.** A `TypeError` from Python's own type machinery tells you
about the *shape of a value at this point*; it does not tell you whether the
intent behind that value was right. Read it as "this word was the wrong shape
here", then find where that word came from: often one hop upstream of the
traceback, and often a missing value rather than a broken one.

---

## Known synonym sets (read this before assuming a word is precise)

| One idea | Words used for it | Where |
|---|---|---|
| a worker and its job | agent / role / context | `src/crew/executor.py:207`, `src/core/router_experience.py:107`, `src/core/router_experience.py:167` |
| a route to a model | combo | `src/crew/executor.py:43` |
| the table of those routes | combo map (`COMBO_MAP`) | `src/crew/executor.py:43` |
| a call's request shape | protocol | `src/crew/executor.py:309`, `src/crew/executor.py:367` |
| a request carrier | transport | `src/crew/phase_orchestrator.py:44` |
| a repo identifier | slug | `src/core/repo_reader.py:25` |

If you are about to use one of these words in a new file, pick the row's
canonical term and use it consistently — that is the whole point of the table.
