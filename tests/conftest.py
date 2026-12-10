from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi.testclient import TestClient

from makecall.agent import LLMTurn
from makecall.api import create_app
from makecall.config import Settings
from makecall.db import DB
from makecall.service import CallService


class FakeLLM:
    """Plays back scripted turns. Each turn is a list of ("text", str) / ("tool", name, input)."""

    def __init__(self, script: list[list[tuple]], delay: float = 0.0, stop_reason: str | None = None):
        self.script = list(script)
        self.delay = delay
        self.stop_reason = stop_reason
        self.requests: list[list[dict[str, Any]]] = []

    async def turn(self, *, system, messages, tools, on_text) -> LLMTurn:
        self.requests.append(copy.deepcopy(messages))
        if self.delay:
            await asyncio.sleep(self.delay)
        items = self.script.pop(0) if self.script else [("text", "Okay.")]
        content: list[dict[str, Any]] = []
        for n, item in enumerate(items):
            if item[0] == "text":
                for word in item[1].split(" "):
                    await on_text(word + " ")
                content.append({"type": "text", "text": item[1]})
            else:
                content.append({"type": "tool_use", "id": f"toolu_{len(self.requests)}_{n}", "name": item[1], "input": item[2]})
        stop = self.stop_reason or ("tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn")
        return LLMTurn(content=content, stop_reason=stop)


@dataclass
class FakeTelephony:
    placed: list[dict[str, Any]] = field(default_factory=list)
    hung_up: list[str] = field(default_factory=list)
    fail_with: Exception | None = None
    signatures_valid: bool = True

    async def place_call(self, *, to, from_, twiml, status_callback, time_limit_s) -> str:
        if self.fail_with:
            raise self.fail_with
        self.placed.append(dict(to=to, from_=from_, twiml=twiml, status_callback=status_callback, time_limit_s=time_limit_s))
        return f"CA{len(self.placed):032d}"

    async def hangup(self, sid: str) -> None:
        self.hung_up.append(sid)

    def signature_ok(self, url, params, signature) -> bool:
        return self.signatures_valid


class FakeSummarizer:
    def __init__(self):
        self.calls: list[dict[str, Any]] = []

    async def summarize(self, call, end_args):
        self.calls.append({"call": call, "end_args": end_args})
        return {
            "result": (end_args or {}).get("result", "completed"),
            "summary": "Fake summary.",
            "key_facts": ["fact"],
            "follow_ups": [],
        }


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        public_url="https://makecall.test",
        db_path=str(tmp_path / "test.db"),
        twilio_from_number="+14155550000",
        daily_call_limit=3,
        opener_delay_s=30,
        speech_wait_factor=0,
    )


@dataclass
class Harness:
    client: TestClient
    service: CallService
    telephony: FakeTelephony
    summarizer: FakeSummarizer
    llms: list[FakeLLM]
    key: str
    script: list[list[list[tuple]]]

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.key}"}


@pytest.fixture
def harness(settings):
    telephony = FakeTelephony()
    summarizer = FakeSummarizer()
    llms: list[FakeLLM] = []
    scripts: list[list[list[tuple]]] = []

    def llm_factory():
        llm = FakeLLM(scripts.pop(0) if scripts else [])
        llms.append(llm)
        return llm

    db = DB(settings.db_path)
    _, key = db.create_key("test")
    service = CallService(
        settings=settings, db=db, telephony=telephony, llm_factory=llm_factory, summarizer=summarizer
    )
    app = create_app(settings, service)
    with TestClient(app) as client:
        yield Harness(client, service, telephony, summarizer, llms, key, scripts)
