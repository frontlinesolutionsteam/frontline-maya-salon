"""
stt_stream.py — Deepgram streaming STT over a raw WebSocket.

μ-law 8kHz in, matching Twilio's Media Streams format exactly — NO resampling on
the hot path. We react the instant the caller stops (endpointing ~300ms), with
UtteranceEnd as a backstop, and surface SpeechStarted so the orchestrator can do
barge-in.

Callbacks (all optional), fired from the receive loop:
  on_partial(text)          interim transcript — for barge-in / early assembly
  on_final(text, is_end)    a finalized segment; is_end=True when the caller has
                            actually stopped (speech_final or UtteranceEnd)
  on_speech_started()       VAD detected speech — trigger barge-in
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Awaitable, Callable, Optional
from urllib.parse import urlencode

import websockets
from websockets.asyncio.client import connect as ws_connect

logger = logging.getLogger(__name__)

DEEPGRAM_WS = "wss://api.deepgram.com/v1/listen"

# Tuned for phone speech and low latency. endpointing fires speech_final ~300ms
# after the last word; utterance_end_ms=1000 is the independent backstop that
# catches gaps the endpointer misses. interim_results is required for both.
_PARAMS = {
    "model": "nova-3",
    "language": "en",
    "encoding": "mulaw",
    "sample_rate": "8000",
    "channels": "1",
    "interim_results": "true",
    "endpointing": "300",
    "utterance_end_ms": "1000",
    "vad_events": "true",
    "smart_format": "true",
    "punctuate": "true",
    "numerals": "true",   # spoken digits → "4155551234" (phone numbers, times)
    "no_delay": "true",
}


class DeepgramStream:
    def __init__(
        self,
        api_key: str,
        *,
        on_partial: Optional[Callable[[str], Awaitable[None] | None]] = None,
        on_final: Optional[Callable[[str, bool], Awaitable[None] | None]] = None,
        on_speech_started: Optional[Callable[[], Awaitable[None] | None]] = None,
    ):
        self._api_key = api_key
        self._on_partial = on_partial
        self._on_final = on_final
        self._on_speech_started = on_speech_started
        self._ws = None   # websockets.asyncio.client.ClientConnection
        self._recv_task: Optional[asyncio.Task] = None
        self._keepalive_task: Optional[asyncio.Task] = None
        # Finalized-but-not-yet-ended segments accumulate here until the caller
        # actually stops, then flush as one utterance (handles mid-sentence pauses).
        self._pending: list[str] = []

    async def connect(self) -> None:
        url = f"{DEEPGRAM_WS}?{urlencode(_PARAMS)}"
        self._ws = await ws_connect(
            url, additional_headers={"Authorization": f"Token {self._api_key}"}
        )
        self._recv_task = asyncio.create_task(self._receive_loop())
        self._keepalive_task = asyncio.create_task(self._keepalive_loop())
        logger.info("Deepgram STT connected")

    async def send_audio(self, mulaw: bytes) -> None:
        """Forward a raw μ-law frame straight from Twilio — no transformation."""
        if self._ws:
            try:
                await self._ws.send(mulaw)
            except websockets.ConnectionClosed:
                pass

    async def _keepalive_loop(self) -> None:
        # Deepgram drops idle sockets after ~10s; KeepAlive holds it open during
        # silences (e.g. while Maya is talking and the caller isn't).
        try:
            while self._ws:
                await asyncio.sleep(5)
                await self._ws.send(json.dumps({"type": "KeepAlive"}))
        except (websockets.ConnectionClosed, asyncio.CancelledError):
            pass

    async def _receive_loop(self) -> None:
        try:
            async for raw in self._ws:
                try:
                    msg = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    continue
                await self._handle(msg)
        except websockets.ConnectionClosed:
            pass
        except Exception:
            logger.exception("Deepgram receive loop crashed")

    async def _handle(self, msg: dict) -> None:
        mtype = msg.get("type")

        if mtype == "SpeechStarted":
            await _maybe_await(self._on_speech_started)
            return

        if mtype == "UtteranceEnd":
            # Backstop end-of-speech: flush whatever finalized segments we have.
            await self._flush_pending()
            return

        if mtype != "Results":
            return

        alt = (msg.get("channel", {}).get("alternatives") or [{}])[0]
        transcript = (alt.get("transcript") or "").strip()
        is_final = msg.get("is_final", False)
        speech_final = msg.get("speech_final", False)

        if not transcript:
            # An empty speech_final still marks end-of-speech — flush the buffer.
            if speech_final:
                await self._flush_pending()
            return

        if not is_final:
            await _maybe_await(self._on_partial, transcript)
            return

        # Finalized segment. Buffer it; only emit as a completed utterance when
        # the caller has actually stopped (speech_final), else keep collecting.
        self._pending.append(transcript)
        if speech_final:
            await self._flush_pending()

    async def _flush_pending(self) -> None:
        if not self._pending:
            return
        utterance = " ".join(self._pending).strip()
        self._pending.clear()
        if utterance:
            await _maybe_await(self._on_final, utterance, True)

    async def close(self) -> None:
        for task in (self._keepalive_task, self._recv_task):
            if task:
                task.cancel()
        if self._ws:
            try:
                await self._ws.send(json.dumps({"type": "CloseStream"}))
                await self._ws.close()
            except (websockets.ConnectionClosed, RuntimeError):
                pass
        self._ws = None


async def _maybe_await(cb, *args) -> None:
    if cb is None:
        return
    res = cb(*args)
    if asyncio.iscoroutine(res):
        await res
