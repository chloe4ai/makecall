"""Twilio: place the call, build the TwiML, check webhook signatures."""

from __future__ import annotations

import asyncio
from typing import Protocol
from urllib.parse import urlencode

from twilio.request_validator import RequestValidator
from twilio.rest import Client
from twilio.twiml.voice_response import Connect, VoiceResponse

from .config import Settings


class Telephony(Protocol):
    async def place_call(
        self, *, to: str, from_: str, twiml: str, status_callback: str, time_limit_s: int
    ) -> str: ...

    async def hangup(self, sid: str) -> None: ...

    def signature_ok(self, url: str, params: dict[str, str], signature: str) -> bool: ...


class TwilioTelephony:
    def __init__(self, settings: Settings):
        self._client = Client(settings.twilio_account_sid, settings.twilio_auth_token)
        self._validator = RequestValidator(settings.twilio_auth_token)

    async def place_call(self, *, to, from_, twiml, status_callback, time_limit_s) -> str:
        call = await asyncio.to_thread(
            self._client.calls.create,
            to=to,
            from_=from_,
            twiml=twiml,
            status_callback=status_callback,
            status_callback_event=["initiated", "ringing", "answered", "completed"],
            status_callback_method="POST",
            time_limit=time_limit_s,
            timeout=30,  # seconds to ring before giving up
            record=False,
        )
        return call.sid

    async def hangup(self, sid: str) -> None:
        await asyncio.to_thread(lambda: self._client.calls(sid).update(status="completed"))

    def signature_ok(self, url, params, signature) -> bool:
        return self._validator.validate(url, params, signature)


def callback_url(settings: Settings, path: str, call: dict) -> str:
    query = urlencode({"call_id": call["id"], "token": call["relay_token"]})
    return f"{settings.public_url}{path}?{query}"


def build_twiml(settings: Settings, call: dict) -> str:
    query = urlencode({"call_id": call["id"], "token": call["relay_token"]})
    relay_url = f"{settings.ws_base}/twilio/relay?{query}"
    language = call["language"]

    attrs: dict[str, str] = {
        "url": relay_url,
        "language": language,
        "interruptible": "any",
        "dtmf_detection": "true",
    }
    if settings.tts_provider:
        attrs["tts_provider"] = settings.tts_provider

    response = VoiceResponse()
    connect = Connect(action=callback_url(settings, "/twilio/connect-action", call))
    relay = connect.conversation_relay(**attrs)
    for code, voice in (("en-US", settings.voice_en), ("zh-CN", settings.voice_zh)):
        lang_attrs = {"code": code}
        if voice:
            lang_attrs["voice"] = voice
        relay.language(**lang_attrs)
    response.append(connect)
    return str(response)
