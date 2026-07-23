"""
timing.py — Stage-boundary latency instrumentation.

The half-second (now one-second) budget is only defensible if we can see where
each turn spends its time. Every turn records four marks:

    STT-final  →  LLM-first-token  →  TTS-first-chunk  →  Twilio-first-frame

`TurnTimer` captures one turn; `CallTimer` aggregates a whole call and prints
p50/p95 per stage boundary at the end. All times are perf_counter monotonic ms.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


def _ms() -> float:
    return time.perf_counter() * 1000.0


@dataclass
class TurnTimer:
    """One caller-turn's stage marks. `t_stt_final` is the clock's zero."""
    turn: int
    t_stt_final: float = field(default_factory=_ms)
    t_llm_first_token: float | None = None
    t_tts_first_chunk: float | None = None
    t_twilio_first_frame: float | None = None
    barged_in: bool = False

    def mark_llm_first_token(self) -> None:
        if self.t_llm_first_token is None:
            self.t_llm_first_token = _ms()

    def mark_tts_first_chunk(self) -> None:
        if self.t_tts_first_chunk is None:
            self.t_tts_first_chunk = _ms()

    def mark_twilio_first_frame(self) -> None:
        if self.t_twilio_first_frame is None:
            self.t_twilio_first_frame = _ms()

    @property
    def speech_to_speech_ms(self) -> float | None:
        """End-of-caller-speech → first audio frame at our socket. The headline number."""
        if self.t_twilio_first_frame is None:
            return None
        return self.t_twilio_first_frame - self.t_stt_final

    def summary(self) -> str:
        def seg(a, b):
            return f"{b - a:.0f}ms" if (a is not None and b is not None) else "—"
        s2s = self.speech_to_speech_ms
        return (
            f"turn {self.turn}: "
            f"STT→LLM {seg(self.t_stt_final, self.t_llm_first_token)} | "
            f"LLM→TTS {seg(self.t_llm_first_token, self.t_tts_first_chunk)} | "
            f"TTS→Twilio {seg(self.t_tts_first_chunk, self.t_twilio_first_frame)} | "
            f"TOTAL {f'{s2s:.0f}ms' if s2s is not None else '—'}"
            + ("  [barge-in]" if self.barged_in else "")
        )


class CallTimer:
    def __init__(self, call_sid: str = ""):
        self.call_sid = call_sid
        self.turns: list[TurnTimer] = []

    def start_turn(self) -> TurnTimer:
        t = TurnTimer(turn=len(self.turns) + 1)
        self.turns.append(t)
        return t

    def report(self) -> str:
        s2s = sorted(t.speech_to_speech_ms for t in self.turns
                     if t.speech_to_speech_ms is not None and not t.barged_in)
        if not s2s:
            return f"Call {self.call_sid}: no completed turns to measure."

        def pct(p: float) -> float:
            if len(s2s) == 1:
                return s2s[0]
            k = (len(s2s) - 1) * p
            lo, hi = int(k), min(int(k) + 1, len(s2s) - 1)
            return s2s[lo] + (s2s[hi] - s2s[lo]) * (k - lo)

        lines = [f"Call {self.call_sid} — speech-to-speech over {len(s2s)} turn(s):"]
        lines.append(f"  p50={pct(0.50):.0f}ms  p95={pct(0.95):.0f}ms  "
                     f"min={s2s[0]:.0f}ms  max={s2s[-1]:.0f}ms")
        for t in self.turns:
            lines.append("  " + t.summary())
        return "\n".join(lines)
