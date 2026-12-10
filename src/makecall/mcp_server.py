"""MCP endpoint (/mcp, streamable HTTP). Same API keys as REST, sent as a Bearer token."""

from __future__ import annotations

import inspect
import json
from typing import Any, Literal

from mcp.server.mcpserver import Context, MCPServer

from .db import DB
from .service import CallError, CallRequest, CallService

INSTRUCTIONS = """makecall places real phone calls with an AI voice that speaks for the user.

Before calling place_call, confirm with the user who will be called and what the assistant will say or ask on their behalf; a placed call cannot be taken back. Put only facts the user agreed to share in `context`.

A call takes minutes. After place_call, use wait_for_call (it blocks up to its timeout) or get_call until `done` is true, then report the outcome's summary, key facts and follow-ups to the user."""


def _key_id(ctx: Context) -> str:
    request = ctx.request_context.request
    key_id = getattr(getattr(request, "state", None), "key_id", None) if request is not None else None
    if not key_id:
        raise PermissionError("missing or invalid API key")
    return key_id


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


def build_mcp(service: CallService) -> MCPServer:
    mcp = MCPServer(name="makecall", instructions=INSTRUCTIONS, version="0.1.0")

    def tool(fn):
        return mcp.tool(description=inspect.cleandoc(fn.__doc__ or ""))(fn)

    @tool
    async def place_call(
        to: str,
        task: str,
        ctx: Context,
        context: str | None = None,
        language: Literal["en-US", "zh-CN"] = "en-US",
        on_behalf_of: str | None = None,
        max_minutes: int | None = None,
    ) -> str:
        """Place an outbound phone call that an AI voice conducts to accomplish `task`.

        to: number to dial, E.164 like +14155550100.
        task: what the call should accomplish, e.g. "Ask whether they have a table for 4 at 7pm Friday and book it under Chloe."
        context: the only facts the assistant may share (names, booking references, availability).
        language: en-US or zh-CN; the assistant can switch mid-call if the other side prefers the other.
        on_behalf_of: name the assistant says it is calling for.
        """
        try:
            call = await service.place_call(
                _key_id(ctx),
                CallRequest(
                    to=to, task=task, context=context, language=language,
                    on_behalf_of=on_behalf_of, max_minutes=max_minutes,
                ),
            )
        except CallError as exc:
            return _dump({"error": exc.message})
        return _dump(call)

    @tool
    async def get_call(call_id: str, ctx: Context) -> str:
        """Current state of a call: status, transcript so far, and the outcome once `done` is true."""
        try:
            return _dump(service.get_call(_key_id(ctx), call_id))
        except CallError as exc:
            return _dump({"error": exc.message})

    @tool
    async def wait_for_call(call_id: str, ctx: Context, timeout_seconds: int = 240) -> str:
        """Block until the call is done (outcome written) or the timeout passes, then return it."""
        try:
            return _dump(await service.wait_for(_key_id(ctx), call_id, max(5, min(timeout_seconds, 600))))
        except CallError as exc:
            return _dump({"error": exc.message})

    @tool
    async def list_calls(ctx: Context, limit: int = 10) -> str:
        """Recent calls placed with this API key, newest first."""
        calls = service.list_calls(_key_id(ctx), limit)
        brief = [
            {k: c[k] for k in ("id", "status", "to_number", "task", "created_at", "done")}
            | {"result": (c.get("outcome") or {}).get("result")}
            for c in calls
        ]
        return _dump(brief)

    @tool
    async def hang_up(call_id: str, ctx: Context) -> str:
        """End a call that is still ringing or in progress."""
        try:
            return _dump(await service.hang_up(_key_id(ctx), call_id))
        except CallError as exc:
            return _dump({"error": exc.message})

    return mcp


class KeyAuthMiddleware:
    """Rejects requests without a valid makecall key; stores the key id on the request."""

    def __init__(self, app, db: DB):
        self.app = app
        self.db = db

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        raw = headers.get("x-api-key", "")
        auth = headers.get("authorization", "")
        if not raw and auth.lower().startswith("bearer "):
            raw = auth[7:].strip()
        key_id = self.db.key_id_for(raw) if raw else None
        if not key_id:
            body = b'{"error":"missing or invalid API key"}'
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [(b"content-type", b"application/json"), (b"www-authenticate", b"Bearer")],
            })
            await send({"type": "http.response.body", "body": body})
            return
        scope.setdefault("state", {})["key_id"] = key_id
        await self.app(scope, receive, send)
