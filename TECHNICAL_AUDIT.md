# Anexis technical audit

Audit date: 2026-11-20. Scope: the whole repository at `de9dc2e` (v0.3.0), the
running desktop install's logs and database (read through a read-only backup
copy), and live probes of the two configured cloud model providers.

Every finding below is backed by something observed, not inferred from file
names. Where a number appears, it was measured.

## 1. What exists and works

Anexis is far from a prototype. About 20k lines of Python/JS with a coherent
design:

| Area | State |
|---|---|
| FastAPI brain (`anexis/server`, `anexis/desktop/routes.py`) | Solid. Token auth, DNS-rebinding guard (`LocalOnly`), streaming NDJSON chat, live event feed. |
| Agent loop (`anexis/core/agent.py`) | Works. Tool picking by relevance, parallel independent tool calls, stop/cancel, background learning. |
| Memory (`anexis/memory`) | SQLite + FTS5 + vector table, ranking by confidence/importance/recency/use, supersede-with-history, typo-tolerant recall, two-way sync with tombstones. |
| Models (`anexis/llm`) | One OpenAI-compatible client, provider failover with cooldown, `<think>` stripping, tool-less fallback. |
| Tools | ~25 built-ins, MCP client for 30 pinned servers with per-server env isolation, desktop control, Canvas. |
| Coding | Claude Code headless runner with limit detection, fallback coder with command guards. |
| Desktop | Electron frame, supervisor that hot-restarts the brain and refuses to restart into a file that does not parse. |
| Voice | Hail Mary JARVIS engine (AEC, VAD, Parakeet, Piper, barge-in, spoken approvals). |
| Autonomy | Hourly initiative with quiet hours and a daily cap, off/ask/act levels. |
| Tests | 446 tests, real SQLite/HTTP/MCP, scripted model. |

The right move is to harden and extend this, not to replace it.

## 2. Critical findings (measured on the live install)

### C1. Voice cancels 77% of its own turns
* Database: the `voice` session holds 238 user utterances and 236 assistant
  rows; **182 are `(stopped before finishing)`**, 54 are real answers.
* Server log: 164 `attention judge unavailable (TimeoutError)` lines since the
  last brain start (one evening).
* Cause, traced through the code:
  1. `voice/hailmary/engine.py::JudgeLLM` asks the router for the `small`
     role. The live config sets only `chat`, so `small` silently falls back to
     the chat model, a 1T-parameter reasoning model.
  2. That model took **13.7 s** to answer an 8-token yes/no probe and spent 7
     of the 8 tokens on hidden reasoning, returning an empty answer. The judge
     timeout is 1.5 s, and `JudgeLLM` also drops `max_tokens`.
  3. In smart mode `conversation.py` refreshes the follow-up window on every
     utterance it hears, and `Attention.decide` accepts anything inside that
     window when the judge returns `None`. Background speech in the room is
     therefore always accepted, and each accepted utterance cancels the turn in
     flight.
* Effect: most voice requests never finish, and each cancelled turn still spent
  model calls.
* The Hail Mary logic is unchanged from the original project. It relied on a fast
  judge model. Anexis's adapter broke that assumption.

### C2. Semantic memory has never worked
* `memory_vectors` has **0 rows** for 46 live memories. Consolidation logs
  `"embedded": 0` with no error.
* The configured embedding model is **listed by NVIDIA's `/models` but returns
  HTTP 404 when called** on this account. The built-in default
  (`nvidia/nv-embedqa-e5-v5`) returns **HTTP 410 end of life**.
* `desktop/models.py::heal()` only checks whether a name is *listed*, so it
  cannot detect this. Nothing probes a model before trusting it.
* Recall has been running on FTS5 word match only.

### C3. No working fallback provider
* The live config defines only NVIDIA. `OLLAMA_API_KEY` is set, but no Ollama
  Cloud provider is configured, so one NVIDIA outage or rate limit means no
  answers at all.
* When probed, Ollama Cloud answered **HTTP 402 (usage credits required)** for
  three models. The router has no notion of quota errors: it would rest the
  provider for 60 s and keep retrying it.

### C4. The built-in model defaults are dead
`config.DEFAULT_PROVIDERS` names `meta/llama-3.3-70b-instruct` (no longer
listed by NVIDIA) and `nvidia/nv-embedqa-e5-v5` (410 Gone). A fresh install
without a preset would start unable to chat or embed.

## 3. High-severity findings

### H1. Remote server exposes PC-control routes
When bound beyond loopback (the documented school-server setup:
`ANEXIS_HOST=0.0.0.0`, plain HTTP), `desktop/routes.attach()` is still called
unconditionally. One static bearer token then protects:
`/terminal` (an interactive shell that also accepts an arbitrary `argv`),
`/files/open`, `/setup` (writes API keys), `/settings` (can switch control to
`full`), `/app/restart`, model installs and Canvas session upload. Remote
clients (`jarvis.py`, CLI, sync) use none of these.

### H2. Full control has no floor for destructive commands
With `control = "full"` (the live setting), `permissions.decide()` returns
`allow` for every tool, including `run_shell` with `Remove-Item -Recurse`,
`format`, `git push --force` or `reg delete`. There is no command
classification.

### H3. Secrets leak into model-driven child processes
The supervisor puts `ANEXIS_TOKEN` in the brain's environment. `run_shell`,
`run_python` and the Claude Code runner pass the full `os.environ` to their
children. A prompt-injected page could have the model read and send that token
out. MCP servers already get an isolated environment; these tools do not.

### H4. No persistent record of what the agent did
Tool activity lives in an in-memory deque of 200 events. The `events` table
holds 46 rows in total. There is no durable audit trail of which tool ran with
which arguments, why it was allowed, and how it ended.

### H5. Long work does not survive a restart
A turn is a coroutine. The supervisor restarts the brain on every `.py` save,
voice barge-in cancels turns, and STOP cancels turns. Nothing is checkpointed:
completed tool steps are lost and cannot be resumed.

## 4. Medium findings

| # | Finding | Evidence |
|---|---|---|
| M1 | Router has no retries or backoff. One transient 429/5xx moves straight to the next provider, or fails outright with one provider. | `llm/router.py::chat` |
| M2 | Every error rests the whole provider, including a 404 for one retired model or a 400 for one oversized request. | `_rest()` on any `ProviderError` |
| M3 | Provider switches are silent: no event, no record, no user notice. | router |
| M4 | No token or usage accounting anywhere. NVIDIA and Ollama return `usage`, but it is discarded. | provider |
| M5 | No control over reasoning effort or `max_tokens`. Reasoning models burn tokens on trivial jobs (judge, extraction). | provider |
| M6 | Schema changes are ad hoc (`_add_sync_columns`). `PRAGMA user_version` is 0, there is no backup before upgrade, and there are no versioned migrations. | `memory/store.py` |
| M7 | Learned memories record `source = "learned"` but not which conversation or message they came from, so Anexis cannot explain *why* it believes something. | `memories` schema |
| M8 | Agent loop is bounded by step count only: no wall-clock budget, no tool-call budget, no context compaction within a turn. Tool outputs accumulate in the prompt. | `core/agent.py` |
| M9 | One SQLite connection is shared between the event loop and `asyncio.to_thread` work (`/sync`). Transactions from both can interleave. | `server/app.py::sync_answer` |
| M10 | Consolidation swallows embedding failures silently. | `memory/consolidate.py` |
| M11 | `delete_item` is a SAFE-tier tool, so it deletes user data without asking even under `ask` control, and the delete syncs to the other device. | `tools/builtin/core.py` |

## 5. Low findings and noise

* An MCP server prints `Loading configuration from .env file...` to stdout,
  which corrupts the JSON-RPC stream (9 tracebacks). It is harmless but noisy.
* `/voice/transcribe` (simple engine) fails with
  `TypeError: open() got an unexpected keyword argument 'metadata_errors'`, a
  PyAV vs faster-whisper version mismatch in the bundled runtime. Pin `av`
  with faster-whisper in the `voice` extra.
* `listener is falling behind, dropping microphone audio` appears 23 times. The
  audio callback queue overflows when the event loop is busy. Watch after C1
  is fixed, since cancelled turns kept the loop busy.
* The `/events` `aclose()` RuntimeError in old logs is already fixed in the
  current code.
* On Windows, the test suite runs fake programs (`tests/fake_claude.py`) that
  cannot start directly (WinError 193). See section 8.

## 6. Duplicate or disconnected functionality

* Model suggestion lives in `desktop/models.py` (UI side). The router has none,
  so runtime routing cannot use it. The new model scout reuses those patterns.
* `voice/wake.py` (simple engine) and `voice/hailmary` (JARVIS engine) both
  run turns on the same agent, which is correct (one brain). Each has its own
  session id, which keeps voice context apart from desktop chat.
* `tools/manifest.yaml` lists Desktop Commander as off. The built-in desktop
  tools cover the same ground.

## 7. Dependency notes

Runtime dependencies are lean (11 packages) and justified. Nothing to remove.
Recommended additions are kept to zero for this phase: retries, usage, task
state, migrations and the shell policy are all standard library plus what is
already installed.

## 8. Found while making the test suite run on Windows

The suite had only ever been run on Linux: 50 of 449 tests failed on the
owner's Windows PC. Most were test assumptions (fake `.py` programs started
directly, `/bin/sh`, `tzset`, `chmod`, `HOME` instead of `USERPROFILE`, a
child launched without `SYSTEMROOT`). Five were real product bugs on Windows:

| Bug | Effect | Fix |
|---|---|---|
| Killing the desktop app left the brain running | Orphaned brain, tool servers and commands after a crash or Task Manager kill | Windows Job Object with kill-on-close (`platform.KillOnClose`) |
| `&&` and `\|\|` in `run_shell` | Windows PowerShell 5.1 rejects the whole line, and models write `&&` constantly | Rewritten to `; if ($?) { … }` when the shell is 5.1 |
| A command starting with a quoted path | PowerShell prints the path instead of running it | Call operator `&` added |
| `file:///C:/…` arguments | Read as `/C:/…`, so files inside the workspace asked for permission | Drive-letter aware parsing |
| Initiative daily limit | Checked against the check-in time, counted against the wall clock | One time for both |

A program given as a `.py` script now runs with Anexis's own Python on every
system (`platform.program_argv`).

## 9. What was changed in response

See `ROADMAP.md` (status column) and `ARCHITECTURE.md`. The fixes for C1–C4,
H1–H5 and M1–M8, M10 and M11 are in the `anexis/foundation` branch with tests.
