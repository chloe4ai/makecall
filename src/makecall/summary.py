"""After the call: turn the transcript into a short structured report."""

from __future__ import annotations

import logging
from typing import Any, Literal, Protocol

import anthropic
from pydantic import BaseModel, Field

from .agent import FALLBACK_BETA, supports_server_fallback
from .prompts import SUMMARY_SYSTEM

log = logging.getLogger("makecall.summary")


class CallOutcome(BaseModel):
    result: Literal["completed", "partially_completed", "not_completed", "voicemail"] = Field(
        description="Whether the task was accomplished. Use voicemail when only a voicemail was reached."
    )
    summary: str = Field(description="Two to four sentences: what happened on the call.")
    key_facts: list[str] = Field(
        description="Concrete facts learned: dates, times, prices, names, confirmation numbers. Empty if none."
    )
    follow_ups: list[str] = Field(description="What the person still needs to do, if anything. Empty if nothing.")


class Summarizer(Protocol):
    async def summarize(self, call: dict[str, Any], end_args: dict[str, Any] | None) -> dict[str, Any]: ...


def render_transcript(transcript: list[dict[str, Any]]) -> str:
    lines = []
    for e in transcript:
        if e["role"] == "agent":
            text = e["text"]
            if e.get("interrupted"):
                text += f'  (interrupted; they heard: "{e.get("heard", "")}")'
            lines.append(f"Assistant: {text}")
        elif e["role"] == "callee":
            lines.append(f"Other side: {e['text']}")
        else:
            lines.append(f"[{e['text']}]")
    return "\n".join(lines)


def has_conversation(transcript: list[dict[str, Any]]) -> bool:
    return any(e["role"] in ("agent", "callee") for e in transcript)


class ClaudeSummarizer:
    def __init__(self, client: anthropic.AsyncAnthropic, model: str):
        self.client = client
        self.model = model

    async def summarize(self, call, end_args):
        note = ""
        if end_args:
            note = f"\n\nThe assistant's own note when it hung up ({end_args.get('result')}): {end_args.get('note', '')}"
        prompt = (
            f"<task>\n{call['task']}\n</task>\n\n"
            f"<transcript>\n{render_transcript(call['transcript'])}\n</transcript>"
            f"{note}\n\nWrite the report for this call. Speech-to-text errors are possible; "
            "when a detail is uncertain, say so rather than guessing."
        )
        kwargs: dict[str, Any] = dict(
            model=self.model,
            max_tokens=16000,
            system=SUMMARY_SYSTEM,
            messages=[{"role": "user", "content": prompt}],
            output_format=CallOutcome,
            output_config={"effort": "medium"},
        )
        if supports_server_fallback(self.model):
            kwargs.update(betas=[FALLBACK_BETA], fallbacks="default")
        response = await self.client.beta.messages.parse(**kwargs)
        if response.stop_reason == "refusal" or response.parsed_output is None:
            return {
                "result": (end_args or {}).get("result", "not_completed"),
                "summary": "No summary: the model declined or returned nothing. Read the transcript.",
                "key_facts": [],
                "follow_ups": [],
            }
        return response.parsed_output.model_dump()


def no_conversation_outcome(status: str, error: str | None) -> dict[str, Any]:
    reasons = {
        "busy": "The line was busy.",
        "no-answer": "Nobody answered.",
        "canceled": "The call was canceled before it connected.",
        "failed": "The call could not be placed.",
    }
    summary = reasons.get(status, f"The call ended ({status}) before any conversation.")
    if error:
        summary += f" {error}"
    return {
        "result": "not_completed",
        "summary": summary,
        "key_facts": [],
        "follow_ups": ["Try again later."] if status in ("busy", "no-answer") else [],
    }
