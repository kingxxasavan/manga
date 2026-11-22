"""The voice's "was that for me?" judge. These import the real Hail Mary
attention code and Anexis's adapter, without the audio packages."""

import asyncio

from anexis.voice.hailmary.attention import Attention
from anexis.voice.hailmary.engine import JudgeLLM
from tests.fakes import FakeRouter

WAKE = ["jarvis", "j", "jay"]
LEAD = ["hey", "ok", "so"]


def attention(judge, use_judge=True):
    cfg = {"attention": {"mode": "smart", "wake_words": WAKE, "lead_ins": LEAD, "follow_up_s": 8,
                         "judge": use_judge, "judge_timeout_s": 0.2}}
    return Attention(cfg, judge)


class Broken:
    async def complete(self, messages, **_):
        raise ConnectionError("no model")


class Slow:
    async def complete(self, messages, **_):
        await asyncio.sleep(1)
        return "yes"


async def test_the_judge_asks_for_the_quick_job_with_no_retries_and_no_hidden_reasoning():
    router = FakeRouter(roles={"judge": ["no"]})
    said = await JudgeLLM(router).complete([{"role": "user", "content": "x"}], max_tokens=3)
    call = router.calls[0]
    assert said == "no" and call["role"] == "judge"
    assert call["knobs"]["reasoning"] == "off" and call["knobs"]["retries"] == 0 and call["knobs"]["max_tokens"] >= 8


async def test_background_talk_is_ignored_when_the_judge_cannot_answer():
    for judge in (Broken(), Slow()):
        ears = attention(judge)
        ears.mark_spoke()  # what conversation.py does for every utterance in smart mode
        decision = await ears.decide("get slammed", [])
        assert (decision.directed, decision.reason) == (False, "judge_unavailable")


async def test_saying_the_name_still_works_when_the_judge_is_down():
    ears = attention(Broken())
    ears.mark_spoke()
    decision = await ears.decide("Jarvis, what's due tomorrow", [])
    assert decision.directed and decision.command.startswith("what's due")


async def test_without_a_judge_configured_follow_ups_work_as_before():
    ears = attention(Broken(), use_judge=False)
    ears.mark_spoke()
    assert (await ears.decide("and the one after that", [])).reason == "follow_up"
