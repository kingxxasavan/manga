"""The model scout checks models with real calls and fills jobs with ones that
answer. The provider is a scripted HTTP server shaped like what NVIDIA and
Ollama Cloud actually answered on the owner's account: listed models that 404,
a slow model, a quick one, and a fallback that is out of credits."""

import asyncio
import json

import httpx

from anexis.config import Provider, Settings
from anexis.llm.router import Router
from anexis.llm.scout import ASSIGN_KEY, ModelScout, rank, size_b

CATALOG = [
    "mistralai/mistral-large-4-1t-a52b", "nvidia/nemotron-3.5-lightning-30b-a3b", "nvidia/nemotron-3.5-bolt-e4b",
    "z-ai/glm-5.3-flash", "nvidia/llama-3.1-nemotron-safety-guard-8b-v3", "nvidia/nv-embedqa-mistral-7b-v2",
    "nvidia/nemotron-3.5-embed-8b", "nvidia/nemotron-3-embed-1b", "nvidia/llama-3.2-nemoretriever-1b-vlm-embed-v1",
]


def test_names_are_ranked_but_only_as_a_first_guess():
    fast = rank(CATALOG, "judge")
    assert fast[0] == "nvidia/nemotron-3.5-lightning-30b-a3b"
    assert not any("guard" in m or "embed" in m for m in fast)
    embed = rank(CATALOG, "embed")
    assert embed[0] == "nvidia/nemotron-3.5-embed-8b" and not any("vlm" in m for m in embed)
    assert rank(CATALOG, "chat")[0] == "mistralai/mistral-large-4-1t-a52b"
    assert size_b("x/mistral-large-4-1t-a52b") == 1000 and size_b("nemotron-3.5-bolt-e4b") == 4 and size_b("gpt-oss:20b") == 20


class Server:
    """Answers like a provider. `gone` models 404, `slow` ones wait, `broke`
    providers answer 402 to everything but /models."""

    def __init__(self, gone=(), slow=(), broke=()):
        self.gone, self.slow, self.broke = set(gone), set(slow), set(broke)
        self.asked: list[tuple[str, str]] = []

    async def __call__(self, req):
        host = req.url.host
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": m} for m in CATALOG]})
        model = json.loads(req.content)["model"]
        self.asked.append((host, model))
        if host in self.broke:
            return httpx.Response(402, json={"error": {"message": "Add usage credits"}})
        if model in self.gone:
            return httpx.Response(404, json={"detail": "Function not found for account"})
        if model in self.slow:
            await asyncio.sleep(0.15)
        if req.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2, 0.3]}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})


def setup(memory, tmp_path, server, providers=None, **knobs):
    providers = providers or [Provider("nvidia", "http://nvidia/v1", "K", "key",
                                       {"chat": "mistralai/mistral-large-4-1t-a52b", "embed": "nvidia/nv-embedqa-mistral-7b-v2"})]
    settings = Settings(home=tmp_path, providers=providers, **knobs)
    router = Router(settings, transport=httpx.MockTransport(server))
    return ModelScout(router, memory, settings), router


async def test_a_listed_embed_model_that_404s_is_replaced_by_one_that_answers(memory, tmp_path):
    server = Server(gone={"nvidia/nv-embedqa-mistral-7b-v2"})
    scout, router = setup(memory, tmp_path, server)
    report = await scout.run()
    nvidia = report["providers"]["nvidia"]
    assert nvidia["assigned"]["embed"] == "nvidia/nemotron-3.5-embed-8b"
    assert nvidia["checked"]["nvidia/nv-embedqa-mistral-7b-v2"]["kind"] == "missing_model"
    assert router.model_down("nvidia", "nvidia/nv-embedqa-mistral-7b-v2")
    assert router.candidates(router.providers[0], "embed") == ["nvidia/nemotron-3.5-embed-8b"]
    # the owner's own setting is left alone
    assert router.providers[0].cfg.models["embed"] == "nvidia/nv-embedqa-mistral-7b-v2"


async def test_the_judge_must_be_quick_and_small_work_goes_to_the_same_model(memory, tmp_path):
    server = Server(slow={"nvidia/nemotron-3.5-lightning-30b-a3b"})
    scout, _ = setup(memory, tmp_path, server, judge_budget_ms=100)
    report = await scout.run()
    picks = report["providers"]["nvidia"]["assigned"]
    assert picks["judge"] == "nvidia/nemotron-3.5-bolt-e4b"  # lightning answered, but too slowly
    assert picks["small"] == picks["judge"]
    assert report["providers"]["nvidia"]["suggested"]["tools"] == picks["judge"]  # suggested, never filled
    assert "tools" not in picks


async def test_picks_are_kept_and_loaded_on_the_next_start_without_asking_again(memory, tmp_path):
    server = Server(gone={"nvidia/nv-embedqa-mistral-7b-v2"})
    scout, _ = setup(memory, tmp_path, server)
    await scout.run()
    assert memory.kv_get(ASSIGN_KEY)["nvidia"]["judge"]
    asked_before = len(server.asked)
    fresh, router = setup(memory, tmp_path, server)
    fresh.load()
    assert router.has_role("judge") and len(server.asked) == asked_before
    await fresh.run()  # every answer is still cached
    assert len(server.asked) == asked_before


async def test_a_provider_out_of_credits_is_reported_rested_and_not_probed_further(memory, tmp_path):
    server = Server(broke={"cloud"})
    providers = [Provider("nvidia", "http://nvidia/v1", "K", "key", {"chat": "mistralai/mistral-large-4-1t-a52b"}),
                 Provider("ollama-cloud", "http://cloud/v1", "O", "okey", {})]
    scout, router = setup(memory, tmp_path, server, providers)
    report = await scout.run()
    cloud = report["providers"]["ollama-cloud"]
    assert cloud["problem"].startswith("quota") and cloud["assigned"] == {}
    assert sum(1 for host, _ in server.asked if host == "cloud") == 1  # one 402 is enough to know
    assert router.health()[1]["reason"] == "quota"
    assert report["providers"]["nvidia"]["assigned"]["embed"]


async def test_a_working_chat_model_set_by_the_owner_is_never_swapped(memory, tmp_path):
    scout, _ = setup(memory, tmp_path, Server())
    report = await scout.run()
    assert "chat" not in report["providers"]["nvidia"]["assigned"]
