"""Call lifecycle, shared by the REST API and the MCP server."""

from __future__ import annotations

import asyncio
import hmac
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

import httpx
from pydantic import BaseModel, Field, field_validator

from . import phone
from .agent import LLM
from .config import Settings
from .db import DB, TERMINAL_STATUSES
from .relay import RelaySession
from .summary import Summarizer, has_conversation, no_conversation_outcome
from .telephony import Telephony, build_twiml, callback_url

log = logging.getLogger("makecall.service")


class CallRequest(BaseModel):
    to: str = Field(description="Number to call. E.164 (+14155550100) or US formatting.")
    task: str = Field(min_length=3, max_length=4000, description="What the call should accomplish, in plain language.")
    context: str | None = Field(
        default=None,
        max_length=8000,
        description="Facts the assistant may share on the call (name, booking reference, preferred times). Nothing else will be shared.",
    )
    language: Literal["en-US", "zh-CN"] = Field(default="en-US", description="Language to open the call in.")
    on_behalf_of: str | None = Field(default=None, max_length=100, description="Name the assistant says it is calling for.")
    callback_url: str | None = Field(default=None, description="HTTPS URL to POST the finished call record to.")
    max_minutes: int | None = Field(default=None, ge=1, le=60, description="Hard limit on call length.")

    @field_validator("callback_url")
    @classmethod
    def _https_only(cls, v: str | None) -> str | None:
        if v is not None and not v.startswith("https://"):
            raise ValueError("callback_url must be https")
        return v


class CallError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


PUBLIC_FIELDS = (
    "id", "status", "to_number", "from_number", "task", "context", "language", "on_behalf_of",
    "max_minutes", "error", "end_reason", "transcript", "outcome", "created_at", "answered_at", "ended_at",
)


def public_view(call: dict[str, Any]) -> dict[str, Any]:
    view = {k: call.get(k) for k in PUBLIC_FIELDS}
    view["done"] = call.get("finalized_at") is not None and call.get("outcome") is not None
    return view


@dataclass
class CallService:
    settings: Settings
    db: DB
    telephony: Telephony | None
    llm_factory: Callable[[], LLM]
    summarizer: Summarizer
    http: httpx.AsyncClient | None = None
    active: dict[str, RelaySession] = field(default_factory=dict)
    _background: set[asyncio.Task] = field(default_factory=set)
    _end_args: dict[str, Any] = field(default_factory=dict)

    # --- caller-facing ----------------------------------------------------

    async def place_call(self, key_id: str, req: CallRequest) -> dict[str, Any]:
        if self.telephony is None:
            raise CallError(503, "Twilio is not configured on this server (TWILIO_* env vars).")
        try:
            to = phone.validate(req.to, self.settings.allowed_prefixes)
        except phone.NumberRejected as exc:
            raise CallError(422, f"number rejected: {exc}") from None
        if self.db.calls_since(key_id, time.time() - 86400) >= self.settings.daily_call_limit:
            raise CallError(429, f"daily limit of {self.settings.daily_call_limit} calls reached for this key")

        max_minutes = min(req.max_minutes or self.settings.max_call_minutes, self.settings.max_call_minutes)
        call = self.db.create_call(
            key_id=key_id,
            to_number=to,
            from_number=self.settings.twilio_from_number,
            task=req.task,
            context=req.context,
            language=req.language,
            on_behalf_of=req.on_behalf_of,
            callback_url=req.callback_url,
            max_minutes=max_minutes,
        )
        try:
            sid = await self.telephony.place_call(
                to=to,
                from_=self.settings.twilio_from_number,
                twiml=build_twiml(self.settings, call),
                status_callback=callback_url(self.settings, "/twilio/status", call),
                time_limit_s=max_minutes * 60,
            )
        except Exception as exc:  # Twilio REST errors carry a useful message
            log.warning("placing call %s failed: %s", call["id"], exc)
            self.db.update_call(call["id"], status="failed", error=str(exc)[:500], ended_at=time.time())
            await self.maybe_finalize(call["id"])
            raise CallError(502, f"Twilio refused the call: {exc}") from None
        self.db.update_call(call["id"], twilio_sid=sid, status="initiated")
        return public_view(self.db.get_call(call["id"]))  # type: ignore[arg-type]

    def get_call(self, key_id: str, call_id: str) -> dict[str, Any]:
        call = self.db.get_call(call_id)
        if call is None or call["key_id"] != key_id:
            raise CallError(404, "no such call")
        return public_view(call)

    def list_calls(self, key_id: str, limit: int = 20) -> list[dict[str, Any]]:
        return [public_view(c) for c in self.db.list_calls(key_id, max(1, min(limit, 100)))]

    async def hang_up(self, key_id: str, call_id: str) -> dict[str, Any]:
        call = self.db.get_call(call_id)
        if call is None or call["key_id"] != key_id:
            raise CallError(404, "no such call")
        if call["status"] not in TERMINAL_STATUSES and call.get("twilio_sid") and self.telephony:
            await self.telephony.hangup(call["twilio_sid"])
            self.db.update_call(call_id, end_reason="hung up via API")
        return public_view(self.db.get_call(call_id))  # type: ignore[arg-type]

    async def wait_for(self, key_id: str, call_id: str, timeout_s: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        while True:
            view = self.get_call(key_id, call_id)
            if view["done"] or time.monotonic() >= deadline:
                return view
            await asyncio.sleep(2)

    # --- Twilio-facing ----------------------------------------------------

    def call_for_token(self, call_id: str, token: str) -> dict[str, Any] | None:
        call = self.db.get_call(call_id)
        if call is None or not hmac.compare_digest(call["relay_token"], token):
            return None
        return call

    async def on_status(self, call: dict[str, Any], status: str) -> None:
        now = time.time()
        fields: dict[str, Any] = {"status": status}
        if status == "in-progress" and not call.get("answered_at"):
            fields["answered_at"] = now
        if status in TERMINAL_STATUSES:
            fields["ended_at"] = now
        self.db.update_call(call["id"], **fields)
        if status in TERMINAL_STATUSES:
            await self.maybe_finalize(call["id"])

    def new_relay_session(self, call: dict[str, Any], send) -> RelaySession:
        from .agent import CallAgent
        from .prompts import call_system_prompt

        agent = CallAgent(
            self.llm_factory(),
            call_system_prompt(
                task=call["task"],
                context=call["context"],
                language=call["language"],
                on_behalf_of=call["on_behalf_of"],
                timezone=self.settings.timezone,
            ),
        )
        session = RelaySession(
            agent=agent,
            send=send,
            language=call["language"],
            opener_delay_s=self.settings.opener_delay_s,
            speech_wait_factor=self.settings.speech_wait_factor,
        )
        self.active[call["id"]] = session
        return session

    async def relay_closed(self, call_id: str, session: RelaySession) -> None:
        await session.close()
        self.active.pop(call_id, None)
        fields: dict[str, Any] = {"transcript": session.transcript}
        if session.end_args:
            fields["end_reason"] = "assistant ended the call"
        self.db.update_call(call_id, **fields)
        self._end_args[call_id] = session.end_args
        await self.maybe_finalize(call_id)

    # --- finishing --------------------------------------------------------

    async def maybe_finalize(self, call_id: str) -> None:
        """Summarize once both the call has ended and the relay has closed."""
        call = self.db.get_call(call_id)
        if call is None or call["status"] not in TERMINAL_STATUSES or call_id in self.active:
            return
        if not self.db.claim_finalize(call_id):
            return
        task = asyncio.create_task(self._finalize(call))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _finalize(self, call: dict[str, Any]) -> None:
        end_args = self._end_args.pop(call["id"], None)
        if has_conversation(call["transcript"]):
            try:
                outcome = await self.summarizer.summarize(call, end_args)
            except Exception as exc:
                log.exception("summary failed for %s", call["id"])
                outcome = {
                    "result": (end_args or {}).get("result", "not_completed"),
                    "summary": f"Summary unavailable ({exc.__class__.__name__}); read the transcript.",
                    "key_facts": [],
                    "follow_ups": [],
                }
        else:
            outcome = no_conversation_outcome(call["status"], call.get("error"))
        if end_args:
            outcome["assistant_note"] = end_args.get("note")
        self.db.update_call(call["id"], outcome=outcome)
        await self._deliver(call["id"])

    async def _deliver(self, call_id: str) -> None:
        call = self.db.get_call(call_id)
        if not call or not call.get("callback_url") or self.http is None:
            return
        try:
            await self.http.post(call["callback_url"], json=public_view(call), timeout=10)
        except httpx.HTTPError as exc:
            log.warning("callback for %s failed: %s", call_id, exc)

    async def drain(self) -> None:
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)
