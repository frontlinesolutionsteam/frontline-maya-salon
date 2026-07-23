"""
main.py — FastAPI app for the salon voice receptionist.

Two endpoints matter for the voice path:
  POST /twilio/voice  — Twilio hits this on an inbound call; we answer with TwiML
                        that opens a bidirectional Media Stream to /ws/media.
  WS   /ws/media      — the Media Streams socket; MediaStreamHandler runs the
                        whole STT→LLM→TTS pipeline over it.

Health and a couple of read-only helpers round it out. Confirmations/SMS/Slack
(Stage 4) hang off the booking path, not here.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, PlainTextResponse

from salon import booking_index
from salon.config import LLM_MODEL_HOTPATH, load_tenant, resolve_by_phone
from salon.voice.media_stream import MediaStreamHandler

load_dotenv(dotenv_path=Path(__file__).resolve().parent.parent / ".env", override=False)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s | %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("salon")

app = FastAPI(title="Maya for Salons")

# Public wss:// host Twilio dials back on. On Railway this is the deploy domain;
# for local testing it's your ngrok/tunnel host. No scheme — we build wss:// below.
PUBLIC_HOST = os.getenv("PUBLIC_HOST", "").replace("https://", "").replace("http://", "").rstrip("/")
DEFAULT_TENANT = os.getenv("SALON_TENANT", "test_salon")


@app.on_event("startup")
async def _startup() -> None:
    await booking_index.init_db()
    logger.info(f"Salon receptionist up | model={LLM_MODEL_HOTPATH} | host={PUBLIC_HOST or '(unset)'}")


@app.get("/health")
async def health() -> JSONResponse:
    return JSONResponse({
        "status": "ok",
        "model": LLM_MODEL_HOTPATH,
        "public_host": PUBLIC_HOST or None,
        "keys": {
            "anthropic": bool(os.getenv("ANTHROPIC_API_KEY")),
            "deepgram": bool(os.getenv("DEEPGRAM_API_KEY")),
            "elevenlabs": bool(os.getenv("ELEVENLABS_API_KEY")),
            "calcom": bool(os.getenv("CALCOM_API_KEY")),
        },
    })


@app.post("/twilio/voice")
async def twilio_voice(request: Request) -> PlainTextResponse:
    """Answer an inbound call with TwiML that opens the Media Stream."""
    form = await request.form()
    to_phone = form.get("To", "")
    from_phone = form.get("From", "")

    # Resolve tenant by the dialed number; fall back to the default tenant.
    config = resolve_by_phone(to_phone) or load_tenant(DEFAULT_TENANT)
    tenant_id = config.tenant_id if config else DEFAULT_TENANT

    host = PUBLIC_HOST or request.url.hostname
    ws_url = f"wss://{host}/ws/media"

    # <Connect><Stream> is bidirectional — we send audio back on this socket.
    # Caller phone + tenant ride along as <Parameter>s so the WS knows the call.
    twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
  <Connect>
    <Stream url="{ws_url}">
      <Parameter name="caller" value="{_xml(from_phone)}"/>
      <Parameter name="tenant" value="{_xml(tenant_id)}"/>
    </Stream>
  </Connect>
</Response>"""
    return PlainTextResponse(twiml, media_type="text/xml")


@app.websocket("/ws/media")
async def ws_media(ws: WebSocket) -> None:
    await ws.accept()

    async def send_json(obj: dict) -> None:
        await ws.send_json(obj)

    handler: MediaStreamHandler | None = None
    try:
        while True:
            msg = await ws.receive_json()
            # The tenant/caller arrive on the "start" event's customParameters;
            # build the handler there once we know which salon this is.
            if handler is None:
                if msg.get("event") != "start":
                    continue
                params = msg.get("start", {}).get("customParameters", {}) or {}
                tenant_id = params.get("tenant", DEFAULT_TENANT)
                caller = params.get("caller", "")
                config = load_tenant(tenant_id) or load_tenant(DEFAULT_TENANT)
                if not config:
                    logger.error(f"No tenant config for '{tenant_id}' — closing")
                    await ws.close(code=1011)
                    return
                handler = MediaStreamHandler(send_json, config, caller)
            await handler.handle(msg)
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("WS media handler error")
    finally:
        if handler:
            await handler.close()


def _xml(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
