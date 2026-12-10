"""FastAPI app: REST API, Twilio webhooks, the relay websocket, and /mcp."""

from __future__ import annotations

import contextlib
import logging
from typing import Any

import anthropic
import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response
from mcp.server.transport_security import TransportSecuritySettings

from . import __version__
from .agent import AnthropicLLM
from .config import Settings
from .db import DB
from .mcp_server import KeyAuthMiddleware, build_mcp
from .service import CallError, CallRequest, CallService
from .summary import ClaudeSummarizer
from .telephony import Telephony, TwilioTelephony

log = logging.getLogger("makecall.api")


def default_service(settings: Settings) -> CallService:
    client = anthropic.AsyncAnthropic()
    return CallService(
        settings=settings,
        db=DB(settings.db_path),
        telephony=TwilioTelephony(settings) if settings.twilio_configured else None,
        llm_factory=lambda: AnthropicLLM(client, settings.model, settings.effort),
        summarizer=ClaudeSummarizer(client, settings.summary_model),
        http=httpx.AsyncClient(),
    )


def create_app(settings: Settings | None = None, service: CallService | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    svc = service or default_service(settings)

    mcp = build_mcp(svc)
    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        # Every request carries an API key, so DNS-rebinding protection adds nothing.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI):
        async with mcp.session_manager.run():
            yield
        await svc.drain()

    app = FastAPI(title="makecall", version=__version__, lifespan=lifespan)
    app.state.service = svc

    @app.exception_handler(CallError)
    async def _call_error(_: Request, exc: CallError):
        return JSONResponse({"error": exc.message}, status_code=exc.status)

    def require_key(request: Request) -> str:
        raw = request.headers.get("x-api-key", "")
        auth = request.headers.get("authorization", "")
        if not raw and auth.lower().startswith("bearer "):
            raw = auth[7:].strip()
        key_id = svc.db.key_id_for(raw) if raw else None
        if not key_id:
            raise HTTPException(401, "missing or invalid API key", headers={"WWW-Authenticate": "Bearer"})
        return key_id

    # --- REST ---------------------------------------------------------------

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"ok": True, "version": __version__, "twilio": svc.telephony is not None}

    @app.post("/v1/calls", status_code=201)
    async def create_call(req: CallRequest, key_id: str = Depends(require_key)) -> dict[str, Any]:
        return await svc.place_call(key_id, req)

    @app.get("/v1/calls")
    async def list_calls(limit: int = 20, key_id: str = Depends(require_key)) -> list[dict[str, Any]]:
        return svc.list_calls(key_id, limit)

    @app.get("/v1/calls/{call_id}")
    async def get_call(call_id: str, wait: int = 0, key_id: str = Depends(require_key)) -> dict[str, Any]:
        """`?wait=N` blocks up to N seconds (max 120) for the call to finish."""
        if wait > 0:
            return await svc.wait_for(key_id, call_id, min(wait, 120))
        return svc.get_call(key_id, call_id)

    @app.post("/v1/calls/{call_id}/hangup")
    async def hang_up(call_id: str, key_id: str = Depends(require_key)) -> dict[str, Any]:
        return await svc.hang_up(key_id, call_id)

    # --- Twilio -------------------------------------------------------------

    async def twilio_call(request: Request) -> tuple[dict[str, Any], dict[str, str]]:
        params = {k: str(v) for k, v in (await request.form()).items()}
        call = svc.call_for_token(request.query_params.get("call_id", ""), request.query_params.get("token", ""))
        if call is None:
            raise HTTPException(404)
        tel: Telephony | None = svc.telephony
        if tel is not None:
            url = f"{settings.public_url}{request.url.path}?{request.url.query}"
            if not tel.signature_ok(url, params, request.headers.get("x-twilio-signature", "")):
                raise HTTPException(403, "bad Twilio signature")
        return call, params

    @app.post("/twilio/status")
    async def twilio_status(request: Request) -> Response:
        call, params = await twilio_call(request)
        status = params.get("CallStatus", "")
        if status:
            await svc.on_status(call, status)
        return Response(status_code=204)

    @app.post("/twilio/connect-action")
    async def twilio_connect_action(request: Request) -> Response:
        await twilio_call(request)
        twiml = '<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>'
        return Response(twiml, media_type="application/xml")

    @app.websocket("/twilio/relay")
    async def twilio_relay(ws: WebSocket) -> None:
        call = svc.call_for_token(ws.query_params.get("call_id", ""), ws.query_params.get("token", ""))
        if call is None or call.get("finalized_at") or call["id"] in svc.active:
            await ws.close(code=1008)
            return
        await ws.accept()
        session = svc.new_relay_session(call, ws.send_json)
        try:
            while True:
                await session.handle(await ws.receive_json())
        except WebSocketDisconnect:
            pass
        except Exception:
            log.exception("relay for %s crashed", call["id"])
        finally:
            await svc.relay_closed(call["id"], session)

    # Everything else falls through to the MCP app, which serves /mcp.
    app.mount("/", KeyAuthMiddleware(mcp_app, svc.db))
    return app
