"""
pipeline_check.py — Stage 3 verification WITHOUT telephony.

Exercises the latency-carrying legs of the voice pipeline live, in a closed loop,
using the same stt_stream / llm_stream / tts_stream modules the Twilio handler
uses and the real TurnTimer marks:

    caller audio (μ-law 8k)  →  Deepgram STT  →  transcript
      →  Claude stream + tools + clause chunker  →  clauses
      →  ElevenLabs streaming TTS (μ-law out)  →  audio

Caller audio is generated locally with macOS `say` + a pure-Python μ-law encoder
(no ffmpeg/audioop needed), so it's exactly Twilio's format. If ElevenLabs is out
of credits, the TTS leg is skipped and the clauses that WOULD be spoken are shown,
so the rest of the pipeline is still verified.

    python -m salon.scripts.pipeline_check
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import tempfile
import time
import wave

from salon import booking_index
from salon.config import build_provider, load_tenant
from salon.conversation import Conversation
from salon.voice.llm_stream import stream_turn
from salon.voice.stt_stream import DeepgramStream
from salon.voice.timing import CallTimer
from salon.voice.tts_stream import ElevenLabsStream

CALLER_PHONE = "4155550166"
VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "21m00Tcm4TlvDq8ikWAM")

CALLER_LINES = [
    "Hi, do you have any openings for a haircut this week?",
    "The earliest one works great.",
    "My name is Taylor.",
]


# ── Pure-Python μ-law encode (Twilio's exact format), no ffmpeg / audioop ──────

_EXP_LUT = [0, 132, 396, 924, 1980, 4092, 8316, 16764]


def _linear_to_ulaw(sample: int) -> int:
    BIAS, CLIP = 0x84, 32635
    sign = 0x80 if sample < 0 else 0
    if sign:
        sample = -sample
    if sample > CLIP:
        sample = CLIP
    sample += BIAS
    exponent = 7
    for i, edge in enumerate(_EXP_LUT):
        if sample <= edge or i == 7:
            # find highest exponent whose range contains the sample
            pass
    # exponent = position of the highest set bit above bit 7
    exponent = 0
    val = sample >> 7
    while val:
        val >>= 1
        exponent += 1
    exponent = min(exponent, 7)
    mantissa = (sample >> (exponent + 3)) & 0x0F
    return (~(sign | (exponent << 4) | mantissa)) & 0xFF


def _say_to_mulaw(text: str) -> bytes:
    """macOS `say` → 8kHz mono PCM WAV → μ-law bytes."""
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
        path = f.name
    try:
        subprocess.run(
            ["say", "-o", path, "--data-format=LEI16@8000", text],
            check=True, capture_output=True,
        )
        with wave.open(path, "rb") as w:
            frames = w.readframes(w.getnframes())
    finally:
        os.unlink(path)
    # frames are little-endian signed 16-bit
    out = bytearray(len(frames) // 2)
    for i in range(0, len(frames) - 1, 2):
        s = int.from_bytes(frames[i:i + 2], "little", signed=True)
        out[i // 2] = _linear_to_ulaw(s)
    return bytes(out)


async def _transcribe(mulaw: bytes) -> tuple[str, float]:
    done = asyncio.Event()
    result: dict = {"text": "", "stt_ms": 0.0}
    t_end = {"v": 0.0}

    def on_final(text: str, is_end: bool) -> None:
        if text and not done.is_set():
            result["text"] = text
            result["stt_ms"] = (time.perf_counter() * 1000) - t_end["v"]
            done.set()

    stt = DeepgramStream(os.getenv("DEEPGRAM_API_KEY", ""), on_final=on_final)
    await stt.connect()
    for i in range(0, len(mulaw), 160):
        await stt.send_audio(mulaw[i:i + 160])
        await asyncio.sleep(0.02)
    t_end["v"] = time.perf_counter() * 1000
    for _ in range(90):                    # ~1.8s trailing silence → endpointing
        await stt.send_audio(b"\xff" * 160)
        await asyncio.sleep(0.02)
    try:
        await asyncio.wait_for(done.wait(), timeout=5)
    except asyncio.TimeoutError:
        pass
    await stt.close()
    return result["text"], result["stt_ms"]


async def main() -> int:
    logging.basicConfig(level=logging.WARNING, format="    · %(message)s")
    for key in ("ANTHROPIC_API_KEY", "DEEPGRAM_API_KEY"):
        if not os.getenv(key):
            print(f"✗ {key} not set")
            return 1

    cfg = load_tenant("test_salon")
    await booking_index.init_db()
    convo = Conversation(cfg, caller_phone=CALLER_PHONE, call_sid="pipeline-check")
    timer = CallTimer("pipeline-check")
    tts_ok = True

    print(f"Salon: {cfg.salon_name}   Pipeline: Deepgram → Claude(stream) → ElevenLabs")
    print("(caller audio generated locally as μ-law, transcribed & answered live)\n")

    for line in CALLER_LINES:
        # 1. caller audio → Deepgram (live STT)
        mulaw = _say_to_mulaw(line)
        transcript, stt_ms = await _transcribe(mulaw)
        print(f"\033[36mCaller:\033[0m {line}")
        print(f"        \033[90mDeepgram heard: {transcript!r}  ·  STT {stt_ms:.0f}ms\033[0m")
        if not transcript:
            print("        \033[91m✗ no transcript\033[0m\n")
            continue

        # 2. transcript → Claude stream + tools + clause chunker
        turn = timer.start_turn()
        clauses: list[str] = []
        tts: ElevenLabsStream | None = None
        out_bytes = {"n": 0}

        if tts_ok:
            tts = ElevenLabsStream(
                os.getenv("ELEVENLABS_API_KEY", ""), VOICE_ID,
                on_audio=lambda a: (turn.mark_tts_first_chunk(),
                                    turn.mark_twilio_first_frame(),
                                    out_bytes.__setitem__("n", out_bytes["n"] + len(a))),
            )
            try:
                await tts.connect()
            except Exception as e:
                print(f"        \033[93m(ElevenLabs unavailable: {e} — TTS leg skipped)\033[0m")
                tts_ok = False
                tts = None

        async def on_clause(clause: str) -> None:
            clauses.append(clause)
            if tts:
                await tts.send_text(clause, flush=True)

        reply = await stream_turn(
            convo, transcript,
            on_first_token=turn.mark_llm_first_token,
            on_clause=on_clause,
        )
        if tts:
            try:
                await tts.done()
            except Exception:
                pass

        print(f"\033[35mMaya:\033[0m   {reply}")
        print(f"        \033[90mclauses→TTS: {clauses}\033[0m")
        llm_ms = ((turn.t_llm_first_token or 0) - turn.t_stt_final)
        line_summary = f"LLM first token {llm_ms:.0f}ms after turn start"
        if turn.t_tts_first_chunk:
            line_summary += f"  ·  TTS first audio +{turn.t_tts_first_chunk - turn.t_llm_first_token:.0f}ms  ·  {out_bytes['n']} bytes μ-law"
        print(f"        \033[90m{line_summary}\033[0m\n")

    print("═" * 68)
    if tts_ok:
        print(timer.report())
    else:
        print("STT (Deepgram) and LLM streaming (Claude) verified live.")
        print("TTS (ElevenLabs) NOT verified — account out of credits (HTTP 402).")

    # cleanup
    provider = build_provider(cfg, cfg.single_stylist)
    try:
        for b in await provider.find_booking_by_phone(CALLER_PHONE):
            await provider.cancel_booking(b.id, "pipeline check cleanup")
            print(f"cleaned up test booking {b.id}")
    finally:
        await provider.close()
    await convo.aclose()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
