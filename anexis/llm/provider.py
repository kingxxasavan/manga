"""One client for any server that speaks the OpenAI style chat API.

NVIDIA NIM, Ollama Cloud and Ollama on this computer all do, so the same code
talks to each. What differs between them (which optional parameters they
accept, how they report usage) is learned at runtime, never assumed.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from anexis.config import Provider

# What went wrong, which decides what the router does next.
TRANSIENT = "transient"        # 429, 5xx, a reset connection: worth a short retry
UNREACHABLE = "unreachable"    # refused, DNS, connect or read timeout: move on now
QUOTA = "quota"                # 402, out of credits: rest this provider for a long time
AUTH = "auth"                  # 401/403: the key is wrong or lacks access
MISSING = "missing_model"      # 404/410: this model is gone or not callable on this account
BAD_REQUEST = "bad_request"    # 400/413/422: this request, not this provider
UNKNOWN = "unknown"

# Optional request fields some servers reject. Each is dropped, and remembered
# per model, the first time a server says no to it.
OPTIONAL_FIELDS = ("stream_options", "reasoning_effort", "max_tokens", "temperature")
# Tried, in this order, when a 400 does not say which field it disliked.
# max_tokens and temperature are standard and kept.
UNNAMED_SUSPECTS = ("reasoning_effort", "stream_options")
# A 400 that names one of these is about the request itself, not our extras.
# ("message" and "model" are left out: they appear in generic error envelopes,
# like NVIDIA's {"message":"Invalid request"} for a reasoning_effort it refuses.)
POINTS_ELSEWHERE = re.compile(r"tool|function|context|token|length|too long|too large|maximum", re.I)


def classify(status: int | None, text: str = "") -> str:
    if status is None:
        return UNREACHABLE
    if status in (408, 409, 425, 429) or status >= 500:
        return TRANSIENT
    if status == 402:
        return QUOTA
    if status in (401, 403):
        return AUTH
    if status in (404, 410):
        return MISSING
    if status in (400, 413, 422):
        return BAD_REQUEST
    return UNKNOWN


class ProviderError(Exception):
    """The provider could not answer.

    `emitted` says if text already reached the user, `kind` is one of the
    constants above, `retry_after` is how long the server asked us to wait.
    """

    def __init__(self, message: str, emitted: bool = False, status: int | None = None,
                 kind: str = UNKNOWN, retry_after: float | None = None):
        super().__init__(message)
        self.emitted = emitted
        self.status = status
        self.kind = kind
        self.retry_after = retry_after


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class ChatResult:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    provider: str = ""
    model: str = ""
    # Token counts as the provider reported them: input, output, reasoning, cached.
    usage: dict = field(default_factory=dict)
    ms: float = 0.0

    def message(self) -> dict:
        """This reply as an assistant message, ready to append to the history."""
        msg: dict = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            msg["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.name, "arguments": json.dumps(c.arguments)},
                }
                for c in self.tool_calls
            ]
        return msg


class ThinkFilter:
    """Drops <think>...</think> blocks from a stream, even when a tag is split
    across chunks. Some local models print their reasoning this way."""

    OPEN, CLOSE = "<think>", "</think>"

    def __init__(self) -> None:
        self.buf = ""
        self.inside = False

    def feed(self, text: str) -> str:
        self.buf += text
        out: list[str] = []
        while True:
            tag = self.CLOSE if self.inside else self.OPEN
            at = self.buf.find(tag)
            if at >= 0:
                if not self.inside:
                    out.append(self.buf[:at])
                self.buf = self.buf[at + len(tag) :]
                self.inside = not self.inside
                continue
            # Hold back a tail that might be the first half of a tag.
            keep = 0
            for n in range(min(len(tag) - 1, len(self.buf)), 0, -1):
                if self.buf.endswith(tag[:n]):
                    keep = n
                    break
            cut = len(self.buf) - keep
            if not self.inside:
                out.append(self.buf[:cut])
            self.buf = self.buf[cut:]
            return "".join(out)

    def flush(self) -> str:
        rest = "" if self.inside else self.buf
        self.buf = ""
        return rest


def _arguments(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except (TypeError, ValueError):
        return {"_unparsed": str(raw)}


def _calls(raw_calls) -> list[ToolCall]:
    calls = []
    for i, c in enumerate(raw_calls or []):
        fn = c.get("function") or {}
        if fn.get("name"):
            calls.append(ToolCall(c.get("id") or f"call_{i}", fn["name"], _arguments(fn.get("arguments"))))
    return calls


def usage_of(raw) -> dict:
    """The provider's usage block in one shape, or {} when it sent none."""
    if not isinstance(raw, dict):
        return {}
    out = {"input": int(raw.get("prompt_tokens") or 0), "output": int(raw.get("completion_tokens") or 0)}
    details = raw.get("completion_tokens_details") or {}
    if isinstance(details, dict) and details.get("reasoning_tokens"):
        out["reasoning"] = int(details["reasoning_tokens"])
    cached = raw.get("prompt_tokens_details") or {}
    if isinstance(cached, dict) and cached.get("cached_tokens"):
        out["cached"] = int(cached["cached_tokens"])
    return out


REASONING = {"off": "none", "low": "low", "medium": "medium", "high": "high"}


class OpenAIProvider:
    def __init__(self, cfg: Provider, timeout: float = 300.0, transport: httpx.AsyncBaseTransport | None = None):
        self.cfg = cfg
        self.name = cfg.name
        headers = {"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {}
        self.http = httpx.AsyncClient(
            base_url=cfg.base_url,
            headers=headers,
            timeout=httpx.Timeout(timeout, connect=5.0),
            transport=transport,
        )
        # (model, field) pairs this server refused once, so they are never sent again.
        self.refused: set[tuple[str, str]] = set()

    async def close(self) -> None:
        await self.http.aclose()

    def _body(self, model: str, messages, tools, stream: bool, max_tokens, temperature, reasoning,
              skip: list[str] | None = None) -> dict:
        body: dict = {"model": model, "messages": messages, "stream": stream}
        if tools:
            body["tools"] = tools
        wanted = {
            "stream_options": {"include_usage": True} if stream else None,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "reasoning_effort": REASONING.get(reasoning or ""),
        }
        for key, value in wanted.items():
            if value is not None and (model, key) not in self.refused and key not in (skip or ()):
                body[key] = value
        return body

    @staticmethod
    def _suspect(body: dict, error: ProviderError) -> str | None:
        """The optional field most likely behind a 400: the one the error
        names, else (for a 400 that names nothing) the least standard one we
        sent. None when the error is not a 400 we can do anything about."""
        if error.kind != BAD_REQUEST or error.emitted:
            return None
        said = str(error).lower()
        for key in OPTIONAL_FIELDS:
            if key in body and key in said:
                return key
        if POINTS_ELSEWHERE.search(said):
            return None  # it said what is wrong, and it is not one of ours
        return next((k for k in UNNAMED_SUSPECTS if k in body), None)

    async def chat(
        self,
        model: str,
        messages: list[dict],
        tools: list[dict] | None = None,
        on_text: Callable[[str], None] | None = None,
        stream: bool = True,
        max_tokens: int | None = None,
        temperature: float | None = None,
        reasoning: str | None = None,
    ) -> ChatResult:
        # Optional fields are dropped one at a time while the server answers
        # 400. A dropped field is only remembered as refused once a call
        # without it works, so a request that is bad for another reason (too
        # long, say) never costs this model its usage numbers for good.
        dropped: list[str] = []
        first_error: ProviderError | None = None
        for _ in range(len(OPTIONAL_FIELDS) + 1):
            body = self._body(model, messages, tools, stream, max_tokens, temperature, reasoning, dropped)
            try:
                result = await self._chat(model, body, on_text, stream)
            except ProviderError as e:
                first_error = first_error or e
                suspect = self._suspect(body, e)
                if not suspect:
                    raise first_error if e.kind == BAD_REQUEST else e from None
                dropped.append(suspect)
                continue
            self.refused.update((model, key) for key in dropped)
            return result
        raise first_error or ProviderError(f"{self.name}: the server refused every request shape", kind=BAD_REQUEST)

    async def _chat(self, model: str, body: dict, on_text, stream: bool) -> ChatResult:
        emitted = False
        started = time.monotonic()
        try:
            if not stream:
                resp = await self.http.post("/chat/completions", json=body)
                _raise_for(resp, self.name)
                data = resp.json()
                msg = data["choices"][0]["message"]
                filt = ThinkFilter()
                text = (filt.feed(msg.get("content") or "") + filt.flush()).strip()
                if text and on_text:
                    on_text(text)
                return ChatResult(text, _calls(msg.get("tool_calls")), self.name, model,
                                  usage_of(data.get("usage")), (time.monotonic() - started) * 1000)

            filt = ThinkFilter()
            parts: list[str] = []
            partial: dict[int, dict] = {}
            ordered: list[dict] = []
            usage: dict = {}

            def emit(piece: str) -> None:
                nonlocal emitted
                if piece:
                    parts.append(piece)
                    if on_text:
                        emitted = True
                        on_text(piece)

            async with self.http.stream("POST", "/chat/completions", json=body) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    _raise_for(resp, self.name)
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    chunk = json.loads(data)
                    if chunk.get("usage"):
                        usage = usage_of(chunk["usage"])
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    if delta.get("content"):
                        emit(filt.feed(delta["content"]))
                    for tc in delta.get("tool_calls") or []:
                        index, call_id = tc.get("index", 0), tc.get("id")
                        slot = partial.get(index)
                        if slot is None or (call_id and slot["id"] and call_id != slot["id"]):
                            # Some servers reuse index 0 for every call, so a
                            # new id means a new call, not more of the last one.
                            slot = {"id": "", "name": "", "args": ""}
                            partial[index] = slot
                            ordered.append(slot)
                        fn = tc.get("function") or {}
                        slot["id"] = tc.get("id") or slot["id"]
                        slot["name"] = fn.get("name") or slot["name"]
                        args = fn.get("arguments")
                        slot["args"] += args if isinstance(args, str) else json.dumps(args) if args else ""
            emit(filt.flush())
            calls = [
                ToolCall(s["id"] or f"call_{i}", s["name"], _arguments(s["args"]))
                for i, s in enumerate(ordered)
                if s["name"]
            ]
            return ChatResult("".join(parts).strip(), calls, self.name, model, usage, (time.monotonic() - started) * 1000)
        except ProviderError as e:
            e.emitted = emitted
            raise
        except httpx.HTTPError as e:
            raise _transport_error(self.name, e, emitted) from e
        except (ValueError, KeyError, IndexError) as e:
            raise ProviderError(f"{self.name}: {type(e).__name__}: {e}", emitted, kind=UNKNOWN) from e

    async def embed(self, model: str, texts: list[str], kind: str = "passage") -> list[list[float]]:
        body: dict = {"model": model, "input": texts}
        if self.cfg.embed_input_type:
            body["input_type"] = kind
        try:
            resp = await self.http.post("/embeddings", json=body)
            _raise_for(resp, self.name)
            return [row["embedding"] for row in resp.json()["data"]]
        except ProviderError:
            raise
        except httpx.HTTPError as e:
            raise _transport_error(self.name, e) from e
        except (ValueError, KeyError) as e:
            raise ProviderError(f"{self.name}: {type(e).__name__}: {e}", kind=UNKNOWN) from e

    async def models(self) -> list[str]:
        """Model names the provider says it has. Raises ProviderError if unreachable.

        A listed model is not proof it can be called (NVIDIA lists models an
        account cannot use). See llm/scout.py for the check that is."""
        try:
            resp = await self.http.get("/models", timeout=8.0)
            _raise_for(resp, self.name)
            return [m.get("id", "") for m in resp.json().get("data", [])]
        except ProviderError:
            raise
        except httpx.HTTPError as e:
            raise _transport_error(self.name, e) from e
        except ValueError as e:
            raise ProviderError(f"{self.name}: {type(e).__name__}: {e}", kind=UNKNOWN) from e


def _transport_error(name: str, e: httpx.HTTPError, emitted: bool = False) -> ProviderError:
    # A connection that broke after the server accepted the request is worth
    # one retry. Refused connections and timeouts are not: move on.
    kind = TRANSIENT if isinstance(e, (httpx.RemoteProtocolError, httpx.ReadError)) else UNREACHABLE
    return ProviderError(f"{name}: {type(e).__name__}: {e}", emitted, kind=kind)


def _retry_after(resp: httpx.Response) -> float | None:
    raw = resp.headers.get("retry-after")
    try:
        return max(0.0, float(raw)) if raw else None
    except ValueError:
        return None


def _raise_for(resp: httpx.Response, name: str = "") -> None:
    if resp.status_code >= 400:
        text = resp.text[:300]
        raise ProviderError(
            f"{name + ': ' if name else ''}HTTP {resp.status_code}: {text}",
            status=resp.status_code, kind=classify(resp.status_code, text), retry_after=_retry_after(resp),
        )
