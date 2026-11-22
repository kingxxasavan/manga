"""The chat loop: build context, ask the model, run tools, repeat, then learn.

A turn that uses tools is also a task (core/tasks.py): each tool call is a
step written down as it happens, the conversation is checkpointed after every
finished step, and every tool decision goes to the audit log. A turn is
bounded by steps, tool calls, wall clock time and context size."""

from __future__ import annotations

import asyncio
import platform as host_platform
import time
from collections.abc import Awaitable, Callable
from datetime import datetime

from anexis.config import Settings
from anexis.core.tasks import CANCELLED, FAILED, INTERRUPTED, RESUMABLE, RUNNING, SUCCEEDED, TaskStore
from anexis.llm.provider import ProviderError
from anexis.llm.router import AllProvidersFailed
from anexis.memory.store import Memory, quality
from anexis.memory.style import THINKING_KEY, style_lines
from anexis.security.shell_policy import assess
from anexis.tools.base import Tool, ToolContext
from anexis.tools.builtin.core import due_soon
from anexis.tools.permissions import decide
from anexis.tools.registry import Registry

MODES = ("general", "school", "work", "project")
ABOUT_BUDGET = 3000  # characters of About Me always sent
LESSON_BUDGET = 1500  # characters of standing instructions always sent

SYSTEM = """You are {name}, a personal assistant that lives on your owner's own computer ({system}). You help with school, work and whatever projects they are thinking through.

Now: {now}. Mode: {mode}.

How to behave:
- Talk like a sharp friend: direct, short, no filler. Match how the owner talks.
- Use what you know about the owner below. Never ask for something you already know.
- Use tools when they help instead of guessing. If none of the offered tools fit, call find_tools.
- When you need several things that do not depend on each other, ask for all of those tools in the same step. They run at the same time.
- If the owner declines a tool, do not retry it. Say what you wanted to do and carry on.
- For school work (what is due, missing work, assignments, class slides) use the canvas_ tools and list_items. If they say Canvas is not connected, tell the owner to open Keys and press Sign in with my browser, and stop there.
- Never sign in to websites yourself and never look for, read or use the owner's passwords, saved logins or tokens. When something needs a login, ask the owner to do it.
- Never invent facts, sources, file contents or tool results. If you do not know, say so.
- Only say something was done when a tool result shows it worked. If a tool failed or was declined, say so plainly.
- You learn automatically from the conversation. Call remember only when asked to remember something.
{control}{about}{lessons}{style}{recalled}{due}{summary}"""


FULL_CONTROL = (
    "- You have full control of this computer. Tools run without asking first, so "
    "think before anything that deletes, overwrites, sends or spends, and say what you did.\n"
)


def _block(title: str, lines: list[str]) -> str:
    return f"\n{title}\n" + "\n".join(f"- {line}" for line in lines) + "\n" if lines else ""


async def _deny(tool: Tool, args: dict, reason: str) -> bool:
    return False


class BudgetExceeded(Exception):
    """A turn ran into one of its limits. The message says which, for the owner."""


def compact(messages: list[dict], limit: int, keep_last: int = 6) -> int:
    """Shrinks old tool outputs in place until the conversation fits `limit`
    characters. The system prompt, the owner's words and the newest messages
    are never touched. Returns how many characters were saved."""
    size = sum(len(str(m.get("content") or "")) for m in messages)
    saved = 0
    for m in messages[1:-keep_last] if len(messages) > keep_last + 1 else []:
        if size <= limit:
            break
        body = str(m.get("content") or "")
        if m.get("role") == "tool" and len(body) > 500:
            short = body[:300] + f"\n... ({len(body) - 300} more characters left out to save room)"
            size -= len(body) - len(short)
            saved += len(body) - len(short)
            m["content"] = short
    return saved


class Agent:
    def __init__(self, settings: Settings, memory: Memory, router, registry: Registry, learner=None, events=None,
                 tasks: TaskStore | None = None):
        self.events = events
        self.settings = settings
        self.memory = memory
        self.router = router
        self.registry = registry
        self.learner = learner
        self.tasks = tasks or TaskStore(memory, events.publish if events else None)
        self._background: set[asyncio.Task] = set()

    async def drain(self) -> None:
        """Wait for background learning to finish. Used on shutdown and in tests."""
        while self._background:
            await asyncio.gather(*list(self._background), return_exceptions=True)

    def _fit(self, history: list[dict]) -> list[dict]:
        """Newest messages that fit the character budget. Small local models have
        small context windows, and when they overflow the model silently loses
        the start of the prompt, which is where its instructions are."""
        kept, used = [], 0
        for message in reversed(history):
            used += len(message["content"])
            if used > self.settings.history_chars:
                break
            kept.append(message)
        return kept[::-1]

    def _about(self) -> list[str]:
        lines, used = [], 0
        for row in sorted(self.memory.pinned(), key=lambda m: -m.importance):
            if used + len(row.text) > ABOUT_BUDGET:
                break
            lines.append(row.text)
            used += len(row.text)
        return lines

    def _lessons(self) -> list:
        """Standing instructions: what the owner told Anexis about how to behave.
        They apply to every reply, so they are always sent, strongest first,
        instead of waiting for a search to happen to find them."""
        now = time.time()
        rows = [m for m in self.memory.list("lesson", 200) if m.key != THINKING_KEY and not m.pinned]
        kept, used = [], 0
        for row in sorted(rows, key=lambda m: -quality(m, now)):
            if used + len(row.text) > LESSON_BUDGET:
                break
            kept.append(row)
            used += len(row.text)
        return kept

    async def _recall(self, text: str) -> tuple[list, list, object]:
        """(standing instructions, memories that fit this message, the message as a vector)."""
        try:
            embedded = await self.router.embed([text], "query")
        except Exception:
            embedded = None
        tag, query_vec = (embedded[0], embedded[1][0]) if embedded else (None, None)
        lessons = self._lessons()
        shown = {m.id for m in lessons}
        recalled = [
            m for m in self.memory.search(text, self.settings.recall_k, query_vec, tag)
            if not m.pinned and m.id not in shown and m.key != THINKING_KEY
        ]
        return lessons, recalled, query_vec

    async def system_for(self, text: str) -> str:
        """The instructions the model would get for this message. Used by `anexis train`."""
        lessons, recalled, _ = await self._recall(text)
        return self._system({"mode": "general", "summary": ""}, recalled, lessons)

    def _system(self, session: dict, recalled: list, lessons: list) -> str:
        due = [f"{i['title']} ({i['type']}, due {i['due_at']})" for i in due_soon(self.memory)]
        summary = f"\nEarlier in this conversation: {session['summary']}\n" if session["summary"] else ""
        return SYSTEM.format(
            name=self.settings.name,
            now=datetime.now().astimezone().strftime("%A %Y-%m-%d %H:%M %Z"),
            mode=session["mode"],
            system=f"{host_platform.system()} {host_platform.release()}",
            control=FULL_CONTROL if self.settings.control == "full" else "",
            about=_block("About your owner (always true):", self._about()),
            lessons=_block("Standing instructions from your owner. Follow them in every reply:", [m.text for m in lessons]),
            style=_block("How your owner talks and thinks (learned from their own messages):", style_lines(self.memory)),
            recalled=_block(
                "Things you remember that may matter right now:",
                [f"[{m.kind}] {m.text}" for m in recalled],
            ),
            due=_block("Due in the next week:", due),
            summary=summary,
        )

    async def run_turn(
        self,
        session_id: str | None,
        text: str,
        emit: Callable[[dict], None] | None = None,
        confirm: Callable[[Tool, dict, str], Awaitable[bool]] | None = None,
        mode: str | None = None,
    ) -> dict:
        emit = emit or (lambda event: None)
        sid = self.memory.ensure_session(session_id, mode if mode in MODES else None)
        session = self.memory.session(sid)
        history = self._fit(self.memory.history(sid, self.settings.history_messages))
        said_id = self.memory.add_message(sid, "user", text)

        lessons, recalled, query_vec = await self._recall(text)
        messages: list[dict] = [{"role": "system", "content": self._system(session, recalled, lessons)}]
        messages += [{"role": m["role"], "content": m["content"]} for m in history]
        messages.append({"role": "user", "content": text})
        result = {"session_id": sid, "text": "", "tools_used": [], "memories_used": [m.public() for m in recalled]}
        return await self._finish_turn(sid, text, said_id, messages, query_vec, recalled, result, emit, confirm, task_id=None)

    async def resume(self, task_id: str, emit: Callable[[dict], None] | None = None,
                     confirm: Callable[[Tool, dict, str], Awaitable[bool]] | None = None) -> dict:
        """Carries on with a task that was cut off, from its last checkpoint.
        Finished steps are not run again: the model is told what is already
        done, and that the step that was running when it stopped may or may
        not have happened."""
        emit = emit or (lambda event: None)
        task = self.tasks.get(task_id)
        if task is None:
            raise KeyError(task_id)
        messages = self.tasks.load_checkpoint(task_id)
        if task["status"] not in RESUMABLE or not messages:
            raise ValueError(f"Task {task_id} is {task['status']} and cannot be resumed.")
        sid = self.memory.ensure_session(task["session_id"])
        session = self.memory.session(sid)
        lessons, recalled, query_vec = await self._recall(task["objective"])
        messages[0] = {"role": "system", "content": self._system(session, recalled, lessons)}
        done = [s for s in task["steps"] if s["status"] in ("ok", "failed", "declined")]
        cut = [s for s in task["steps"] if s["status"] in (INTERRUPTED, "stopped", RUNNING)]
        note = "This task was interrupted and is being resumed. Do not repeat steps that already finished."
        if done:
            note += " Finished: " + "; ".join(f"{s['name']} ({s['status']})" for s in done[-12:]) + "."
        if cut:
            note += (" These were running when it stopped and may or may not have happened, so check before "
                     "doing them again: " + "; ".join(f"{s['name']} {s['args']}"[:200] for s in cut) + ".")
        messages.append({"role": "user", "content": note})
        self.tasks.set_status(task_id, RUNNING, error="")
        result = {"session_id": sid, "text": "", "tools_used": [], "memories_used": [m.public() for m in recalled],
                  "task_id": task_id, "resumed": True}
        return await self._finish_turn(sid, task["objective"], None, messages, query_vec, recalled, result, emit,
                                       confirm, task_id=task_id)

    async def _finish_turn(self, sid, text, said_id, messages, query_vec, recalled, result, emit, confirm, task_id):
        ctx = ToolContext(
            settings=self.settings, memory=self.memory, router=self.router, registry=self.registry,
            session_id=sid, confirm=confirm or _deny, emit=emit,
        )
        state = {"task_id": task_id, "objective": text, "said_id": said_id, "calls": 0, "started": time.monotonic()}
        try:
            reply = await self._loop(text, messages, query_vec, ctx, result, emit, state)
        except asyncio.CancelledError:
            # The owner pressed stop. Keep the conversation in a state the next
            # message can continue from.
            self.memory.add_message(sid, "assistant", "(stopped before finishing)", meta={"stopped": True})
            if state["task_id"]:
                self.tasks.set_status(state["task_id"], CANCELLED, error="stopped before finishing")
            raise
        except (AllProvidersFailed, ProviderError) as e:
            message = f"No model could answer right now. {e}"
            emit({"type": "error", "message": message})
            if state["task_id"]:
                self.tasks.set_status(state["task_id"], FAILED, error=message)
                result["task_id"] = state["task_id"]
            return {**result, "error": message}

        result.update(text=reply.content, provider=reply.provider, model=reply.model)
        if state["task_id"]:
            result["task_id"] = state["task_id"]
            self.tasks.set_status(state["task_id"], SUCCEEDED, result=reply.content)
        self.memory.add_message(
            sid, "assistant", reply.content,
            meta={"tools_used": result["tools_used"], "memories_used": [m.id for m in recalled],
                  "provider": reply.provider, "model": reply.model,
                  **({"task_id": state["task_id"]} if state["task_id"] else {})},
        )
        self.memory.mark_used([m.id for m in recalled])
        emit({"type": "done", **{k: v for k, v in result.items() if k != "text"}})

        if self.learner and self.settings.learn and said_id is not None:
            origin = {"session": sid, "message": said_id, "via": "learned in a conversation"}
            task = asyncio.create_task(self._learn(text, reply.content, origin))
            self._background.add(task)
            task.add_done_callback(self._background.discard)
        return result

    async def _loop(self, text, messages, query_vec, ctx, result, emit, state):
        stats = self.memory.tool_stats()
        reply = None
        # A fast model picked for tool calling does the whole loop when there is
        # one: deciding which tools to use is most of the waiting.
        role = "tools" if getattr(self.router, "has_role", lambda r: False)("tools") else "chat"
        try:
            for _ in range(max(1, self.settings.max_steps)):
                self._check_budget(state)
                saved = compact(messages, self.settings.turn_context_chars)
                if saved:
                    self.memory.log("context_compacted", {"saved_chars": saved, "task_id": state["task_id"]})
                offered = self.registry.pick(text, self.settings.max_tools, query_vec, stats, ctx.extra_tools)
                reply = await self.router.chat(
                    role, messages, [t.schema() for t in offered],
                    on_text=lambda piece: emit({"type": "text", "delta": piece}),
                )
                if not reply.tool_calls:
                    break
                if state["task_id"] is None:
                    state["task_id"] = self.tasks.create(text, ctx.session_id, meta={"message": state["said_id"]})
                    self.tasks.checkpoint(state["task_id"], messages)
                state["calls"] += len(reply.tool_calls)
                messages.append(reply.message())
                outputs = await self._run_tools(reply.tool_calls, ctx, result, state["task_id"])
                for tool_call, output in zip(reply.tool_calls, outputs):
                    messages.append({"role": "tool", "tool_call_id": tool_call.id, "content": output})
                self.tasks.checkpoint(state["task_id"], messages)
            else:
                note = (
                    f"I stopped because I hit my step limit of {self.settings.max_steps} tool rounds "
                    "before finishing. Tell me to keep going if you want."
                )
                emit({"type": "text", "delta": note})
                reply.content = note
        except BudgetExceeded as e:
            note = f"I stopped because {e}. Tell me to keep going if you want."
            emit({"type": "text", "delta": note})
            reply = reply or ChatResultLike()
            reply.content = note
        if not reply.content.strip():
            note = "I got an empty reply from the model. Ask again, and if it keeps happening run `anexis doctor`."
            emit({"type": "text", "delta": note})
            reply.content = note
        return reply

    def _check_budget(self, state: dict) -> None:
        if state["calls"] >= self.settings.max_tool_calls:
            raise BudgetExceeded(f"I used my limit of {self.settings.max_tool_calls} tool calls for one request")
        if time.monotonic() - state["started"] > self.settings.max_turn_seconds:
            raise BudgetExceeded(f"this has taken longer than my limit of {self.settings.max_turn_seconds:g} seconds")

    async def _learn(self, text: str, reply: str, origin: dict | None = None) -> None:
        try:
            await self.learner.learn(text, reply, origin=origin)
        except Exception as e:  # learning is a bonus, it must never break a chat
            self.memory.log("learn_failed", {"error": f"{type(e).__name__}: {e}"[:300]})

    async def _run_tools(self, tool_calls, ctx: ToolContext, result: dict, task_id: str | None = None) -> list[str]:
        """Runs one step's tool calls. When none of them has to ask the owner
        first they run at the same time; otherwise one by one, so questions
        come up one at a time. Results come back in the order asked."""
        def needs_asking(call) -> bool:
            tool = self.registry.get(call.name)
            return tool is not None and "_unparsed" not in call.arguments and decide(tool, call.arguments, self.settings)[0] == "ask"

        if len(tool_calls) > 1 and not any(needs_asking(c) for c in tool_calls):
            return list(await asyncio.gather(*(self._run_tool(c, ctx, result, task_id) for c in tool_calls)))
        return [await self._run_tool(c, ctx, result, task_id) for c in tool_calls]

    async def _run_tool(self, tool_call, ctx: ToolContext, result: dict, task_id: str | None = None) -> str:
        tool = self.registry.get(tool_call.name)
        if tool is None:
            return f"Error: there is no tool named {tool_call.name}. Use find_tools to look for one that fits."
        args = tool_call.arguments
        if "_unparsed" in args:
            return f"Error: the arguments for {tool.name} were not valid JSON, so it was not run. Send them again as one JSON object."
        risk = assess(tool.name, args)
        step = self.tasks.step_start(task_id, "tool", tool.name, args) if task_id else None

        def record(outcome: str, verdict: str, reason: str, output: str = "", ms: float | None = None) -> None:
            if step is not None:
                self.tasks.step_end(step, outcome, output, ms)
            try:
                self.memory.audit({"session_id": ctx.session_id, "task_id": task_id, "tool": tool.name,
                                   "args": _redact(args), "risk": risk.level, "verdict": verdict, "reason": reason,
                                   "outcome": outcome, "ms": ms, "preview": output[:300]})
            except Exception:  # the record must never stop the work
                pass

        def activity(status: str, **more) -> None:
            if self.events:
                self.events.publish({
                    "type": "activity", "tool": tool.name, "args": args, "status": status,
                    "session_id": ctx.session_id, "call": tool_call.id, **more,
                })

        verdict, reason = decide(tool, args, self.settings)
        if verdict == "ask":
            ctx.emit({"type": "tool", "name": tool.name, "args": args, "status": "asking", "risk": risk.level})
            activity("asking", reason=reason, risk=risk.level)
            if task_id:
                self.tasks.set_status(task_id, "awaiting_approval")
            try:
                allowed = await ctx.confirm(tool, args, reason)
            except asyncio.CancelledError:
                record("stopped", verdict, reason)
                raise
            if task_id:
                self.tasks.set_status(task_id, RUNNING)
            if not allowed:
                activity("declined")
                record("declined", verdict, reason)
                return "The owner declined to let this run. Do not try it again. Tell them what you wanted to do."
        ctx.emit({"type": "tool", "name": tool.name, "args": args, "status": "running"})
        activity("running")
        started = time.monotonic()
        try:
            output = str(await tool.handler(args, ctx))
            ok = not output.startswith("Error:")
        except asyncio.CancelledError:
            activity("stopped")
            record("stopped", verdict, reason, ms=(time.monotonic() - started) * 1000)
            raise
        except Exception as e:  # a broken tool must never take the conversation down
            output, ok = f"Error: the tool crashed ({type(e).__name__}: {e})", False
        ms = (time.monotonic() - started) * 1000
        self.memory.record_tool(tool.name, ok, ms)
        record("ok" if ok else "failed", verdict, reason, output, ms)
        result["tools_used"].append(tool.name)
        limit = self.settings.tool_output_chars
        if len(output) > limit:
            output = output[:limit] + f"\n... (cut, {len(output) - limit} more characters)"
        ctx.emit({"type": "tool_result", "name": tool.name, "ok": ok, "preview": output[:200]})
        activity("done" if ok else "failed", preview=output[:400], ms=round((time.monotonic() - started) * 1000))
        return output


class ChatResultLike:
    """Stands in for a model reply when a budget stopped the turn before any came."""

    def __init__(self) -> None:
        self.content, self.provider, self.model, self.tool_calls = "", "", "", []


SECRET_ARG = ("token", "password", "secret", "api_key", "apikey", "key", "cookie", "authorization")


def _redact(args: dict) -> dict:
    """Arguments for the audit log, with anything that looks secret blanked."""
    out: dict = {}
    for k, v in (args or {}).items():
        if any(word in str(k).lower() for word in SECRET_ARG):
            out[k] = "[hidden]"
        elif isinstance(v, str) and len(v) > 2000:
            out[k] = v[:2000] + "..."
        else:
            out[k] = v
    return out
