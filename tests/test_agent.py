import asyncio

import pytest

from makecall.agent import CallAgent
from conftest import FakeLLM


async def collect(agent, heard):
    out = []

    async def on_text(t):
        out.append(t)

    result = await agent.respond(heard, on_text)
    return result, "".join(out)


async def test_streams_text_and_keeps_history_append_only():
    llm = FakeLLM([[("text", "Hi, this is an AI assistant.")], [("text", "Great, thanks.")]])
    agent = CallAgent(llm, "system")
    agent.note("call connected")

    result, streamed = await collect(agent, "Hello, Luigi's.")
    assert result.spoken == streamed
    assert streamed.strip() == "Hi, this is an AI assistant."
    assert llm.requests[0][0]["content"] == [
        {"type": "text", "text": "[call connected]"},
        {"type": "text", "text": "Hello, Luigi's."},
    ]

    await collect(agent, "Sure.")
    # The second request starts with exactly the first request's messages.
    assert llm.requests[1][: len(llm.requests[0])] == llm.requests[0]


async def test_tool_results_lead_the_next_user_message():
    llm = FakeLLM([[("tool", "press_keys", {"digits": "2"})], [("text", "Hi.")]])
    agent = CallAgent(llm, "system")

    result, _ = await collect(agent, "For reservations, press 2.")
    assert [a.kind for a in result.actions] == ["press_keys"]

    agent.note("the other side pressed 9")
    await collect(agent, "Thanks for holding.")
    nxt = llm.requests[1][-1]["content"]
    assert nxt[0]["type"] == "tool_result" and nxt[0]["content"] == "sent 2"
    assert nxt[1]["text"] == "[the other side pressed 9]"
    assert nxt[2]["text"] == "Thanks for holding."


async def test_invalid_tool_input_is_reported_not_run():
    llm = FakeLLM([[("tool", "press_keys", {"digits": "call 911"})], [("text", "ok")]])
    agent = CallAgent(llm, "system")
    result, _ = await collect(agent, "menu")
    assert result.actions == []
    await collect(agent, "menu again")
    tr = llm.requests[1][-1]["content"][0]
    assert tr["type"] == "tool_result" and tr["is_error"] is True


async def test_cancelled_turn_puts_input_back():
    llm = FakeLLM([[("text", "never said")], [("text", "Sure.")]], delay=5)
    agent = CallAgent(llm, "system")

    task = asyncio.create_task(collect(agent, "Do you have a table?"))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert agent.messages == []

    llm.delay = 0
    await collect(agent, "For how many?")
    texts = [b["text"] for b in llm.requests[1][-1]["content"]]
    assert texts == ["Do you have a table?", "For how many?"]


async def test_refusal_ends_the_call():
    llm = FakeLLM([[("text", "")]], stop_reason="refusal")
    agent = CallAgent(llm, "system")
    result, _ = await collect(agent, "hello")
    assert result.end is not None and result.end.args["result"] == "not_completed"
