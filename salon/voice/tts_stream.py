"""
tts_stream.py — ElevenLabs streaming TTS over a WebSocket.

The single biggest latency win in the build:
  - eleven_flash_v2_5 (~75ms model latency)
  - output_format=ulaw_8000 — audio comes back in EXACTLY Twilio's format, so
    there is no transcoding step on the hot path.
  - streaming input: we push Claude's text in as it streams (clause by clause)
    and get audio back incrementally, first audio playing while Claude is still
    generating the rest.

One `ElevenLabsStream` per Maya utterance. Open it, `send_text()` clauses as they
arrive from the LLM, `flush()` at clause boundaries to force early audio, then
`done()` to close input. Audio chunks arrive via the `on_audio` callback as raw
μ-law bytes ready to hand to Twilio.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Awaitable, Callable, Optional
from urllib.parse import urlencode

import websockets
from websockets.asyncio.client import connect as ws_connect

logger = logging.getLogger(__name__)

EL_WS_BASE = "wss://api.elevenlabs.io/v1/text-to-speech"


class ElevenLabsStream:
    def __init__(
        self,
        api_key: str,
        voice_id: str,
        *,
        model_id: str = "eleven_flash_v2_5",
        on_audio: Optional[Callable[[bytes], Awaitable[None] | None]] = None,
        voice_settings: Optional[dict] = None,
    ):
        self._api_key = api_key
        self._voice_id = voice_id
        self._model_id = model_id
        self._on_audio = on_audio
        self._voice_settings = voice_settings or {
            "stability": 0.5,
            "similarity_boost": 0.8,
            "style": 0.3,
            "use_speaker_boost": True,
        }
        self._ws = None   # websockets.asyncio.client.ClientConnection
        self._recv_task: Optional[asyncio.Task] = None
        self._closed = False

    async def connect(self) -> None:
        params = {
            "model_id": self._model_id,
            "output_format": "ulaw_8000",   # Twilio's native format — no transcode
            # Flush aggressively at short character counts so first audio comes
            # back fast; we also flush explicitly at clause boundaries.
            "inactivity_timeout": "20",
            "auto_mode": "false",
        }
        url = f"{EL_WS_BASE}/{self._voice_id}/stream-input?{urlencode(params)}"
        self._ws = await ws_connect(
            url, additional_headers={"xi-api-key": self._api_key}
        )
        # Initial message primes the connection with voice settings. The single
        # space is the required BOS marker for the input stream.
        await self._ws.send(json.dumps({
            "text": " ",
            "voice_settings": self._voice_settings,
            "generation_config": {"chunk_length_schedule": [50, 120, 160, 290]},
        }))
        self._recv_task = asyncio.create_task(self._receive_loop())

    async def send_text(self, text: str, *, flush: bool = False) -> None:
        """Push a clause. flush=True forces ElevenLabs to synthesize it now."""
        if not self._ws or self._closed or not text:
            return
        try:
            await self._ws.send(json.dumps({"text": text, "flush": flush}))
        except websockets.ConnectionClosed:
            pass

    async def flush(self) -> None:
        if self._ws and not self._closed:
            try:
                await self._ws.send(json.dumps({"text": "", "flush": True}))
            except websockets.ConnectionClosed:
                pass

    async def done(self) -> None:
        """Signal end of input (empty string) and wait for the tail of audio."""
        if not self._ws or self._closed:
            return
        try:
            await self._ws.send(json.dumps({"text": ""}))
        except websockets.ConnectionClosed:
            return
        if self._recv_task:
            try:
                await asyncio.wait_for(self._recv_task, timeout=10)
            except asyncio.TimeoutError:
                logger.warning("ElevenLabs tail audio timed out")

    async def _receive_loop(self) -> None:
        try:
            async for raw in self._ws:
                try:
                    msg = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    continue
                audio_b64 = msg.get("audio")
                if audio_b64:
                    audio = base64.b64decode(audio_b64)
                    if self._on_audio:
                        res = self._on_audio(audio)
                        if asyncio.iscoroutine(res):
                            await res
                if msg.get("isFinal"):
                    break
        except websockets.ConnectionClosed:
            pass
        except Exception:
            logger.exception("ElevenLabs receive loop crashed")

    async def abort(self) -> None:
        """Hard stop (barge-in) — drop the socket without waiting for tail audio."""
        self._closed = True
        if self._recv_task:
            self._recv_task.cancel()
        if self._ws:
            try:
                await self._ws.close()
            except (websockets.ConnectionClosed, RuntimeError):
                pass
        self._ws = None
