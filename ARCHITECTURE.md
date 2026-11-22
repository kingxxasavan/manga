# Anexis architecture

One brain, many ways in. Every interface (desktop deck, voice, terminal chat,
the one-file Jarvis client, the school server's sync, background check-ins)
talks to the same `AnexisApp`, the same agent loop and the same SQLite memory.
There is no second intelligence for voice or for autonomy.

```
 Electron frame (desktop/frame.js)          jarvis.py / anexis CLI          other copy (sync)
        │ spawns, holds token                     │ HTTP + token                  │ HTTP + token
        ▼                                         ▼                               ▼
 Supervisor (desktop/supervisor.py) ──► Brain: FastAPI (server/app.py + desktop/routes.py)
   restarts on code change,               │  middleware: RemoteGuard → LocalOnly → token check
   Windows Job Object (kill on close)     ▼
                                    AnexisApp (core/app.py)
          ┌──────────────┬──────────────┼───────────────┬───────────────┬──────────────┐
          ▼              ▼              ▼               ▼               ▼              ▼
     Agent loop     Model gateway    Memory         Tools + MCP     Voice engine    Background
   (core/agent.py)  (llm/*)        (memory/*)      (tools/*)       (voice/*)       loops
          │              │              │               │               │      initiative, canvas,
          ▼              ▼              ▼               ▼               │      sync, upkeep, scout
     TaskStore      Router → OpenAI-  SQLite: FTS5,  Registry/picker,   └──► same Agent.run_turn
   (core/tasks.py)  compatible client vectors, tasks, permissions,
                    + ModelScout      usage, audit   security/*
```

## Request flow (one turn)

1. A message arrives (`POST /chat`, a voice utterance, a check-in). The
   session is created first so STOP can name it.
2. `Agent.run_turn` stores the owner's message, recalls memories (FTS5 word
   match + vector similarity, ranked by confidence, importance, recency and
   use), and builds the system prompt: About Me, standing instructions,
   learned style, recalled memories, deadlines, conversation summary.
3. `_loop` asks the model with the ~12 tools that best fit the message
   (`Registry.pick`; `find_tools` widens it). Independent tool calls run in
   parallel unless one must ask first.
4. The first time the model calls a tool, the turn becomes a **task**
   (`core/tasks.py`). Each tool call is a step row, written as it starts and
   ends. The conversation is checkpointed after every finished step.
5. Each tool call goes through `permissions.decide()` (see SECURITY.md),
   may ask the owner (stream, deck or spoken approval), runs, and lands in the
   **audit log** with its risk class, verdict, reason and outcome.
6. Budgets bound the loop: `max_steps` rounds, `max_tool_calls`,
   `max_turn_seconds`, and `turn_context_chars` (old tool output is shortened
   in place past it).
7. The reply is stored with provider, model, memories used and task id. The
   learner runs in the background on the `small` job and stores what it
   learns **with provenance** (session and message ids).

A task that was cut off (restart, outage, STOP) is `interrupted` on the next
start, or `failed`/`cancelled`. `Agent.resume()` (and
`POST /tasks/{id}/resume`) reloads its checkpoint, rebuilds the system prompt,
tells the model which steps finished and which may or may not have happened,
and continues. Finished steps are never run again.

## Model gateway (`anexis/llm/`)

| Part | Job |
|---|---|
| `provider.py` | One client for any OpenAI-compatible server. Streams, parses tool calls, strips `<think>`, captures `usage`, classifies failures (transient, unreachable, quota, auth, missing model, bad request). Optional fields (`stream_options`, `reasoning_effort`) are dropped and remembered per model only after a call without them succeeds. |
| `router.py` | Picks the model for each job. Order: NVIDIA NIM, then Ollama Cloud, then local Ollama. Per job: the owner's model, then the scout's verified pick, then chat (never for `judge`, `embed`, `vision`). Retries 429/5xx with jittered backoff and Retry-After. Quota/auth rests a provider for 30 min. A 404/410 marks only that model down. Publishes `provider_switch`, `provider_restored`, `provider_problem`, `model_unavailable`. Every call goes to the usage sink. |
| `scout.py` | A model list is not proof a model works. The scout probes configured models with one tiny call (cached 24 h), and fills empty or broken jobs from the live catalog, ranked by name and then verified. The voice `judge` must also answer within `judge_budget_ms`. Picks live in the `kv` table and load before the first request. It suggests a `tools` model but never sets one. |

Jobs: `chat`, `tools` (fast tool calling), `coder`, `small` (learning,
summaries; reasoning off), `judge` (voice yes/no; reasoning off, no retries),
`embed`, `vision`.

Only two cloud providers are allowed: NVIDIA NIM (primary) and Ollama Cloud
(fallback). Ollama Cloud is added automatically when its key is set
(`[llm] auto_fallback`). Code generation can also use the owner's
already-signed-in Claude Code CLI (existing integration, not an API key).

## Memory (`anexis/memory/`)

One SQLite file, WAL mode. Schema changes are **versioned migrations**
(`migrations.py`, `PRAGMA user_version`), each atomic, with a backup copy
taken before an existing database is upgraded.

| Table | Holds |
|---|---|
| `sessions`, `messages` | Conversations. Voice, desktop and Jarvis share the agent but use their own session ids. |
| `memories` (+ `memories_fts`, `memory_vectors`) | What Anexis believes: kind, text, confidence, importance, source, pin, supersede chain, `origin` (provenance JSON). |
| `items` | Notes, todos, assignments, reminders (Canvas sync writes here). |
| `tasks`, `task_steps` | Durable agent work and checkpoints. |
| `model_usage` | One row per model call: provider, model, job, tokens (input, output, reasoning, cached), ms, retries, failure kind. |
| `audit_log` | One row per tool decision and outcome, arguments with secrets hidden. |
| `events`, `kv`, `tool_stats`, `tombstones`, `kv_times` | Event log, settings and caches, tool reliability, sync deletes. |

`memory.provenance(id)` (`GET /memory/{id}/why`) explains where a belief
came from: how it was learned, the owner's own words, older versions.
Upkeep (`consolidate.py`) summarises long chats, backfills vectors for the
current embedding model (and logs when none works), merges duplicates and
decays unused memories. It never deletes.

## Tools (`anexis/tools/`)

Built-ins (files, shell, Python, web, GitHub, notes, items, memory, desktop
control, Canvas) plus ~30 pinned MCP servers from `tools/manifest.yaml`, each
started with only the environment variables its entry names. Tiers: `safe`,
`write` (asks outside the workspace), `danger` (asks unless full control).
`security/shell_policy.py` adds the risk floor for shell and Python.

## Voice (`anexis/voice/`)

The Hail Mary JARVIS engine (AEC, Silero VAD, Smart Turn, Parakeet, Piper,
barge-in, spoken approvals) runs inside the brain and calls the same
`Agent.run_turn`. Its "was that for me?" judge uses the router's `judge` job.
When the judge cannot answer, unaddressed speech is ignored (fail closed).
Saying the name always works.

## Processes

The desktop frame starts the supervisor, which starts the brain and restarts
it when `anexis/*.py` changes (a file that does not parse is held back). On
Windows the brain is placed in a Job Object with kill-on-close, so it and
everything it started die with the supervisor, even if that is killed
outright. Commands and tool servers run in their own process groups, so STOP
and timeouts end whole trees.

## HTTP API (selected)

| Route | Purpose |
|---|---|
| `POST /chat` | One turn, streamed as NDJSON (text, tool, confirm, done, error). |
| `GET /tasks`, `GET /tasks/{id}` | Tasks and their steps. |
| `POST /tasks/{id}/resume`, `POST /tasks/{id}/cancel` | Continue or drop cut-off work. |
| `GET /usage?days=7` | Usage dashboard data. |
| `GET /models/health`, `POST /scout` | Provider state, verified picks, last switch; re-run the scout. |
| `GET /audit` | Tool decisions and outcomes. |
| `GET /memory/{id}/why` | Provenance of one memory. |
| `GET /events` | Everything happening, live (deck activity feed). |

## Where things are

```
anexis/llm/        provider client, router, scout
anexis/core/       app wiring, agent loop, tasks, initiative, doctor
anexis/memory/     store, migrations, learning, upkeep, sync, style
anexis/security/   shell policy, child environment, remote guard
anexis/tools/      registry, permissions, built-ins, MCP client
anexis/voice/      Hail Mary engine, simple wake engine
anexis/desktop/    routes, supervisor, terminal, setup, model picker
anexis/server/     HTTP API
```
