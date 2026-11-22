"""The model gateway: retries, failover by kind of failure, switch events,
usage, per-job models and the optional request fields some servers refuse.
A real Router and provider client talk to a scripted HTTP server."""

import json

import httpx
import pytest

from anexis.config import Provider, Settings
from anexis.llm.provider import AUTH, BAD_REQUEST, MISSING, QUOTA, TRANSIENT, UNREACHABLE, classify
from anexis.llm.router import AllProvidersFailed, Router


def sse(*chunks):
    body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def text(content):
    return {"choices": [{"index": 0, "delta": {"content": content}}]}


def make(tmp_path, handler, providers=None, **knobs):
    providers = providers or [
        Provider("nvidia", "http://nvidia/v1", "K", "key", {"chat": "big", "embed": "emb"}),
        Provider("ollama-cloud", "http://cloud/v1", "O", "okey", {"chat": "backup"}),
    ]
    settings = Settings(home=tmp_path, providers=providers, **{"llm_backoff": 0.0, **knobs})
    router = Router(settings, transport=httpx.MockTransport(handler))
    router.slept, router.events, router.usage = [], [], []

    async def sleep(seconds):
        router.slept.append(seconds)

    router._sleep = sleep
    router.on_event = router.events.append
    router.usage_sink = router.usage.append
    return router


def test_failures_are_sorted_into_what_to_do_next():
    assert classify(429) == classify(503) == TRANSIENT
    assert classify(None) == UNREACHABLE
    assert classify(402) == QUOTA and classify(401) == classify(403) == AUTH
    assert classify(404) == classify(410) == MISSING
    assert classify(400) == classify(422) == BAD_REQUEST


async def test_a_rate_limit_is_retried_on_the_same_provider_after_a_wait(tmp_path):
    seen = []

    def handler(req):
        seen.append(req.url.host)
        if len(seen) == 1:
            return httpx.Response(429, text="slow down", headers={"retry-after": "2"})
        return sse(text("ok"))

    router = make(tmp_path, handler)
    reply = await router.chat("chat", [])
    assert (reply.provider, seen) == ("nvidia", ["nvidia", "nvidia"])
    assert router.slept and router.slept[0] >= 2  # the server's own wait was honoured
    assert router.usage[-1]["retries"] == 1 and router.usage[-1]["ok"]
    assert not [e for e in router.events if e["type"] == "provider_switch"]


async def test_a_wait_longer_than_the_cap_moves_on_at_once(tmp_path):
    seen = []

    def handler(req):
        seen.append(req.url.host)
        if req.url.host == "nvidia":
            return httpx.Response(429, text="come back later", headers={"retry-after": "120"})
        return sse(text("from the fallback"))

    router = make(tmp_path, handler)
    reply = await router.chat("chat", [])
    assert reply.provider == "ollama-cloud" and seen == ["nvidia", "cloud"] and router.slept == []


async def test_retries_are_bounded(tmp_path):
    seen = []

    def handler(req):
        seen.append(req.url.host)
        return httpx.Response(503, text="down")

    router = make(tmp_path, handler, llm_retries=2)
    with pytest.raises(AllProvidersFailed):
        await router.chat("chat", [])
    assert seen.count("nvidia") == 3 and seen.count("cloud") == 3


async def test_a_gone_model_is_skipped_and_the_verified_pick_answers_without_resting_the_provider(tmp_path):
    models = []

    def handler(req):
        model = json.loads(req.content)["model"]
        models.append(model)
        if model == "big":
            return httpx.Response(404, text='{"detail":"Function not found for account"}')
        return sse(text(f"from {model}"))

    router = make(tmp_path, handler)
    router.assign({"nvidia": {"chat": "verified"}})
    reply = await router.chat("chat", [])
    assert (reply.provider, reply.model, models) == ("nvidia", "verified", ["big", "verified"])
    assert router.model_down("nvidia", "big") and "nvidia" not in router.rest_reason
    assert any(e["type"] == "model_unavailable" and e["model"] == "big" for e in router.events)
    models.clear()
    await router.chat("chat", [])
    assert models == ["verified"]  # the gone one is not asked again


async def test_out_of_credits_rests_the_provider_long_and_the_switch_is_announced(tmp_path):
    def handler(req):
        if req.url.host == "nvidia":
            return httpx.Response(402, text="Add usage credits")
        return sse(text("backup here"))

    router = make(tmp_path, handler)
    reply = await router.chat("chat", [])
    assert reply.provider == "ollama-cloud"
    assert router.rest_reason["nvidia"] == QUOTA
    assert router.health()[0]["resting_s"] > 1000  # quota_cooldown, not the one minute rest
    kinds = [e["type"] for e in router.events]
    assert "provider_problem" in kinds and "provider_switch" in kinds
    switch = next(e for e in router.events if e["type"] == "provider_switch")
    assert (switch["from"], switch["to"]) == ("nvidia", "ollama-cloud") and "402" in switch["reason"]


async def test_the_primary_coming_back_is_announced_too(tmp_path):
    state = {"nvidia_up": False}

    def handler(req):
        if req.url.host == "nvidia" and not state["nvidia_up"]:
            return httpx.Response(503, text="down")
        return sse(text(req.url.host))

    router = make(tmp_path, handler, provider_cooldown=0.0, llm_retries=0)
    assert (await router.chat("chat", [])).provider == "ollama-cloud"
    state["nvidia_up"] = True
    assert (await router.chat("chat", [])).provider == "nvidia"
    assert [e["type"] for e in router.events if e["type"].startswith("provider_")] == ["provider_switch", "provider_restored"]


async def test_a_bad_request_does_not_rest_the_provider(tmp_path):
    def handler(req):
        if req.url.host == "nvidia":
            return httpx.Response(400, text="context length exceeded: too many tokens")
        return sse(text("ok"))

    router = make(tmp_path, handler)
    await router.chat("chat", [])
    assert "nvidia" not in router.rest_reason and router.health()[0]["resting_s"] == 0


async def test_usage_from_the_stream_reaches_the_usage_sink(tmp_path):
    def handler(req):
        body = json.loads(req.content)
        assert body["stream_options"] == {"include_usage": True}
        usage = {"prompt_tokens": 41, "completion_tokens": 9, "completion_tokens_details": {"reasoning_tokens": 7},
                 "prompt_tokens_details": {"cached_tokens": 32}}
        return sse(text("hi"), {"choices": [], "usage": usage})

    router = make(tmp_path, handler)
    reply = await router.chat("chat", [])
    assert reply.usage == {"input": 41, "output": 9, "reasoning": 7, "cached": 32}
    entry = router.usage[-1]
    assert (entry["provider"], entry["model"], entry["role"], entry["input"], entry["output"]) == ("nvidia", "big", "chat", 41, 9)


async def test_the_voice_judge_never_falls_back_to_the_big_chat_model(tmp_path):
    asked = []

    def handler(req):
        asked.append(json.loads(req.content)["model"])
        return sse(text("no"))

    router = make(tmp_path, handler)
    with pytest.raises(AllProvidersFailed):
        await router.chat("judge", [])
    assert asked == []  # nobody has a quick model: no answer beats a 13 second one
    router.assign({"nvidia": {"judge": "quick"}})
    await router.chat("judge", [])
    assert asked == ["quick"]


async def test_small_jobs_fall_back_to_chat_and_ask_for_no_hidden_reasoning(tmp_path):
    bodies = []

    def handler(req):
        bodies.append(json.loads(req.content))
        return sse(text("ok"))

    router = make(tmp_path, handler)
    await router.chat("small", [], max_tokens=50)
    assert bodies[-1]["model"] == "big" and bodies[-1]["reasoning_effort"] == "none" and bodies[-1]["max_tokens"] == 50
    await router.chat("chat", [])
    assert "reasoning_effort" not in bodies[-1]


async def test_a_field_named_in_a_400_is_dropped_and_remembered(tmp_path):
    bodies = []

    def handler(req):
        body = json.loads(req.content)
        bodies.append(body)
        if "stream_options" in body:
            return httpx.Response(400, text="Unrecognized request argument: stream_options")
        return sse(text("ok"))

    router = make(tmp_path, handler)
    await router.chat("chat", [])
    await router.chat("chat", [])
    assert ["stream_options" in b for b in bodies] == [True, False, False]


async def test_an_unnamed_400_drops_reasoning_but_only_remembers_it_once_a_call_works(tmp_path):
    state = {"works": False}
    bodies = []

    def handler(req):
        body = json.loads(req.content)
        bodies.append(body)
        if "reasoning_effort" in body or not state["works"]:
            return httpx.Response(400, text='{"message":"Invalid request","type":"Bad Request","code":400}')
        return sse(text("ok"))

    providers = [Provider("nvidia", "http://nvidia/v1", "K", "key", {"chat": "big"})]
    router = make(tmp_path, handler, providers)
    with pytest.raises(AllProvidersFailed):
        await router.chat("small", [])
    assert router.providers[0].refused == set()  # nothing worked, so nothing is blamed for good
    state["works"] = True
    bodies.clear()
    await router.chat("small", [])
    assert [("reasoning_effort" in b) for b in bodies] == [True, False]
    assert ("big", "reasoning_effort") in router.providers[0].refused


async def test_an_embedding_model_that_is_gone_hands_over_to_the_verified_one(tmp_path):
    def handler(req):
        model = json.loads(req.content)["model"]
        if model == "emb":
            return httpx.Response(404, text="Function not found for account")
        return httpx.Response(200, json={"data": [{"embedding": [0.5, 0.5]}]})

    router = make(tmp_path, handler)
    router.assign({"nvidia": {"embed": "working-embed"}})
    tag, vectors = await router.embed(["hello"])
    assert tag == "nvidia:working-embed" and len(vectors) == 1
    assert router.model_down("nvidia", "emb")
    assert [u["ok"] for u in router.usage] == [False, True]
