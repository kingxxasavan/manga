# Open-source repository evaluation

Date: 2026-11-20/21. Metadata (license, last push, archived, latest release,
stars, open issues) was read live from the GitHub API. Architecture notes
come from each project's documentation and repository layout.

**Depth of this pass:** metadata and documented architecture only. No
candidate has been cloned into a sandbox, had its install scripts reviewed or
its tests run yet. Section E of the brief (clone, inspect, isolated install,
tests, proof of concept) is the required next step before any REUSE or ADAPT
below becomes a dependency.

## How each was judged

Fit with the Anexis rules came first: Anexis keeps control of memory, auth,
permissions, task execution, events, model selection and UI. Only NVIDIA NIM
and Ollama Cloud are allowed as cloud AI. No new paid keys. A candidate that
would replace the brain, add a second memory store, or require another AI
provider is not a fit, however popular.

## Results

| Repository | License | Lang | Last push / release | Decision | Why |
|---|---|---|---|---|---|
| [modelcontextprotocol/python-sdk](https://github.com/modelcontextprotocol/python-sdk) | MIT | Python | 2026-11-17 / v2.3.0 | **REUSE** (already) | Anexis's MCP client is built on it (`mcp>=2`). |
| [modelcontextprotocol/servers](https://github.com/modelcontextprotocol/servers) | per server (repo: NOASSERTION) | TS/Py | 2026-11-19 / v2.5.0 | **REUSE** (already) | Pinned in `tools/manifest.yaml`, isolated env per server. Check each server's own license when adding one. |
| [microsoft/playwright-python](https://github.com/microsoft/playwright-python) | Apache-2.0 | Python | 2026-11-20 / v1.65.2 | **REUSE** | The base for structured browser control. Already reached through the Playwright MCP server (`browser_*` tools in use). A direct adapter is the next step for multi-step flows that need state across calls. |
| [browser-use/browser-use](https://github.com/browser-use/browser-use) | MIT | Python | 2026-11-21 / 1.0.7 | **REFERENCE** (optional plugin later) | Strong LLM-driven browsing, but it brings its own agent loop and model wrappers. Usable only behind an adapter that points it at the Anexis router (OpenAI-compatible NIM) and the Anexis permission check. |
| [browserbase/stagehand](https://github.com/browserbase/stagehand) | MIT | TS | 2026-11-21 / 3.7.4 | **REJECT** | A second browser stack in TypeScript, aimed at Browserbase's hosted browsers. Duplicates Playwright. |
| [anomalyco/opencode](https://github.com/anomalyco/opencode) | MIT | TS | 2026-11-21 / v1.19.6 | **ADAPT** (second coding backend) | A terminal coding agent that speaks to OpenAI-compatible providers, so it can run on NVIDIA NIM within the API policy. Fits the existing `coder/claude.py` pattern: a subprocess in the project folder, the result parsed, the run audited. Needs a proof of concept. |
| [OpenHands/OpenHands](https://github.com/OpenHands/OpenHands) (moved from All-Hands-AI) | MIT | TS (+Py) | 2026-11-21 | **REFERENCE** | Its architect/developer/tester role split and event-stream design are the model for Phase 4. Running it means Docker sandboxes and its own agent server, which would replace the Anexis loop. |
| [Aider-AI/aider](https://github.com/Aider-AI/aider) | Apache-2.0 | Python | 2026-05-22 / v0.86.0 (2025-08) | **REFERENCE** | Its tree-sitter repository map is the right idea for repository indexing. Releases have slowed (none since Aug 2025), so not a dependency. |
| [mem0ai/mem0](https://github.com/mem0ai/mem0) | Apache-2.0 | Python | 2026-11-18 | **REFERENCE** | Its add/update/delete/no-op memory ops match what `memory/learn.py` already does. Adopting it would add a second store beside SQLite. |
| [topoteretes/cognee](https://github.com/topoteretes/cognee) | Apache-2.0 | Python | 2026-11-20 / v1.6.10 | **REFERENCE** | Knowledge-graph extraction design for Phase 3. Its graph and vector database backends are more than one owner needs. Build the graph in SQLite tables instead. |
| [letta-ai/letta](https://github.com/letta-ai/letta) | Apache-2.0 | – | 2026-10-18 / 0.16.8 | **REJECT** | A full stateful agent server with its own memory. It would replace the brain, not plug into it. |
| [microsoft/autogen](https://github.com/microsoft/autogen) | CC-BY-4.0 | Python | **archived** | **REJECT** | Archived. Do not build on it. |
| [langchain-ai/langgraph](https://github.com/langchain-ai/langgraph) | MIT | Python | 2026-11-20 / 1.2.24 | **REFERENCE** | Durable graphs and checkpointing informed `core/tasks.py`. Taking the framework would duplicate the agent loop and the task store that now exist. |
| [openinterpreter/openinterpreter](https://github.com/openinterpreter/openinterpreter) (moved) | Apache-2.0 | Rust (now) | 2026-11-21 | **REFERENCE** | Rewritten in Rust. Computer control is already built in (`tools/builtin/desktop.py`). |
| [asg017/sqlite-vec](https://github.com/asg017/sqlite-vec) | Apache-2.0 | C | 2026-05-18 / v0.1.9 | **ADAPT later** | Vector search inside SQLite. Today's numpy search is fine for hundreds of memories. Revisit past ~10k, behind `Memory._nearest`. |
| [agronholm/apscheduler](https://github.com/agronholm/apscheduler) | MIT | Python | 2026-11-18 / 3.11.3 | **REFERENCE** (possible REUSE in Phase 9) | Persistent scheduled jobs. The current asyncio loops are enough until scheduled tasks are user-defined. |
| [dbader/schedule](https://github.com/dbader/schedule) | MIT | Python | 2024-05-25 | **REJECT** | Unmaintained since 2024, no persistence. |

## Registry of what is integrated today

`tools/manifest.yaml` is the registry for tool servers: name, package, pinned
version, type, the environment it may see, enabled or not. `anexis tools sync`
installs exactly those versions. Python dependencies are pinned through
`uv.lock`.

Missing (roadmap): `last_checked`, `local_modifications`, `security_notes`
and an upstream update check that runs the matching tests before a pin moves.

## Next actions

1. Sandbox proof of concept for **opencode** on NVIDIA NIM as a second coding
   backend behind the existing code-task tool and permissions.
2. Direct **Playwright** adapter for stateful multi-step browser tasks, with
   every navigation and form submit going through the audit log and approvals.
3. Read cognee's and OpenHands' designs in detail before Phases 3 and 4.
