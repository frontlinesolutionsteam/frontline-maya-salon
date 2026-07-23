"""
media_stream.py — Twilio Media Streams orchestrator (the hot path).

Ties the whole pipeline together on ONE WebSocket:

    Twilio media (μ-law in) → Deepgram → Claude (stream) → ElevenLabs (μ-law out)
                                                              → Twilio media (out)

Design points that protect latency and "feels human":

- Audio goes back as `media` messages on the SAME socket (never <Play>).
- Outbound audio is paced in 20ms/160-byte frames so Twilio's buffer stays
  shallow — which makes barge-in instant.
- Barge-in: when Deepgram reports the caller speaking WHILE Maya is talking, we
  (a) abort the LLM+TTS, (b) drain our outbound queue, (c) send Twilio `clear`,
  then let Maya re-plan on the new utterance.
- A turn runs as its own task so the Twilio receive loop never blocks.

One handler instance per call.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
from typing import Optional

from salon.config import SalonConfig
from salon.conversation import Conversation
from salon.voice.llm_stream import stream_turn
from salon.voice.stt_stream import DeepgramStream
from salon.voice.timing import CallTimer, TurnTimer
from salon.voice.tts_stream import ElevenLabsStream

logger = logging.getLogger(__name__)

FRAME_BYTES = 160          # 20ms of 8kHz μ-law
FRAME_SECONDS = 0.02
VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "21m00Tcm4TlvDq8ikWAM")


class MediaStreamHandler:
    def __init__(self, send_json, config: SalonConfig, caller_phone: str):
        self._send_json = send_json           # async fn: dict -> None (to Twilio)
        self.config = config
        self.caller_phone = caller_phone

        self.stream_sid: str = ""
        self.call_sid: str = ""
        self.convo: Optional[Conversation] = None
        self.timer = CallTimer()

        self._stt: Optional[DeepgramStream] = None
        self._out_queue: asyncio.Queue = asyncio.Queue()
        self._sender_task: Optional[asyncio.Task] = None
        self._turn_task: Optional[asyncio.Task] = None

        # Barge-in / turn state
        self._speaking = False          # Maya currently has audio out
        self._abort = asyncio.Event()   # set to cut the in-flight turn
        self._turn_seq = 0
        self._active_tts: Optional[ElevenLabsStream] = None
        self._current_turn: Optional[TurnTimer] = None
        self._closed = False

    # ── Twilio event dispatch ─────────────────────────────────────────────────

    async def handle(self, msg: dict) -> None:
        event = msg.get("event")
        if event == "start":
            await self._on_start(msg)
        elif event == "media":
            await self._on_media(msg)
        elif event == "mark":
            self._on_mark(msg)
        elif event == "stop":
            await self.close()

    async def _on_start(self, msg: dict) -> None:
        start = msg.get("start", {})
        self.stream_sid = start.get("streamSid", "")
        self.call_sid = start.get("callSid", "")
        self.timer.call_sid = self.call_sid
        # customParameters may override the caller phone (set on the <Stream>).
        params = start.get("customParameters", {}) or {}
        self.caller_phone = params.get("caller", self.caller_phone)

        self.convo = Conversation(self.config, self.caller_phone, self.call_sid)
        logger.info(f"Call started | sid={self.call_sid} | caller={self.caller_phone}")

        self._sender_task = asyncio.create_task(self._sender_loop())

        # STT with barge-in wired in.
        self._stt = DeepgramStream(
            os.getenv("DEEPGRAM_API_KEY", ""),
            on_final=self._on_utterance,
            on_speech_started=self._on_speech_started,
        )
        await self._stt.connect()

        # Greet immediately (spoken, no LLM round-trip).
        await self._speak_static(self.config.greeting)

    async def _on_media(self, msg: dict) -> None:
        payload = msg.get("media", {}).get("payload")
        if payload and self._stt:
            await self._stt.send_audio(base64.b64decode(payload))

    def _on_mark(self, msg: dict) -> None:
        # Twilio echoes a mark once it has PLAYED up to that point. The
        # end-of-utterance mark tells us Maya finished speaking.
        name = msg.get("mark", {}).get("name", "")
        if name.startswith("utt-") and name == f"utt-{self._turn_seq}":
            self._speaking = False

    # ── Barge-in ──────────────────────────────────────────────────────────────

    async def _on_speech_started(self) -> None:
        # Caller started talking. If Maya is mid-utterance, that's an interruption.
        if self._speaking:
            logger.info("Barge-in: caller interrupted")
            if self._current_turn:
                self._current_turn.barged_in = True
            await self._barge_in()

    async def _barge_in(self) -> None:
        self._abort.set()
        if self._active_tts:
            await self._active_tts.abort()
            self._active_tts = None
        # Drop everything queued and flush Twilio's own buffer.
        self._drain_queue()
        await self._send_clear()
        self._speaking = False

    # ── Turn handling ─────────────────────────────────────────────────────────

    async def _on_utterance(self, transcript: str, is_end: bool) -> None:
        if not transcript.strip() or self._closed:
            return
        logger.info(f"Caller said: {transcript!r}")
        # A new utterance supersedes any in-flight turn (also covers barge-in
        # where the abort already fired).
        if self._turn_task and not self._turn_task.done():
            self._abort.set()
            self._turn_task.cancel()
        self._turn_task = asyncio.create_task(self._run_turn(transcript))

    async def _run_turn(self, transcript: str) -> None:
        self._turn_seq += 1
        seq = self._turn_seq
        self._abort.clear()
        self._speaking = True
        turn = self.timer.start_turn()
        self._current_turn = turn

        tts = ElevenLabsStream(
            os.getenv("ELEVENLABS_API_KEY", ""),
            VOICE_ID,
            on_audio=lambda audio: self._enqueue_audio(audio, turn),
        )
        self._active_tts = tts
        try:
            await tts.connect()

            async def on_clause(clause: str) -> None:
                turn.mark_tts_first_chunk()
                await tts.send_text(clause, flush=True)

            await stream_turn(
                self.convo,
                transcript,
                on_first_token=turn.mark_llm_first_token,
                on_clause=on_clause,
                should_abort=self._abort.is_set,
            )
            if not self._abort.is_set():
                await tts.done()
                await self._mark_end(seq)
        except asyncio.CancelledError:
            await tts.abort()
            raise
        except Exception:
            logger.exception(f"Turn {seq} failed")
            await self._speak_static(
                "Sorry, I'm having a little trouble. Let me get your name and "
                "number so someone can call you right back."
            )
        finally:
            if self._active_tts is tts:
                self._active_tts = None
            if turn.speech_to_speech_ms is not None:
                logger.info(turn.summary())

    async def _speak_static(self, text: str) -> None:
        """Speak a fixed line (greeting, fallback) — no LLM, straight to TTS."""
        self._turn_seq += 1
        seq = self._turn_seq
        self._speaking = True
        tts = ElevenLabsStream(
            os.getenv("ELEVENLABS_API_KEY", ""),
            VOICE_ID,
            on_audio=lambda audio: self._enqueue_audio(audio, None),
        )
        self._active_tts = tts
        try:
            await tts.connect()
            await tts.send_text(text, flush=True)
            await tts.done()
            await self._mark_end(seq)
        finally:
            if self._active_tts is tts:
                self._active_tts = None

    # ── Outbound audio ────────────────────────────────────────────────────────

    def _enqueue_audio(self, audio: bytes, turn: Optional[TurnTimer]) -> None:
        # Rechunk ElevenLabs' arbitrary-sized μ-law into 20ms Twilio frames.
        for i in range(0, len(audio), FRAME_BYTES):
            self._out_queue.put_nowait(("audio", audio[i:i + FRAME_BYTES], turn))

    async def _mark_end(self, seq: int) -> None:
        self._out_queue.put_nowait(("mark", f"utt-{seq}", None))

    async def _sender_loop(self) -> None:
        """Pace frames to Twilio at real-time (20ms) so its buffer stays shallow."""
        try:
            while not self._closed:
                kind, data, turn = await self._out_queue.get()
                if kind == "audio":
                    if turn is not None:
                        turn.mark_twilio_first_frame()
                    await self._send_json({
                        "event": "media",
                        "streamSid": self.stream_sid,
                        "media": {"payload": base64.b64encode(data).decode()},
                    })
                    await asyncio.sleep(FRAME_SECONDS)
                elif kind == "mark":
                    await self._send_json({
                        "event": "mark",
                        "streamSid": self.stream_sid,
                        "mark": {"name": data},
                    })
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Sender loop crashed")

    def _drain_queue(self) -> None:
        while not self._out_queue.empty():
            try:
                self._out_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def _send_clear(self) -> None:
        await self._send_json({"event": "clear", "streamSid": self.stream_sid})

    # ── Teardown ──────────────────────────────────────────────────────────────

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._abort.set()
        for task in (self._turn_task, self._sender_task):
            if task:
                task.cancel()
        if self._active_tts:
            await self._active_tts.abort()
        if self._stt:
            await self._stt.close()

        # If the caller hung up without booking anything, ping the salon so a
        # lead isn't silently lost.
        if self.convo and not self.convo.ctx.did_book:
            from salon import ops
            ops.notify_missed_call(
                self.config, self.caller_phone, "caller ended the call",
                tasks=self.convo.ctx.background,
            )

        # Let fire-and-forget confirmations finish before we tear down the loop.
        if self.convo and self.convo.ctx.background:
            try:
                await asyncio.wait(self.convo.ctx.background, timeout=5)
            except Exception:
                pass
        if self.convo:
            await self.convo.aclose()
        logger.info("Call ended.\n" + self.timer.report())
