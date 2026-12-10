"""Bridge between a Twilio ConversationRelay websocket and the CallAgent.

Twilio does speech-to-text and text-to-speech. It sends us what the other
side said (`prompt`), when they talked over us (`interrupt`) and keypresses
(`dtmf`); we stream back text tokens to speak, digits to send, and `end`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Awaitable, Callable

import anthropic

from .agent import Action, CallAgent, TurnResult

log = logging.getLogger("makecall.relay")

Send = Callable[[dict[str, Any]], Awaitable[None]]

GOODBYE = {
    "en-US": "Sorry, I have to end the call here. Thank you, goodbye.",
    "zh-CN": "抱歉，我需要先结束这通电话了。谢谢，再见。",
}


def speech_seconds(text: str, language: str) -> float:
    """Rough time for TTS to finish saying `text`, so we don't hang up mid-goodbye."""
    if not text:
        return 0.0
    chars_per_second = 4.5 if language.startswith("zh") else 14.0
    return min(15.0, 0.8 + len(text) / chars_per_second)


class RelaySession:
    def __init__(
        self,
        *,
        agent: CallAgent,
        send: Send,
        language: str,
        opener_delay_s: float = 3.5,
        speech_wait_factor: float = 1.0,
    ):
        self.agent = agent
        self.send = send
        self.language = language
        self.opener_delay_s = opener_delay_s
        self.speech_wait_factor = speech_wait_factor

        self.transcript: list[dict[str, Any]] = []
        self.end_args: dict[str, Any] | None = None
        self.ended = False
        self.connected = False

        self._turn_task: asyncio.Task | None = None
        self._opener_task: asyncio.Task | None = None
        self._heard_anything = False
        self._current_spoken = ""

    # --- transcript -------------------------------------------------------

    def _log(self, role: str, text: str, **extra: Any) -> None:
        self.transcript.append({"role": role, "text": text, "t": round(time.time(), 2), **extra})

    # --- inbound messages -------------------------------------------------

    async def handle(self, msg: dict[str, Any]) -> None:
        kind = msg.get("type")
        if kind == "setup":
            self.connected = True
            self._log("event", "call connected")
            self.agent.note("call connected")
            self._opener_task = asyncio.create_task(self._opener())
        elif kind == "prompt":
            if msg.get("last") is False:
                return  # partial transcript; wait for the final one
            text = (msg.get("voicePrompt") or "").strip()
            if not text or self.ended:
                return
            self._heard_anything = True
            self._log("callee", text)
            await self._cancel_turn(reason="they spoke again before you replied")
            self._start_turn(text)
        elif kind == "interrupt":
            if self.ended:
                return  # saying goodbye; let the hang-up go through
            heard = (msg.get("utteranceUntilInterrupt") or "").strip()
            task = self._turn_task
            if task and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                if self._current_spoken:
                    self._log("agent", self._current_spoken, interrupted=True, heard=heard)
            else:
                self._mark_interrupted(heard)
            self.agent.note(f'they interrupted you; they heard only: "{heard}"' if heard else "they interrupted you before you said anything")
        elif kind == "dtmf":
            digit = str(msg.get("digit", ""))
            self._log("event", f"other side pressed {digit}")
            self.agent.note(f"the other side pressed {digit}")
        elif kind == "error":
            self._log("event", f"relay error: {msg.get('description', '')}")
            log.warning("relay error: %s", msg)

    async def close(self) -> None:
        for task in (self._opener_task, self._turn_task):
            if task and not task.done():
                task.cancel()
        await asyncio.gather(
            *(t for t in (self._opener_task, self._turn_task) if t), return_exceptions=True
        )

    # --- turns ------------------------------------------------------------

    async def _opener(self) -> None:
        await asyncio.sleep(self.opener_delay_s)
        if not self._heard_anything and self._turn_task is None and not self.ended:
            self._start_turn(None)

    def _start_turn(self, heard: str | None) -> None:
        if self._opener_task and not self._opener_task.done():
            self._opener_task.cancel()
        self._turn_task = asyncio.create_task(self._turn(heard))

    async def _cancel_turn(self, reason: str) -> None:
        task = self._turn_task
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if self._current_spoken:
                self._log("agent", self._current_spoken, interrupted=True)
                self.agent.note(f'{reason}; you had said: "{self._current_spoken}"')

    def _mark_interrupted(self, heard: str) -> None:
        for entry in reversed(self.transcript):
            if entry["role"] == "agent":
                entry["interrupted"] = True
                entry["heard"] = heard
                return

    async def _turn(self, heard: str | None) -> None:
        self._current_spoken = ""

        async def on_text(token: str) -> None:
            self._current_spoken += token
            await self.send({"type": "text", "token": token, "last": False})

        try:
            result = await self.agent.respond(heard, on_text)
        except asyncio.CancelledError:
            raise
        except anthropic.APIError as exc:
            log.exception("model request failed")
            self._log("event", f"model error: {exc.__class__.__name__}")
            await self._finish({"result": "not_completed", "note": f"The model request failed ({exc.__class__.__name__})."}, spoken="")
            return
        except Exception:
            log.exception("turn failed")
            self._log("event", "internal error")
            await self._finish({"result": "not_completed", "note": "makecall hit an internal error."}, spoken="")
            return

        if result.spoken:
            await self.send({"type": "text", "token": "", "last": True})
            self._log("agent", result.spoken)
        await self._apply(result)

    async def _apply(self, result: TurnResult) -> None:
        for action in result.actions:
            if action.kind == "press_keys":
                self._log("event", f"pressed {action.args['digits']}")
                await self.send({"type": "sendDigits", "digits": action.args["digits"]})
            elif action.kind == "switch_language":
                code = action.args["code"]
                self.language = code
                self._log("event", f"switched language to {code}")
                await self.send({"type": "language", "ttsLanguage": code, "transcriptionLanguage": code})
        end: Action | None = result.end
        if end:
            await self._finish(end.args, spoken=result.spoken)

    async def _finish(self, args: dict[str, Any], *, spoken: str) -> None:
        if self.ended:
            return
        self.ended = True
        if not spoken:
            spoken = GOODBYE.get(self.language, GOODBYE["en-US"])
            await self.send({"type": "text", "token": spoken, "last": True})
            self._log("agent", spoken)
        self.end_args = args
        self._log("event", "assistant ended the call")
        await asyncio.sleep(speech_seconds(spoken, self.language) * self.speech_wait_factor)
        await self.send({"type": "end", "handoffData": json.dumps({"reason": "assistant_ended", **args})})
