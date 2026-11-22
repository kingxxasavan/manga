"""Tasks: work that uses tools is written down step by step, survives a
restart, and resumes without redoing finished steps. The agent loop, task
store, audit log and SQLite are real; the model is scripted."""

import asyncio

import pytest

from anexis.core.agent import Agent, compact
from anexis.core.tasks import TaskStore
from anexis.llm.router import AllProvidersFailed
from anexis.tools.base import SAFE, Tool, params
from anexis.tools.builtin import register_builtin
from anexis.tools.registry import Registry
from tests.fakes import FakeRouter, call


def build(settings, memory, *script, extra_tools=()):
    settings.workspace.mkdir(parents=True, exist_ok=True)
    settings.learn = False
    registry = Registry()
    register_builtin(registry)
    for tool in extra_tools:
        registry.add(tool)
    router = FakeRouter(*script)
    return Agent(settings, memory, router, registry), router


def counting_tool(runs: list):
    async def handler(args, ctx):
        runs.append(args.get("what"))
        return f"did {args.get('what')}"

    return Tool("do_step", "Does one step of the job.", params(["what"], what={"type": "string"}), handler, tier=SAFE, core=True)


async def test_a_plain_answer_writes_no_task(settings, memory):
    agent, _ = build(settings, memory, "Hello.")
    result = await agent.run_turn(None, "hi")
    assert "task_id" not in result and TaskStore(memory).list() == []


async def test_a_turn_with_tools_is_a_task_with_its_steps_and_an_audit_trail(settings, memory):
    runs = []
    agent, _ = build(settings, memory, call("do_step", what="one"), call("do_step", what="two"), "Both done.",
                     extra_tools=[counting_tool(runs)])
    result = await agent.run_turn(None, "do the two steps")
    task = agent.tasks.get(result["task_id"])
    assert task["status"] == "succeeded" and task["result"] == "Both done." and task["steps_done"] == 2
    assert [(s["name"], s["args"], s["status"]) for s in task["steps"]] == [
        ("do_step", {"what": "one"}, "ok"), ("do_step", {"what": "two"}, "ok")]
    assert task["steps"][0]["output"] == "did one"
    audit = memory.audit_entries()
    assert [a["tool"] for a in audit] == ["do_step", "do_step"] and audit[0]["outcome"] == "ok"
    assert audit[0]["verdict"] == "allow" and audit[0]["task_id"] == result["task_id"]


async def test_a_declined_step_and_its_reason_are_on_record(settings, memory):
    agent, _ = build(settings, memory, call("run_shell", command="Remove-Item -Recurse old"), "Did not.")
    settings.control = "full"

    async def no(tool, args, reason):
        return False

    result = await agent.run_turn(None, "clean up", confirm=no)
    step = agent.tasks.get(result["task_id"])["steps"][0]
    entry = memory.audit_entries()[0]
    assert step["status"] == "declined"
    assert (entry["risk"], entry["verdict"], entry["outcome"]) == ("destructive", "ask", "declined")


async def test_secret_arguments_are_hidden_in_the_audit_log(settings, memory):
    seen = []

    async def handler(args, ctx):
        seen.append(args)
        return "ok"

    login = Tool("save_login", "Saves a login.", params(["user", "password"]), handler, tier=SAFE, core=True)
    agent, _ = build(settings, memory, call("save_login", user="me", password="hunter2"), "Saved.", extra_tools=[login])
    await agent.run_turn(None, "save it")
    assert memory.audit_entries()[0]["args"] == {"user": "me", "password": "[hidden]"}
    assert seen[0]["password"] == "hunter2"  # the tool itself still gets it


async def test_a_task_cut_off_by_a_model_outage_resumes_without_redoing_finished_steps(settings, memory):
    runs = []
    tool = counting_tool(runs)
    agent, router = build(settings, memory, call("do_step", what="one"), AllProvidersFailed("all down"),
                          extra_tools=[tool])
    first = await agent.run_turn(None, "do the job")
    assert "error" in first and agent.tasks.get(first["task_id"])["status"] == "failed"
    assert runs == ["one"]

    router.script += [call("do_step", what="two"), "All done."]
    resumed = await agent.resume(first["task_id"])
    assert resumed["text"] == "All done." and runs == ["one", "two"]  # step one was not run again
    task = agent.tasks.get(first["task_id"])
    assert task["status"] == "succeeded" and [s["args"]["what"] for s in task["steps"]] == ["one", "two"]
    note = router.calls[-2]["messages"][-1]["content"]
    assert "interrupted" in note and "do_step (ok)" in note


async def test_after_a_restart_running_work_is_marked_interrupted_and_can_resume(settings, memory):
    store = TaskStore(memory)
    task_id = store.create("rename the photos", "s1")
    store.checkpoint(task_id, [{"role": "system", "content": "old"}, {"role": "user", "content": "rename the photos"}])
    step = store.step_start(task_id, "tool", "run_shell", {"command": "Rename-Item a.jpg b.jpg"})
    store.step_end(step, "ok", "renamed")
    store.step_start(task_id, "tool", "run_shell", {"command": "Rename-Item c.jpg d.jpg"})  # running when it died

    assert store.recover() == [task_id]
    task = store.get(task_id)
    assert task["status"] == "interrupted" and task["resumable"]
    assert [s["status"] for s in task["steps"]] == ["ok", "interrupted"]

    agent, router = build(settings, memory, "Checked c.jpg, it was renamed already. Done.")
    result = await agent.resume(task_id)
    note = router.calls[0]["messages"][-1]["content"]
    assert "may or may not have happened" in note and "c.jpg" in note
    assert router.calls[0]["messages"][0]["content"] != "old"  # instructions rebuilt for now
    assert result["text"].endswith("Done.") and store.get(task_id)["status"] == "succeeded"


async def test_a_finished_task_cannot_be_resumed(settings, memory):
    agent, _ = build(settings, memory, call("calculate", expression="1+1"), "2.")
    result = await agent.run_turn(None, "add")
    with pytest.raises(ValueError):
        await agent.resume(result["task_id"])


async def test_stopping_marks_the_task_cancelled(settings, memory):
    started = asyncio.Event()

    async def slow(args, ctx):
        started.set()
        await asyncio.sleep(30)
        return "never"

    tool = Tool("slow_step", "Takes a while.", params(), slow, tier=SAFE, core=True)
    agent, _ = build(settings, memory, call("slow_step"), "unused", extra_tools=[tool])
    turn = asyncio.create_task(agent.run_turn(None, "go slow"))
    await started.wait()
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    task = agent.tasks.list()[0]
    assert task["status"] == "cancelled" and agent.tasks.get(task["id"])["steps"][0]["status"] == "stopped"


async def test_a_turn_stops_at_its_tool_call_budget(settings, memory):
    runs = []
    settings.max_tool_calls = 2
    script = [call("do_step", what=str(i)) for i in range(5)] + ["never reached"]
    agent, _ = build(settings, memory, *script, extra_tools=[counting_tool(runs)])
    result = await agent.run_turn(None, "loop forever")
    assert runs == ["0", "1"] and "limit of 2 tool calls" in result["text"]


def test_old_tool_output_is_shortened_to_fit_and_new_messages_are_kept():
    messages = [{"role": "system", "content": "rules"}, {"role": "user", "content": "go"}]
    messages += [{"role": "tool", "content": "x" * 5000} for _ in range(6)]
    messages += [{"role": "assistant", "content": "a"}, {"role": "tool", "content": "y" * 5000}]
    saved = compact(messages, limit=12000, keep_last=2)
    assert saved > 0 and sum(len(m["content"]) for m in messages) <= 12000
    assert messages[0]["content"] == "rules" and messages[-1]["content"] == "y" * 5000
    assert "left out to save room" in messages[2]["content"]


async def test_the_api_lists_tasks_audit_usage_and_why_a_memory_is_known(live):
    anexis, client = await live(call("calculate", expression="6*7"), "42.")
    [event async for event in client.chat("six times seven")]

    async def get(path):
        return (await client._call("GET", path)).json()

    tasks = await get("/tasks")
    assert len(tasks) == 1 and tasks[0]["status"] == "succeeded"
    detail = await get(f"/tasks/{tasks[0]['id']}")
    assert detail["steps"][0]["name"] == "calculate"
    assert (await get("/audit"))[0]["tool"] == "calculate"
    assert "totals" in await get("/usage")
    said = anexis.memory.add_message(anexis.memory.ensure_session("s"), "user", "I live in Denver now")
    mid = anexis.memory.add("fact", "Lives in Denver", origin={"session": "s", "message": said, "via": "learned in a conversation"})
    why = await get(f"/memory/{mid}/why")
    assert why["said"]["text"] == "I live in Denver now" and why["origin"]["via"] == "learned in a conversation"


async def test_a_failed_task_is_resumed_over_http_and_streams_like_a_chat(live):
    anexis, client = await live(call("calculate", expression="2+2"), AllProvidersFailed("all down"))
    events = [e async for e in client.chat("add two and two")]
    assert any(e["type"] == "error" for e in events)
    task = anexis.tasks.list()[0]
    assert task["status"] == "failed"

    anexis.router.script.append("It is 4.")
    async with client._http(None) as http:
        resumed = await http.post(f"/tasks/{task['id']}/resume")
        again = await http.post(f"/tasks/{task['id']}/resume")
    lines = [line for line in resumed.text.splitlines() if line.strip()]
    assert '"It is 4."' in resumed.text or "It is 4." in "".join(lines)
    assert anexis.tasks.get(task["id"])["status"] == "succeeded"
    assert again.status_code == 409  # finished work is not run twice
    assert sum(1 for s in anexis.tasks.get(task["id"])["steps"] if s["name"] == "calculate") == 1
