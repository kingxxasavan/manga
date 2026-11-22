"""Builds every part of Anexis and holds them together."""

from __future__ import annotations

import asyncio
import time

from anexis.coder.claude import ClaudeRunner
from anexis.coder.fallback import FallbackCoder
from anexis.coder.task import make_code_tool
from anexis.config import Settings
from anexis.core.agent import Agent
from anexis.core.events import EventBus
from anexis.llm.router import Router
from anexis.memory.consolidate import consolidate
from anexis.memory.learn import Learner
from anexis.memory.store import Memory
from anexis.tools.builtin import register_builtin
from anexis.tools.mcp_client import MCPManager
from anexis.tools.registry import Registry


class AnexisApp:
    def __init__(self, settings: Settings, router=None):
        self.settings = settings
        settings.home.mkdir(parents=True, exist_ok=True)
        settings.workspace.mkdir(parents=True, exist_ok=True)
        self.memory = Memory(settings.db_path)
        self.events = EventBus()
        self.router = router or Router(settings)
        self.scout = None
        if isinstance(self.router, Router):
            self._wire_router()
        self.registry = Registry()
        register_builtin(self.registry, settings)
        self.claude = ClaudeRunner(settings, self.memory)
        self.fallback = FallbackCoder(settings, self.memory, self.router, self.registry)
        self.registry.add(make_code_tool(self.claude, self.fallback))
        self.mcp = MCPManager(settings, self.registry)
        self.learner = Learner(self.memory, self.router)
        from anexis.core.tasks import TaskStore

        self.tasks = TaskStore(self.memory, self.events.publish)
        self.agent = Agent(settings, self.memory, self.router, self.registry, self.learner, self.events, self.tasks)
        self._voice = None
        self._sync_transport = None  # tests stand in for the school server here
        self.wake = None  # the "hey Jarvis" listener, when it is on (voice/wake.py)
        self._tasks: list[asyncio.Task] = []

    def _wire_router(self) -> None:
        """The model gateway reports to the rest of Anexis: every call goes to
        the usage table, every switch and provider problem to the deck and the
        event log, and the models the scout verified last time are used from
        the very first request."""
        from anexis.llm.scout import ModelScout

        def on_event(event: dict) -> None:
            self.events.publish(event)
            if event.get("type") in ("provider_switch", "provider_restored", "provider_problem", "model_unavailable"):
                self.memory.log(event["type"], {k: v for k, v in event.items() if k != "type"})

        self.router.on_event = on_event
        self.router.usage_sink = self.memory.record_usage
        self.scout = ModelScout(self.router, self.memory, self.settings, publish=self.events.publish)
        try:
            self.scout.load()
        except Exception as e:  # a bad saved pick must never stop Anexis starting
            self.memory.log("scout_load_failed", {"error": str(e)[:300]})

    async def scout_now(self, force: bool = False) -> dict:
        """One scout round, then vectors for any memory the (new) embedding model has not seen."""
        if self.scout is None:
            return {"providers": {}, "skipped": "this router has no scout"}
        report = await self.scout.run(force=force)
        from anexis.memory.consolidate import backfill_vectors

        report["embedded"] = await backfill_vectors(self.memory, self.router)
        return report

    async def _scout_loop(self) -> None:
        await asyncio.sleep(2)  # let the server answer first
        while True:
            try:
                await self.scout_now()
            except Exception as e:  # checking models must never take anything else down
                self.memory.log("scout_failed", {"error": f"{type(e).__name__}: {e}"[:300]})
            await asyncio.sleep(max(0.25, self.settings.scout_hours) * 3600)

    @property
    def voice(self):
        if self._voice is None:
            from anexis.voice import Voice

            self._voice = Voice(self.settings)
        return self._voice

    async def start(self) -> None:
        interrupted = self.tasks.recover()
        if interrupted:  # work cut off by the last stop: say so, it can be resumed
            self.memory.log("tasks_interrupted", {"ids": interrupted})
        if self.settings.seed_owner:
            from anexis.profile.seed import seed_owner

            try:
                report = seed_owner(self.memory)
                if not report["skipped"]:
                    self.memory.log("owner_seeded", report)
            except Exception as e:  # knowing less is never a reason not to start
                self.memory.log("owner_seed_failed", {"error": str(e)[:300]})
        # Tool servers can take a while the first time (they download), so the
        # server answers right away and tools join as they come up.
        self._tasks.append(asyncio.create_task(self._start_tools()))
        if self.scout is not None and self.settings.scout:
            self._tasks.append(asyncio.create_task(self._scout_loop()))
        if self.settings.consolidate_minutes > 0:
            self._tasks.append(asyncio.create_task(self._upkeep()))
        if self.settings.ui and self.settings.ui_dir.is_dir():
            self._tasks.append(asyncio.create_task(self._watch_deck()))
        from anexis.tools.builtin import canvas as canvas_tools

        if canvas_tools.configured(self.settings):
            self._tasks.append(asyncio.create_task(self._canvas()))
        if self.settings.env.get("ANEXIS_SYNC_URL"):
            self._tasks.append(asyncio.create_task(self._sync_loop()))
        if self.settings.autonomy_minutes > 0:
            self._tasks.append(asyncio.create_task(self._initiative_loop()))
        if self.settings.voice_wake:
            self.start_wake()

    def start_wake(self, engine: str | None = None, **parts) -> tuple[bool, str]:
        """Starts listening. The Hail Mary JARVIS voice when it is installed (or
        asked for), else the simple wake word loop. `parts` swaps pieces (tests)."""
        from anexis.voice import wake as simple

        if self.wake and self.wake.state not in ("off", "failed"):
            return True, ""
        choice = engine or self.settings.voice_engine
        simple_parts = {"ears", "detector", "transcribe", "speak", "play"} & set(parts)
        if choice in ("auto", "hailmary") and not simple_parts:
            from anexis.voice.hailmary import engine as hailmary

            ok, why = (True, "") if parts else hailmary.available(self.settings)
            if ok:
                self.wake = hailmary.HailMaryEngine(self, **parts)
                self.wake.start()
                return True, ""
            if choice == "hailmary":
                self.memory.log("wake_failed", {"error": why})
                return False, why
        if not parts:
            ok, why = simple.can_wake()
            if not ok:
                self.memory.log("wake_failed", {"error": why})
                return False, why

        async def answer(text: str) -> str:
            self.memory.ensure_session(simple.VOICE_SESSION, "general")
            result = await self.agent.run_turn(simple.VOICE_SESSION, text)
            reply = result.get("text") or result.get("error") or ""
            self.events.publish({"type": "voice_reply", "heard": text, "text": reply, "session_id": simple.VOICE_SESSION})
            return reply

        self.wake = simple.WakeListener(self, answer, threshold=self.settings.wake_threshold, **parts)
        self.wake.start()
        return True, ""

    def stop_wake(self) -> None:
        if self.wake:
            self.wake.stop()
            self.wake = None

    async def _initiative_loop(self) -> None:
        """Anexis checking in on its own (core/initiative.py). It reads the
        setting every round, so turning it off or on takes effect at once."""
        from anexis.core.initiative import Initiative

        initiative = Initiative(self)
        await asyncio.sleep(120)  # let the tools and the first sync settle first
        while True:
            try:
                await initiative.check_in()
            except Exception as e:  # a check in must never take anything else down
                self.memory.log("initiative_failed", {"error": f"{type(e).__name__}: {e}"[:300]})
            await asyncio.sleep(max(5, self.settings.autonomy_minutes) * 60)

    async def sync_now(self) -> dict:
        """One sync with the school server. Never raises: the answer says how it went."""
        from anexis.memory.sync import sync_with

        url = self.settings.env.get("ANEXIS_SYNC_URL", "")
        if not url:
            return {"ok": False, "error": "No school server is set. Add its address and token in Keys."}
        try:
            report = await sync_with(self.memory, url, self.settings.env.get("ANEXIS_SYNC_TOKEN", ""), self._sync_transport)
        except Exception as e:  # offline, at school with no link, server down: try again later
            report = {"ok": False, "error": f"{type(e).__name__}: {e}"[:300], "at": time.time()}
            self.memory.log("sync_failed", report)
            self.events.publish({"type": "sync_failed", "error": report["error"]})
            return report
        self.memory.log("synced", report)
        self.events.publish({"type": "synced", "from": "school", **report["received"]})
        return report

    async def _sync_loop(self) -> None:
        """Syncs as soon as Anexis starts (which is when the computer starts,
        when Anexis opens with Windows), then every 15 minutes."""
        await asyncio.sleep(3)
        while True:
            await self.sync_now()
            await asyncio.sleep(15 * 60)

    async def _canvas(self) -> None:
        """Keeps the assignment list in step with Canvas: once soon after
        starting, then every hour. That is what makes reminders work without
        anyone asking."""
        from anexis.tools.builtin import canvas

        await asyncio.sleep(5)
        while True:
            client = canvas.client_for(self.settings, canvas._transport)
            if client is None:  # signed out since this started
                return
            try:
                report = await canvas.sync(self.memory, client)
                self.memory.log("canvas_sync", report)
                self.events.publish({"type": "canvas_synced", **report})
            except Exception as e:  # the school site being down must never hurt anything else
                self.memory.log("canvas_sync_failed", {"error": f"{type(e).__name__}: {e}"[:300]})
                self.events.publish({"type": "canvas_failed", "error": str(e)[:300]})
            finally:
                await client.close()
            await asyncio.sleep(3600)

    async def _watch_deck(self) -> None:
        """Tells open decks to reload when one of their files is edited, so a
        change to the UI shows up without restarting or rebuilding anything."""
        from anexis.desktop import watch

        seen = await asyncio.to_thread(watch.snapshot, self.settings.ui_dir)
        while True:
            await asyncio.sleep(1.0)
            now = await asyncio.to_thread(watch.snapshot, self.settings.ui_dir)
            touched = watch.changed(seen, now)
            seen = now
            if touched:
                root = str(self.settings.ui_dir)
                self.events.publish({"type": "reload", "files": [t[len(root):].lstrip("\\/").replace("\\", "/") for t in touched]})

    async def _start_tools(self) -> None:
        try:
            if self.settings.outside_tools:
                await self.mcp.start()
            await self.registry.embed_all(self.router)
        except Exception as e:
            self.memory.log("tools_failed", {"error": str(e)[:300]})

    async def _upkeep(self) -> None:
        while True:
            await asyncio.sleep(self.settings.consolidate_minutes * 60)
            try:
                report = await consolidate(self.memory, self.router)
                self.memory.log("consolidate", report)
            except Exception as e:
                self.memory.log("consolidate_failed", {"error": str(e)[:300]})

    async def stop(self) -> None:
        if self.wake:
            await asyncio.to_thread(self.stop_wake)
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.agent.drain()
        await self.mcp.stop()
        await self.router.close()
        self.memory.close()
