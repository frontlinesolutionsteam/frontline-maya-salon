"""
llm_stream.py — Claude streaming + tool-use + clause chunking for the hot path.

This is the parallelism rule in code: the moment a transcript is final, we start
streaming Claude, and we flush each clause to TTS as it forms — no
`await full_response()` before speech begins. First audio plays while Claude is
still generating the rest of the sentence.

It drives an existing `Conversation` (reusing its cached prompt, tool defs, and
message history) but streams instead of blocking. Tool calls are threaded
through: text before/after a tool call streams to TTS on the same utterance.

Callbacks:
  on_first_token()   fired once, when Claude's first text token arrives (timing)
  on_clause(text)    fired per clause boundary — wire to tts.send_text(flush=True)
"""

from __future__ import annotations

import logging
from typing import Awaitable, Callable

from salon.config import LLM_MODEL_HOTPATH
from salon.conversation import MAX_TOKENS, MAX_TOOL_ITERATIONS
from salon.tools import TOOL_DEFINITIONS, dispatch_tool

logger = logging.getLogger(__name__)

# Clause boundaries where it's natural to flush audio. We break on sentence
# enders always, and on soft punctuation once enough text has built up, so TTS
# gets speakable chunks without waiting for a full sentence.
_HARD_BREAKS = ".!?…"
_SOFT_BREAKS = ",;:—"
_MIN_SOFT_CHARS = 24     # don't flush a 3-word fragment on the first comma
_MAX_CLAUSE_CHARS = 180  # force a flush if a clause runs long with no punctuation


class _ClauseChunker:
    """Accumulates streamed text and yields speakable clauses at boundaries."""

    def __init__(self):
        self._buf = ""

    def feed(self, text: str) -> list[str]:
        self._buf += text
        out: list[str] = []
        while True:
            idx = self._boundary()
            if idx is None:
                break
            clause = self._buf[: idx + 1].strip()
            self._buf = self._buf[idx + 1:]
            if clause:
                out.append(clause)
        return out

    def _boundary(self) -> int | None:
        for i, ch in enumerate(self._buf):
            if ch in _HARD_BREAKS:
                # Avoid splitting decimals like "$45.00" — need a following space/EOL.
                nxt = self._buf[i + 1] if i + 1 < len(self._buf) else " "
                if not nxt.isdigit():
                    return i
            elif ch in _SOFT_BREAKS and i + 1 >= _MIN_SOFT_CHARS:
                # Don't split a time at the colon ("3:45") or a number at a
                # comma ("1,500") — a digit on both sides means it's one token.
                prev = self._buf[i - 1] if i > 0 else " "
                nxt = self._buf[i + 1] if i + 1 < len(self._buf) else " "
                if ch in ":," and prev.isdigit() and nxt.isdigit():
                    continue
                return i
        if len(self._buf) >= _MAX_CLAUSE_CHARS:
            # No punctuation for a long stretch — break at the last space.
            sp = self._buf.rfind(" ", 0, _MAX_CLAUSE_CHARS)
            if sp > 0:
                return sp
        return None

    def flush(self) -> str:
        rest, self._buf = self._buf.strip(), ""
        return rest


async def stream_turn(
    convo,
    transcript: str,
    *,
    on_first_token: Callable[[], None],
    on_clause: Callable[[str], Awaitable[None]],
    should_abort: Callable[[], bool] = lambda: False,
) -> str:
    """
    Run one caller turn through Claude, streaming clauses to `on_clause` as they
    form. Returns Maya's full spoken text. `should_abort` is polled so a barge-in
    can stop generation mid-stream.
    """
    convo.messages.append({"role": "user", "content": transcript})
    spoken_parts: list[str] = []

    for _ in range(MAX_TOOL_ITERATIONS):
        chunker = _ClauseChunker()
        first_token_seen = False

        async with convo._client.messages.stream(
            model=LLM_MODEL_HOTPATH,
            max_tokens=MAX_TOKENS,
            system=convo._system(),
            tools=TOOL_DEFINITIONS,
            messages=convo.messages,
        ) as stream:
            async for event in stream:
                if should_abort():
                    logger.info("LLM stream aborted (barge-in)")
                    await stream.close()
                    return " ".join(spoken_parts)

                if event.type == "content_block_delta" and event.delta.type == "text_delta":
                    if not first_token_seen:
                        first_token_seen = True
                        on_first_token()
                    for clause in chunker.feed(event.delta.text):
                        spoken_parts.append(clause)
                        await on_clause(clause)

            final = await stream.get_final_message()

        # Flush any trailing text (e.g. a sentence with no terminal punctuation).
        tail = chunker.flush()
        if tail:
            spoken_parts.append(tail)
            await on_clause(tail)

        convo.messages.append({"role": "assistant", "content": final.content})
        convo._log_usage(final, 0.0)

        if final.stop_reason != "tool_use":
            return " ".join(spoken_parts).strip()

        # Run tool calls, append results, loop to let Claude speak the outcome.
        tool_results = []
        for block in final.content:
            if block.type == "tool_use":
                result = await dispatch_tool(block.name, block.input, convo.ctx)
                logger.info(f"Tool | {block.name} -> {result[:90]}")
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": result,
                })
        convo.messages.append({"role": "user", "content": tool_results})

    logger.warning("stream_turn hit max tool iterations")
    return " ".join(spoken_parts).strip() or "Let me get someone to help you with that."
