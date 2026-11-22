"""Picks which model answers each job, keeps going when one breaks, and says so.

The policy, in order:

* Providers are tried top to bottom: NVIDIA NIM first, Ollama Cloud as the
  fallback, Ollama on this computer when one is set up (config.py).
* A job ("role") resolves to a model per provider: the one the owner set,
  then the one the model scout verified for that job (llm/scout.py), then the
  chat model. Quick jobs (the voice judge) and jobs only some models can do
  (embed, vision) never fall back to the big chat model.
* A model that answers "gone" (404/410) is skipped for a while and the next
  candidate on the same provider is tried. The provider itself stays in use.
* Short trouble (429, 5xx, a dropped connection) gets a bounded retry with
  exponential backoff and jitter, then the next provider.
* Out of credits or a bad key rests the provider for a long time. A bad
  request rests nothing: it is this request, not that provider.
* Every move to a fallback, and every return, is published as an event, and
  every call is handed to the usage sink, so nothing switches silently.
"""

from __future__ import annotations

import asyncio
import random
import re
import time
from collections.abc import Callable

import httpx
import numpy as np

from anexis.config import Settings
from anexis.llm.provider import (
    AUTH,
    BAD_REQUEST,
    MISSING,
    QUOTA,
    TRANSIENT,
    ChatResult,
    OpenAIProvider,
    ProviderError,
)

NO_TOOLS = re.compile(r"does not support tools|tools? (is|are) not supported|not support (tool|function)", re.I)

# Each job, and the configured roles that may do it, best first. Anything not
# listed is looked up under its own name.
ROLE_CHAIN: dict[str, tuple[str, ...]] = {
    "judge": ("judge", "small"),
}
# Jobs only a model picked for them can do. Every other role falls back to chat.
STRICT_ROLES = {"vision", "embed"}
# Jobs where waiting on the big chat model is worse than no answer at all.
NO_CHAT_FALLBACK = STRICT_ROLES | {"judge"}
# Jobs where hidden reasoning only costs time and tokens.
QUICK_ROLES = {"judge", "small"}


class AllProvidersFailed(Exception):
    pass


class Router:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self.providers = [
            OpenAIProvider(p, settings.request_timeout, transport) for p in settings.active_providers()
        ]
        self._resting_until: dict[str, float] = {}
        self.rest_reason: dict[str, str] = {}
        self.toolless: set[tuple[str, str]] = set()
        self.last_errors: dict[str, str] = {}
        # (provider, model) -> monotonic time it may be tried again
        self.down_models: dict[tuple[str, str], float] = {}
        # provider -> role -> model, verified by the scout (llm/scout.py)
        self.assigned: dict[str, dict[str, str]] = {}
        self.on_event: Callable[[dict], None] | None = None
        self.usage_sink: Callable[[dict], None] | None = None
        self.last_switch: dict | None = None
        self._away_from: dict[str, str] = {}  # role -> the provider it had to leave
        self._sleep = asyncio.sleep
        self._jitter = random.random

    async def close(self) -> None:
        for p in self.providers:
            await p.close()

    # ---- which model does a job -------------------------------------------

    def assign(self, assignments: dict | None) -> None:
        """Takes the scout's verified picks: {provider: {role: model}}."""
        self.assigned = {str(p): {str(r): str(m) for r, m in (roles or {}).items() if m}
                         for p, roles in (assignments or {}).items() if isinstance(roles, dict)}

    def model_down(self, provider: str, model: str) -> bool:
        return self.down_models.get((provider, model), 0) > time.monotonic()

    def mark_down(self, provider: str, model: str, ttl: float | None = None) -> None:
        self.down_models[(provider, model)] = time.monotonic() + (ttl or self.settings.missing_model_ttl)

    def candidates(self, provider: OpenAIProvider, role: str) -> list[str]:
        """Models on this provider that may do this job, best first, skipping
        ones known to be gone."""
        configured = provider.cfg.models
        assigned = self.assigned.get(provider.name, {})
        names = ROLE_CHAIN.get(role, (role,))
        if role not in NO_CHAT_FALLBACK:
            names = (*names, "chat")
        out: list[str] = []
        for name in names:
            for model in (configured.get(name), assigned.get(name)):
                if model and model not in out and not self.model_down(provider.name, model):
                    out.append(model)
        return out

    def _model(self, provider: OpenAIProvider, role: str) -> str | None:
        found = self.candidates(provider, role)
        return found[0] if found else None

    def has_role(self, role: str) -> bool:
        """True when some provider has a model picked for exactly this job."""
        return any(p.cfg.models.get(role) or self.assigned.get(p.name, {}).get(role) for p in self.providers)

    # ---- order and rest ---------------------------------------------------

    def _order(self) -> list[OpenAIProvider]:
        """Healthy providers first. Resting ones go last instead of being
        dropped, so there is always something to try."""
        now = time.monotonic()
        healthy = [p for p in self.providers if self._resting_until.get(p.name, 0) <= now]
        resting = [p for p in self.providers if p not in healthy]
        return healthy + resting

    def _rest(self, provider: OpenAIProvider, error: Exception, seconds: float | None = None) -> None:
        self._resting_until[provider.name] = time.monotonic() + (seconds or self.settings.provider_cooldown)
        self.last_errors[provider.name] = str(error)
        self.rest_reason[provider.name] = getattr(error, "kind", "unknown")

    def _after_failure(self, provider: OpenAIProvider, model: str, error: ProviderError) -> None:
        self.last_errors[provider.name] = str(error)
        if error.kind == MISSING:
            self.mark_down(provider.name, model)
            self._publish({"type": "model_unavailable", "provider": provider.name, "model": model, "message": str(error)[:200]})
        elif error.kind in (QUOTA, AUTH):
            self._rest(provider, error, self.settings.quota_cooldown)
            self._publish({"type": "provider_problem", "provider": provider.name, "kind": error.kind,
                           "message": str(error)[:200]})
        elif error.kind != BAD_REQUEST:
            self._rest(provider, error, max(self.settings.provider_cooldown, error.retry_after or 0))

    def _backoff(self, attempt: int, retry_after: float | None) -> float:
        delay = min(self.settings.llm_backoff_cap, self.settings.llm_backoff * 2**attempt) * (0.5 + self._jitter() / 2)
        if retry_after:
            delay = max(delay, retry_after)
        return delay

    # ---- events and usage -------------------------------------------------

    def _publish(self, event: dict) -> None:
        if self.on_event:
            try:
                self.on_event(event)
            except Exception:  # whoever listens must never break a model call
                pass

    def _record(self, provider: str, model: str, role: str, call: str, ok: bool, *,
                result: ChatResult | None = None, ms: float = 0.0, retries: int = 0,
                error: ProviderError | None = None, items: int = 0) -> None:
        if not self.usage_sink:
            return
        usage = result.usage if result else {}
        try:
            self.usage_sink({
                "at": time.time(), "provider": provider, "model": model, "role": role, "call": call, "ok": ok,
                "input": usage.get("input", 0), "output": usage.get("output", 0),
                "reasoning": usage.get("reasoning", 0), "cached": usage.get("cached", 0),
                "ms": round(result.ms if result else ms, 1), "retries": retries, "items": items,
                "error_kind": error.kind if error else "",
            })
        except Exception:
            pass

    def _note_switch(self, role: str, first: str | None, used: str, errors: list[str]) -> None:
        if first and used != first:
            self.last_switch = {"at": time.time(), "role": role, "from": first, "to": used,
                                "reason": (errors[-1] if errors else "")[:300]}
            self._away_from[role] = first
            self._publish({"type": "provider_switch", **self.last_switch})
        elif self._away_from.get(role) == used:
            del self._away_from[role]
            self._publish({"type": "provider_restored", "role": role, "provider": used})

    # ---- calls ------------------------------------------------------------

    async def chat(
        self,
        role: str,
        messages: list[dict],
        tools: list[dict] | None = None,
        on_text: Callable[[str], None] | None = None,
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        reasoning: str | None = None,
        retries: int | None = None,
    ) -> ChatResult:
        if reasoning is None and role in QUICK_ROLES:
            reasoning = "off"
        errors: list[str] = []
        first: str | None = None
        for provider in self._order():
            # A model that turns out to be gone gets one stand in on the same provider.
            for model in self.candidates(provider, role)[:2]:
                first = first or provider.name
                try:
                    result, tries = await self._attempt(provider, model, role, messages, tools, on_text,
                                                        max_tokens, temperature, reasoning, retries)
                except ProviderError as e:
                    self._record(provider.name, model, role, "chat", False, retries=getattr(e, "retries", 0), error=e)
                    self._after_failure(provider, model, e)
                    if e.emitted:
                        # Half a reply is already on screen. Switching now would
                        # show two different answers glued together.
                        raise
                    errors.append(str(e) if provider.name in str(e) else f"{provider.name}: {e}")
                    if e.kind == MISSING:
                        continue
                    break
                self._resting_until.pop(provider.name, None)
                self.rest_reason.pop(provider.name, None)
                self._record(provider.name, model, role, "chat", True, result=result, retries=tries)
                self._note_switch(role, first, provider.name, errors)
                return result
        raise AllProvidersFailed("No model answered. " + " | ".join(errors or [f"no model is set for the {role} job"]))

    async def _attempt(self, provider, model, role, messages, tools, on_text, max_tokens, temperature, reasoning,
                       retries) -> tuple[ChatResult, int]:
        limit = self.settings.llm_retries if retries is None else retries
        tries = 0
        while True:
            try:
                return await self._ask(provider, model, messages, tools, on_text, max_tokens, temperature, reasoning), tries
            except ProviderError as e:
                waiting_too_long = bool(e.retry_after and e.retry_after > self.settings.llm_backoff_cap)
                if e.emitted or e.kind != TRANSIENT or tries >= limit or waiting_too_long:
                    e.retries = tries
                    raise
                await self._sleep(self._backoff(tries, e.retry_after))
                tries += 1

    async def _ask(self, provider: OpenAIProvider, model: str, messages, tools, on_text,
                   max_tokens=None, temperature=None, reasoning=None) -> ChatResult:
        knobs = {"max_tokens": max_tokens, "temperature": temperature, "reasoning": reasoning}
        if (provider.name, model) in self.toolless:
            tools = None
        try:
            result = await provider.chat(model, messages, tools, on_text, stream=True, **knobs)
        except ProviderError as e:
            if not tools or e.emitted or not NO_TOOLS.search(str(e)):
                raise
            # This model cannot use tools at all. A plain answer beats no answer,
            # and it is remembered so the failed call is not repeated every turn.
            self.toolless.add((provider.name, model))
            return await provider.chat(model, messages, None, on_text, stream=True, **knobs)
        if tools and not result.content and not result.tool_calls:
            # Some servers drop tool calls while streaming. Ask again plainly.
            result = await provider.chat(model, messages, tools, on_text, stream=False, **knobs)
        return result

    async def embed(self, texts: list[str], kind: str = "passage") -> tuple[str, list[np.ndarray]] | None:
        """Vectors for the texts plus a tag naming who made them, or None when
        nobody can embed. Vectors from different models never get compared."""
        for provider in self._order():
            for model in self.candidates(provider, "embed")[:2]:
                started = time.monotonic()
                try:
                    raw = await provider.embed(model, texts, kind)
                except ProviderError as e:
                    self._record(provider.name, model, "embed", "embed", False, ms=(time.monotonic() - started) * 1000,
                                 error=e, items=len(texts))
                    self.last_errors[provider.name] = str(e)
                    if e.kind == MISSING:
                        self.mark_down(provider.name, model)
                        self._publish({"type": "model_unavailable", "provider": provider.name, "model": model,
                                       "message": str(e)[:200]})
                        continue
                    if e.kind in (QUOTA, AUTH):
                        self._rest(provider, e, self.settings.quota_cooldown)
                    break
                self._record(provider.name, model, "embed", "embed", True, ms=(time.monotonic() - started) * 1000,
                             items=len(texts))
                return f"{provider.name}:{model}", [np.asarray(v, dtype=np.float32) for v in raw]
        return None

    # ---- what the deck and doctor show -----------------------------------

    def health(self) -> list[dict]:
        """Where each provider stands right now, without asking it anything."""
        now = time.monotonic()
        out = []
        for p in self.providers:
            resting = max(0.0, self._resting_until.get(p.name, 0) - now)
            out.append({
                "name": p.name,
                "resting_s": round(resting),
                "reason": self.rest_reason.get(p.name, "") if resting else "",
                "last_error": self.last_errors.get(p.name, "")[:300],
                "models": {role: self._model(p, role) or "" for role in ("chat", "tools", "small", "judge", "coder", "embed", "vision")},
                "assigned": self.assigned.get(p.name, {}),
                "down": sorted(m for (name, m), until in self.down_models.items() if name == p.name and until > now),
            })
        return out

    async def status(self) -> list[dict]:
        out = []
        for provider in self.providers:
            entry = {"name": provider.name, "models": provider.cfg.models, "ok": True, "missing": []}
            try:
                have = await provider.models()
                wanted = set(provider.cfg.models.values())
                # Ollama lists "name:tag"; a config without a tag means ":latest".
                known = set(have) | {h.removesuffix(":latest") for h in have}
                entry["missing"] = sorted(m for m in wanted if m not in known)
            except ProviderError as e:
                entry.update(ok=False, error=str(e))
            entry["unusable"] = sorted(m for m in provider.cfg.models.values() if m and self.model_down(provider.name, m))
            entry["assigned"] = self.assigned.get(provider.name, {})
            out.append(entry)
        return out
