# Anexis roadmap

Evidence for every item is in `TECHNICAL_AUDIT.md`, the design in
`ARCHITECTURE.md`, the controls in `SECURITY.md`, and the open-source
decisions in `docs/REPOSITORY_EVALUATION.md`.

Branch: `anexis/foundation`, cut from `main` @ de9dc2e. It does not include
the uncommitted voice and deck edits on `main`, and touches none of the same
lines.

## Phase 1 (foundation): done

| Item | Where | Verified by |
|---|---|---|
| Failure classification (transient, unreachable, quota, auth, missing model, bad request) | `llm/provider.py` | `test_gateway.py`, live NVIDIA and Ollama Cloud |
| Bounded retries with jitter and Retry-After; quota and auth rest a provider; a gone model is skipped, not the provider | `llm/router.py` | `test_gateway.py` |
| Per-job models: `judge` never falls back to chat; `small`/`judge` with reasoning off | `llm/router.py` | `test_gateway.py`, live: judge 13.7 s → 0.2 s |
| Optional fields dropped and remembered only after a call without them works | `llm/provider.py` | `test_gateway.py`, live: mistral-large-4 |
| Token usage on every call, `GET /usage` | `model_usage` table | `test_gateway.py`, `test_tasks.py` |
| Switch, restore, quota and gone-model events | router → event bus and event log | `test_gateway.py` |
| NVIDIA NIM primary, Ollama Cloud fallback (added when its key is set), dead default names removed | `config.py` | `test_config.py` |
| Model scout: real probes, cached, fills empty or broken jobs, suggests a `tools` model | `llm/scout.py`, `POST /scout`, `GET /models/health` | `test_scout.py`, live |
| Vector backfill after a working embed model is found; embed failures logged | `memory/consolidate.py` | live scout run |
| Versioned migrations, backup before upgrade | `memory/migrations.py` | `test_migrations.py`, copy of the live DB (v0 → v2) |
| Command risk classes; destructive and privileged always ask | `security/shell_policy.py` | `test_security.py` (38 cases) |
| Secrets kept out of model-driven programs | `security/env.py` | `test_security.py` (real child process) |
| Remote guard and wrong-token lockout | `security/remote.py` | `test_security.py` |
| Audit log of every tool decision, `GET /audit` | `audit_log` table | `test_tasks.py` |
| Voice judge on the fast `judge` job, fail closed | `voice/hailmary/engine.py`, `attention.py` | `test_voice_judge.py` |
| Windows Job Object: the brain dies with the app | `platform.KillOnClose` | `test_platform.py`, `test_supervisor.py` |
| PowerShell 5.1 `&&`/`\|\|`, quoted program paths, Windows file URIs, `.py` programs | `platform.py`, `permissions.py` | existing suites now pass on Windows |

## Phase 2 (intelligence): started

| Item | State |
|---|---|
| Durable tasks: steps, checkpoints, interrupted on restart | done (`core/tasks.py`) |
| Resume without redoing finished steps (`Agent.resume`, `POST /tasks/{id}/resume`), cancel | done |
| Turn budgets (tool calls, wall clock, context) and in-turn compaction | done |
| "Only claim what a tool result shows" rule in the system prompt | done |
| Planner (decompose into steps before acting), task classification (question / research / computer / coding / long-running / needs approval), verification step | next |
| Parallel independent steps across a plan | next |

## Phase 3 (memory): started

| Item | State |
|---|---|
| Provenance on learned memories, `GET /memory/{id}/why` | done |
| Knowledge graph (people, projects, events, goals as entities and relations, in SQLite) | next; design from cognee (reference only) |
| Contradiction handling beyond "replace", memory expiry policies | next |

## Next, in order

1. **Deck panels** for tasks (with resume), usage, the audit log and provider
   health. The API is ready. Left alone so far because `ui/js/main.js` has
   uncommitted edits on `main`.
2. **Planner** in the agent loop for multi-step requests (Phase 2).
3. **Knowledge graph** tables and retrieval (Phase 3).
4. **Second coding backend**: opencode on NVIDIA NIM, after a sandboxed proof
   of concept (see the repository evaluation).
5. **Playwright adapter** for stateful browser workflows, every navigation and
   submit audited and approved by risk.
6. **Plugin manifest** (`status / connect / disconnect / sync / tools /
   health_check`) over the existing MCP manifest.
7. **Voice event protocol** (LISTENING, WAKE_DETECTED, … IDLE) exposed to the deck.
8. **Device identities** and per-device tokens for the PC and school server.
9. Phases 9–10 from the brief: user-defined schedules, autonomy levels 0–4
   mapped onto off/ask/act plus the risk floor, production hardening.

## On your live install (nothing there was changed)

These fixes take effect once this branch is merged into the app folder. Until then:
* Ollama Cloud answers HTTP 402 (it needs usage credits), so there is no
  working fallback either way.
* Your chat model (mistral-large-4, 1T) takes 13–20 s per call. Setting the
  `tools` job to `nvidia/nemotron-3.5-lightning-30b-a3b` in Models makes tool
  steps much faster. The scout suggests it but never sets it.
