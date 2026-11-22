"""The model scout: finds models that really answer, and gives every job one.

Why this exists: a provider's model list is not proof a model works. On the
owner's NVIDIA account, models that /models lists answer 404 ("not found for
account") or time out, and the defaults Anexis used to ship answer 410 (end of
life). Trusting names left semantic memory with zero vectors and sent the
voice's instant yes/no judge to a 1T parameter reasoning model that needs 13
seconds. So:

1. Every configured model is checked with one tiny real call (cached a day).
   One that is gone is marked down in the router, which then skips it.
2. Jobs that have no working model get one: candidates from the provider's
   live list are ranked by name (cheap) and checked for real, in order, until
   one answers. The quick judge must also answer within `judge_budget_ms`.
3. Picks are kept in the database (`llm_assignments`) and loaded on the next
   start, so a restart does not pay for any of this again.

The owner's own choices are never rewritten. A pick only fills a job that is
empty or whose configured model does not answer, and both show in /health and
`anexis doctor`. The "tools" job is suggested, never filled: only the owner
knows if a quick model is good enough to drive their tools.
"""

from __future__ import annotations

import asyncio
import re
import time

from anexis.llm.provider import AUTH, MISSING, QUOTA, OpenAIProvider, ProviderError

HEALTH_KEY = "llm_model_health"
ASSIGN_KEY = "llm_assignments"
PROBE_TIMEOUT = 20.0
MAX_PROBES = 4          # candidates tried per job per round
OK_TTL = 24 * 3600      # a model that answered is trusted this long
GONE_TTL = 6 * 3600     # one that is gone is not tried again for this long
FAIL_TTL = 3600         # any other failure: try again in an hour

PROBE = [{"role": "user", "content": "Reply with one word: ok"}]

NOT_CHAT = re.compile(
    r"embed|rerank|retriev|guard|safety|whisper|tts|asr|ocr|parse|clip|diffusion|flux|sdxl|translate|detector"
    r"|calibration|starcoder|pii|gliner|vlm|vision|-vl\b|cosmos|riva|video|bge|\be5\b",
    re.I,
)
# Quick models first, in this order. Each is checked for real before it is used.
FAST = [r"lightning", r"bolt", r"flash", r"nano", r"\bmini\b|-mini", r"small", r"lite", r"a3b\b",
        r"\be?[1-9]b\b", r"\b1[0-9]b\b", r"\b20b\b"]
STRONG = [r"large|ultra|super|\bpro\b|max", r"instruct|chat|-it\b"]
EMBED = [r"nemotron.*embed", r"nv-?embed", r"embed", r"\be5\b|bge|arctic|nomic|mxbai"]
NOT_EMBED = re.compile(r"vlm|rerank|clip|vision", re.I)


def size_b(name: str) -> float:
    """Billions of parameters a model name claims, 0 when it says nothing."""
    name = name.lower()
    if m := re.search(r"(\d+(?:\.\d+)?)t\b", name):
        return float(m.group(1)) * 1000
    sizes = [float(x) for x in re.findall(r"(?:^|[^a-z])e?(\d+(?:\.\d+)?)b\b", name)]
    return max(sizes) if sizes else 0.0


def _first_hit(name: str, patterns: list[str]) -> int:
    for i, pattern in enumerate(patterns):
        if re.search(pattern, name, re.I):
            return i
    return len(patterns)


def rank(models: list[str], job: str) -> list[str]:
    """Candidates for a job, most likely first. Only names: nothing is trusted
    until it has answered."""
    if job == "embed":
        pool = [m for m in models if re.search("|".join(EMBED), m, re.I) and not NOT_EMBED.search(m)]
        return sorted(pool, key=lambda m: (_first_hit(m, EMBED), [-ord(c) for c in m]))
    pool = [m for m in models if m and not NOT_CHAT.search(m)]
    if job == "chat":
        return sorted(pool, key=lambda m: (_first_hit(m, STRONG), -size_b(m), m))
    fast = [m for m in pool if _first_hit(m, FAST) < len(FAST)]
    return sorted(fast, key=lambda m: (_first_hit(m, FAST), size_b(m) or 50, m))


def _kind(role: str) -> str:
    return "embed" if role == "embed" else "chat"


class ModelScout:
    def __init__(self, router, memory, settings, publish=None, clock=time.time):
        self.router = router
        self.memory = memory
        self.settings = settings
        self.publish = publish or (lambda event: None)
        self.clock = clock
        self.last_report: dict = {}

    def load(self) -> dict:
        """Hands the picks kept from last time to the router, before anything is asked."""
        picks = self.memory.kv_get(ASSIGN_KEY, {}) or {}
        self.router.assign(picks)
        return picks

    # ---- one real call ---------------------------------------------------

    async def probe(self, provider: OpenAIProvider, model: str, kind: str) -> dict:
        started = time.monotonic()
        result: dict = {"ok": False, "kind": "", "error": "", "ms": 0.0, "at": self.clock()}
        try:
            async with asyncio.timeout(PROBE_TIMEOUT):
                if kind == "embed":
                    vectors = await provider.embed(model, ["hello"], "query")
                    result.update(ok=bool(vectors and vectors[0]), dims=len(vectors[0]) if vectors else 0)
                else:
                    reply = await provider.chat(model, PROBE, stream=False, max_tokens=16, temperature=0, reasoning="off")
                    result["ok"] = bool(reply.content.strip())
                    if not result["ok"]:
                        result.update(kind="empty", error="answered with nothing (it may spend its tokens on hidden reasoning)")
        except ProviderError as e:
            result.update(kind=e.kind, error=str(e)[:240])
        except TimeoutError:
            result.update(kind="timeout", error=f"no answer within {PROBE_TIMEOUT:g}s")
        result["ms"] = round((time.monotonic() - started) * 1000, 1)
        result["ttl"] = OK_TTL if result["ok"] else GONE_TTL if result["kind"] == MISSING else FAIL_TTL
        return result

    # ---- a whole round ---------------------------------------------------

    async def run(self, force: bool = False) -> dict:
        now = self.clock()
        health = {k: v for k, v in (self.memory.kv_get(HEALTH_KEY, {}) or {}).items()
                  if not force and isinstance(v, dict) and now - v.get("at", 0) < v.get("ttl", 0)}
        kept = self.memory.kv_get(ASSIGN_KEY, {}) or {}
        assignments: dict[str, dict[str, str]] = {}
        report: dict = {"at": now, "providers": {}}

        for provider in self.router.providers:
            rep = report["providers"][provider.name] = {"checked": {}, "assigned": {}, "suggested": {}, "problem": ""}
            try:
                catalog = sorted(m for m in await provider.models() if m)
            except ProviderError as e:
                rep["problem"] = str(e)[:240]
                if provider.name in kept:
                    assignments[provider.name] = kept[provider.name]  # cannot check now: keep what worked
                continue

            blocked: ProviderError | None = None

            async def check(model: str, kind: str, provider=provider, rep=rep) -> dict:
                nonlocal blocked
                key = f"{provider.name}|{model}|{kind}"
                if key not in health:
                    health[key] = await self.probe(provider, model, kind)
                h = health[key]
                rep["checked"][model] = {k: h.get(k) for k in ("ok", "kind", "ms", "error") if h.get(k) not in (None, "")}
                if not h["ok"] and h["kind"] == MISSING:
                    self.router.mark_down(provider.name, model, h["ttl"])
                if not h["ok"] and h["kind"] in (QUOTA, AUTH):
                    blocked = ProviderError(h["error"], kind=h["kind"])
                return h

            # 1. The owner's own picks: do they answer?
            for role, model in provider.cfg.models.items():
                if model and role != "vision" and not blocked:  # vision needs a picture; not probed
                    await check(model, _kind(role))
            if blocked:
                rep["problem"] = f"{blocked.kind}: {blocked}"[:240]
                self.router._rest(provider, blocked, self.settings.quota_cooldown)
                if provider.name in kept:
                    assignments[provider.name] = kept[provider.name]
                continue

            def works(role: str, fast: bool = False, provider=provider) -> bool:
                model = provider.cfg.models.get(role)
                h = health.get(f"{provider.name}|{model}|{_kind(role)}") if model else None
                return bool(h and h["ok"] and (not fast or h["ms"] <= self.settings.judge_budget_ms))

            picks: dict[str, str] = {}
            wanted = []
            if not provider.cfg.models.get("chat") or not works("chat"):
                chat_health = health.get(f"{provider.name}|{provider.cfg.models.get('chat')}|chat")
                # A configured chat model that is merely slow or quiet stays the owner's choice.
                if not provider.cfg.models.get("chat") or (chat_health and chat_health["kind"] in (MISSING, "timeout")):
                    wanted.append("chat")
            if not works("embed"):
                wanted.append("embed")
            if not works("judge", fast=True) and not works("small", fast=True):
                wanted.append("judge")

            for job in wanted:
                for model in rank(catalog, job)[:MAX_PROBES]:
                    if blocked:
                        break
                    h = await check(model, _kind(job))
                    if h["ok"] and (job != "judge" or h["ms"] <= self.settings.judge_budget_ms):
                        picks[job] = model
                        break
            if "judge" in picks and not provider.cfg.models.get("small"):
                picks["small"] = picks["judge"]  # quick background work (learning, summaries) goes there too
            if not provider.cfg.models.get("tools"):
                fast = picks.get("judge") or next((m for m in rank(catalog, "judge") if works_model(health, provider.name, m)), "")
                if fast:
                    rep["suggested"]["tools"] = fast
            if blocked:
                rep["problem"] = f"{blocked.kind}: {blocked}"[:240]
                self.router._rest(provider, blocked, self.settings.quota_cooldown)
            assignments[provider.name] = picks
            rep["assigned"] = picks

        self.memory.kv_set(HEALTH_KEY, health)
        self.memory.kv_set(ASSIGN_KEY, assignments)
        self.router.assign(assignments)
        self.last_report = report
        summary = {name: {"assigned": r["assigned"], "problem": r["problem"]} for name, r in report["providers"].items()}
        self.memory.log("model_scout", summary)
        self.publish({"type": "model_scout", "providers": summary})
        return report


def works_model(health: dict, provider: str, model: str) -> bool:
    h = health.get(f"{provider}|{model}|chat")
    return bool(h and h.get("ok"))
