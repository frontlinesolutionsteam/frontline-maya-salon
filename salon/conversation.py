"""
conversation.py — Claude tool-use loop for the salon receptionist.

One `Conversation` per call. It owns the message history and drives the agentic
loop: send → (tool_use? run tools, append results, repeat) → end_turn → speech.

PROMPT CACHING is wired here, and it's the piece the old build got wrong:
  - tools render first (position 0), then system, then messages.
  - the cache breakpoint goes on the LAST system block, caching tools+system
    together as one stable prefix.
  - the clock is a SEPARATE trailing system block with NO breakpoint after it, so
    it never invalidates the cached prefix.
  - booking state lives in tool results in `messages`, never re-injected into the
    system prompt — so the prefix is genuinely stable turn to turn.

Cache activity is logged every turn (`cache_read_input_tokens`) so we can see it
working — or see that it isn't. On Haiku 4.5 the minimum cacheable prefix is 4096
tokens; a lean salon prompt falls under that and simply won't cache (no error,
just zero cache reads). That's fine — a tiny prefix is cheap to reprocess — and
the structure starts paying off automatically as the prompt grows or the hot-path
model changes.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Optional

import anthropic

from salon.config import LLM_MODEL_HOTPATH, SalonConfig
from salon.prompt import build_stable_prompt, current_time_block
from salon.tools import TOOL_DEFINITIONS, ToolContext, dispatch_tool

logger = logging.getLogger(__name__)

# Spoken replies are 1-2 sentences — cap tokens low so we never budget for a
# long generation we don't want. Directly protects first-token/total latency.
MAX_TOKENS = int(os.getenv("LLM_MAX_TOKENS_HOTPATH", "200"))

# Safety valve on the tool loop. A booking turn is at most a couple of tool
# calls (check_availability → book); anything beyond this is a malfunction.
MAX_TOOL_ITERATIONS = 6


class Conversation:
    def __init__(self, config: SalonConfig, caller_phone: str, call_sid: str = ""):
        self.config = config
        self.ctx = ToolContext(config=config, caller_phone=caller_phone, call_sid=call_sid)
        self.messages: list[dict[str, Any]] = []
        self._stable_prompt = build_stable_prompt(config)
        # Clock is fixed at call start: constant across the call's turns (so it
        # doesn't churn the cache mid-call) but reflects when the call happened.
        self._time_note = current_time_block(config)
        self._client = anthropic.AsyncAnthropic(api_key=os.getenv("ANTHROPIC_API_KEY", ""))
        self.last_usage: dict[str, int] = {}

    def _system(self) -> list[dict[str, Any]]:
        # Breakpoint on the stable block caches tools+system; the clock trails
        # it uncached. See module docstring.
        return [
            {"type": "text", "text": self._stable_prompt,
             "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": self._time_note},
        ]

    async def send(self, transcript: str) -> str:
        """
        Run one caller utterance through Claude + tools. Returns Maya's spoken
        reply. Never raises — any failure degrades to a spoken apology so the
        call never dies on an exception (Prime Directive #3).
        """
        self.messages.append({"role": "user", "content": transcript})

        try:
            return await self._run_tool_loop()
        except anthropic.APIError as e:
            logger.error(f"Claude API error | call={self.ctx.call_sid} | {type(e).__name__}: {e}")
            return (
                "I'm so sorry, I'm having a little trouble on my end. "
                "Can I take your name and number and have someone call you right back?"
            )
        except Exception:
            logger.exception(f"Conversation crashed | call={self.ctx.call_sid}")
            return (
                "Sorry about that — something went wrong on my end. "
                "Let me take your name and number and we'll call you right back."
            )

    async def _run_tool_loop(self) -> str:
        for _ in range(MAX_TOOL_ITERATIONS):
            t0 = time.monotonic()
            resp = await self._client.messages.create(
                model=LLM_MODEL_HOTPATH,
                max_tokens=MAX_TOKENS,
                system=self._system(),
                tools=TOOL_DEFINITIONS,
                messages=self.messages,
            )
            self._log_usage(resp, time.monotonic() - t0)

            self.messages.append({"role": "assistant", "content": resp.content})

            if resp.stop_reason != "tool_use":
                return _extract_speech(resp.content)

            # Run every tool call this turn, return all results in one user turn
            # (splitting them trains Claude to stop calling tools in parallel).
            tool_results = []
            for block in resp.content:
                if block.type == "tool_use":
                    result = await dispatch_tool(block.name, block.input, self.ctx)
                    logger.info(f"Tool | {block.name}({_short(block.input)}) -> {_short(result)}")
                    tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": result,
                    })
            self.messages.append({"role": "user", "content": tool_results})

        # Ran out of iterations — don't loop forever on the phone.
        logger.warning(f"Tool loop hit max iterations | call={self.ctx.call_sid}")
        return "Let me get someone to help you with that — one moment."

    def _log_usage(self, resp, elapsed: float) -> None:
        u = resp.usage
        self.last_usage = {
            "input": u.input_tokens,
            "output": u.output_tokens,
            "cache_read": getattr(u, "cache_read_input_tokens", 0) or 0,
            "cache_write": getattr(u, "cache_creation_input_tokens", 0) or 0,
        }
        logger.info(
            f"Claude | {elapsed*1000:.0f}ms | in={self.last_usage['input']} "
            f"out={self.last_usage['output']} "
            f"cache_read={self.last_usage['cache_read']} "
            f"cache_write={self.last_usage['cache_write']} | stop={resp.stop_reason}"
        )

    async def aclose(self) -> None:
        # Let fire-and-forget notifications (SMS/email/Slack) finish before we go.
        if self.ctx.background:
            try:
                await asyncio.wait(self.ctx.background, timeout=8)
            except Exception:
                pass
        await self._client.close()


def _extract_speech(content: list) -> str:
    text = "".join(b.text for b in content if getattr(b, "type", None) == "text").strip()
    # Claude occasionally ends a turn with only a tool result and no words. Give
    # the caller *something* rather than dead air.
    return text or "Sorry, could you say that again?"


def _short(obj: Any, n: int = 120) -> str:
    s = str(obj)
    return s if len(s) <= n else s[: n - 1] + "…"
