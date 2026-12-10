"""The calling agent: conversation state plus one Claude request per turn.

Transport-agnostic. The Twilio relay and the terminal simulator both drive it
the same way: feed it what the other side said, stream back what to say, then
carry out the actions it returns (press keys, switch language, hang up).

History is append-only. Nothing already sent to the model is edited or
removed; interruptions and tool results are added as new content on the next
turn. That keeps the prompt cache warm and preserved thinking valid.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol

import anthropic

from .prompts import LANGUAGE_NAMES

FALLBACK_BETA = "server-side-fallback-2026-07-01"

OnText = Callable[[str], Awaitable[None]]

TOOLS: list[dict[str, Any]] = [
    {
        "name": "press_keys",
        "description": (
            "Send touch-tone digits on the line. Use for automated phone menus and when a "
            "system asks you to enter a number. Do not speak to a menu; press keys instead."
        ),
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "digits": {
                    "type": "string",
                    "description": "Characters 0-9, * and #. A lowercase w adds a half-second pause.",
                }
            },
            "required": ["digits"],
        },
    },
    {
        "name": "wait",
        "description": (
            "Stay silent this turn. Use while on hold, during hold music, or when an announcement "
            "or the other side's partial sentence needs no reply yet."
        ),
        "eager_input_streaming": True,
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "switch_language",
        "description": "Switch both your speech and the speech recognition to another language for the rest of the call.",
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {"code": {"type": "string", "enum": sorted(LANGUAGE_NAMES)}},
            "required": ["code"],
        },
    },
    {
        "name": "end_call",
        "description": (
            "Hang up after your goodbye has been spoken. Say the goodbye as text in the same turn, "
            "before calling this."
        ),
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "result": {
                    "type": "string",
                    "enum": ["completed", "partially_completed", "not_completed"],
                    "description": "Whether the task was accomplished on this call.",
                },
                "note": {
                    "type": "string",
                    "description": "What you learned or arranged, for the person you are calling for.",
                },
            },
            "required": ["result", "note"],
        },
    },
]

_DIGITS = re.compile(r"[0-9*#w]{1,40}")
_END_RESULTS = {"completed", "partially_completed", "not_completed"}


@dataclass
class LLMTurn:
    content: list[Any]
    stop_reason: str | None


class LLM(Protocol):
    async def turn(
        self, *, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]], on_text: OnText
    ) -> LLMTurn: ...


def supports_server_fallback(model: str) -> bool:
    # Haiku has no server-side fallback; a list there is a 400.
    return model.startswith(("claude-opus-5", "claude-sonnet-5-5", "claude-fable-5"))


class AnthropicLLM:
    """One streamed Messages API request per conversational turn."""

    def __init__(self, client: anthropic.AsyncAnthropic, model: str, effort: str):
        self.client = client
        self.model = model
        self.effort = effort

    async def turn(self, *, system, messages, tools, on_text) -> LLMTurn:
        kwargs: dict[str, Any] = dict(
            model=self.model,
            max_tokens=8000,
            system=system,
            messages=messages,
            tools=tools,
            output_config={"effort": self.effort},
            cache_control={"type": "ephemeral"},
        )
        if supports_server_fallback(self.model):
            kwargs.update(betas=[FALLBACK_BETA], fallbacks="default")
        async with self.client.beta.messages.stream(**kwargs) as stream:
            async for event in stream:
                if event.type == "text" and event.text:
                    await on_text(event.text)
            message = await stream.get_final_message()
        return LLMTurn(content=list(message.content), stop_reason=message.stop_reason)


@dataclass
class Action:
    kind: str  # press_keys | wait | switch_language | end_call
    args: dict[str, Any] = field(default_factory=dict)


@dataclass
class TurnResult:
    spoken: str
    actions: list[Action]

    @property
    def end(self) -> Action | None:
        return next((a for a in self.actions if a.kind == "end_call"), None)


def _field(block: Any, name: str) -> Any:
    return block.get(name) if isinstance(block, dict) else getattr(block, name, None)


def _run_tool(name: str, args: Any) -> tuple[Action | None, str, bool]:
    """Validate one tool call. Returns (action, tool_result text, ok)."""
    if not isinstance(args, dict):
        return None, "invalid input: expected an object", False
    if name == "press_keys":
        digits = args.get("digits")
        if not isinstance(digits, str) or not _DIGITS.fullmatch(digits):
            return None, "invalid digits: use only 0-9, *, # and w", False
        return Action("press_keys", {"digits": digits}), f"sent {digits}", True
    if name == "wait":
        return Action("wait"), "waiting silently", True
    if name == "switch_language":
        code = args.get("code")
        if code not in LANGUAGE_NAMES:
            return None, f"unsupported language; choose one of {', '.join(LANGUAGE_NAMES)}", False
        return Action("switch_language", {"code": code}), f"now speaking {LANGUAGE_NAMES[code]}", True
    if name == "end_call":
        result, note = args.get("result"), args.get("note")
        if result not in _END_RESULTS or not isinstance(note, str):
            return None, "invalid input: result must be one of completed/partially_completed/not_completed and note a string", False
        return Action("end_call", {"result": result, "note": note}), "hanging up", True
    return None, f"unknown tool {name}", False


class CallAgent:
    def __init__(self, llm: LLM, system_prompt: str):
        self.llm = llm
        self.system = system_prompt
        self.messages: list[dict[str, Any]] = []
        self._pending: list[dict[str, Any]] = []

    def note(self, text: str) -> None:
        """Queue a phone-system note for the next turn, e.g. an interruption."""
        self._pending.append({"type": "text", "text": f"[{text}]"})

    async def respond(self, heard: str | None, on_text: OnText) -> TurnResult:
        """Run one turn. `heard` is the other side's words, or None to speak first.

        If the task running this is cancelled (the other side interrupted
        before the reply was ready), the input is put back so the next turn
        still sees it.
        """
        content = self._pending
        self._pending = []
        if heard is not None:
            content = content + [{"type": "text", "text": heard}]
        if not content:
            content = [{"type": "text", "text": "[call connected; the other side has not spoken yet]"}]

        spoken: list[str] = []

        async def emit(text: str) -> None:
            spoken.append(text)
            await on_text(text)

        try:
            turn = await self.llm.turn(
                system=self.system,
                messages=[*self.messages, {"role": "user", "content": content}],
                tools=TOOLS,
                on_text=emit,
            )
        except BaseException:
            self._pending = content + self._pending
            raise

        # No await between here and the return: the history update is atomic
        # with respect to cancellation.
        self.messages.append({"role": "user", "content": content})
        self.messages.append({"role": "assistant", "content": turn.content})

        actions: list[Action] = []
        results: list[dict[str, Any]] = []
        truncated = turn.stop_reason in ("max_tokens", "refusal")
        for block in turn.content:
            if _field(block, "type") != "tool_use":
                continue
            if truncated:
                action, text, ok = None, "not run: the turn was cut off", False
            else:
                action, text, ok = _run_tool(_field(block, "name"), _field(block, "input"))
            result: dict[str, Any] = {"type": "tool_result", "tool_use_id": _field(block, "id"), "content": text}
            if not ok:
                result["is_error"] = True
            results.append(result)
            if action:
                actions.append(action)

        if turn.stop_reason == "refusal":
            actions.append(Action("end_call", {"result": "not_completed", "note": "The model declined to continue this call."}))

        # tool_result blocks must lead the next user message.
        self._pending = results + self._pending
        return TurnResult(spoken="".join(spoken), actions=actions)
