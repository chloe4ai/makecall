import asyncio

from makecall.agent import CallAgent
from makecall.relay import RelaySession, speech_seconds
from conftest import FakeLLM


def make(llm, **kw):
    sent = []

    async def send(msg):
        sent.append(msg)

    session = RelaySession(agent=CallAgent(llm, "system"), send=send, language=kw.pop("language", "en-US"), **kw)
    return session, sent


async def settle(session):
    if session._turn_task:
        await asyncio.gather(session._turn_task, return_exceptions=True)


async def test_speaks_first_after_silence():
    llm = FakeLLM([[("text", "Hi, this is an AI assistant calling for Chloe.")]])
    session, sent = make(llm, opener_delay_s=0.01, speech_wait_factor=0)
    await session.handle({"type": "setup"})
    await asyncio.sleep(0.05)
    await settle(session)
    assert sent[-1] == {"type": "text", "token": "", "last": True}
    assert llm.requests[0][0]["content"] == [{"type": "text", "text": "[call connected]"}]


async def test_no_opener_when_they_speak_first():
    llm = FakeLLM([[("text", "Hi.")]])
    session, _ = make(llm, opener_delay_s=0.05, speech_wait_factor=0)
    await session.handle({"type": "setup"})
    await session.handle({"type": "prompt", "voicePrompt": "Hello?", "last": True})
    await asyncio.sleep(0.1)
    await settle(session)
    assert len(llm.requests) == 1


async def test_interrupt_after_reply_is_noted_for_next_turn():
    llm = FakeLLM([[("text", "We'd like a table for four at seven.")], [("text", "Sure.")]])
    session, _ = make(llm, opener_delay_s=30, speech_wait_factor=0)
    await session.handle({"type": "setup"})
    await session.handle({"type": "prompt", "voicePrompt": "Hi.", "last": True})
    await settle(session)
    await session.handle({"type": "interrupt", "utteranceUntilInterrupt": "We'd like a table"})
    await session.handle({"type": "prompt", "voicePrompt": "Sorry, for how many?", "last": True})
    await settle(session)

    agent_entry = next(e for e in session.transcript if e["role"] == "agent")
    assert agent_entry["interrupted"] and agent_entry["heard"] == "We'd like a table"
    texts = [b.get("text") for b in llm.requests[1][-1]["content"]]
    assert texts == ['[they interrupted you; they heard only: "We\'d like a table"]', "Sorry, for how many?"]


async def test_new_speech_cancels_a_reply_still_being_generated():
    llm = FakeLLM([[("text", "first")], [("text", "second")]], delay=1)
    session, _ = make(llm, opener_delay_s=30, speech_wait_factor=0)
    await session.handle({"type": "setup"})
    await session.handle({"type": "prompt", "voicePrompt": "Hello,", "last": True})
    await asyncio.sleep(0.01)
    llm.delay = 0
    await session.handle({"type": "prompt", "voicePrompt": "Luigi's, how can I help?", "last": True})
    await settle(session)
    texts = [b.get("text") for b in llm.requests[-1][-1]["content"]]
    assert texts == ["[call connected]", "Hello,", "Luigi's, how can I help?"]


async def test_goodbye_is_not_cut_short_by_interrupt():
    llm = FakeLLM([[("text", "Thanks, goodbye."), ("tool", "end_call", {"result": "completed", "note": "done"})]])
    session, sent = make(llm, opener_delay_s=30, speech_wait_factor=0.05)
    await session.handle({"type": "setup"})
    await session.handle({"type": "prompt", "voicePrompt": "Anything else?", "last": True})
    await asyncio.sleep(0.01)
    await session.handle({"type": "interrupt", "utteranceUntilInterrupt": "Thanks"})
    await settle(session)
    assert sent[-1]["type"] == "end"


async def test_refusal_says_a_canned_goodbye():
    llm = FakeLLM([[]], stop_reason="refusal")
    session, sent = make(llm, opener_delay_s=30, speech_wait_factor=0, language="zh-CN")
    await session.handle({"type": "setup"})
    await session.handle({"type": "prompt", "voicePrompt": "喂？", "last": True})
    await settle(session)
    assert "再见" in sent[-2]["token"] and sent[-1]["type"] == "end"


def test_speech_estimate():
    assert speech_seconds("", "en-US") == 0
    assert speech_seconds("谢谢，再见。", "zh-CN") > speech_seconds("Thanks, bye.", "en-US")
    assert speech_seconds("x" * 10000, "en-US") == 15.0
