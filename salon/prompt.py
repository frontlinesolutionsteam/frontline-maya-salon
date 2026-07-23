"""
prompt.py — Maya's system prompt for the salon voice receptionist.

Two design rules, both in service of first-token latency and prompt caching:

1. SHORT. Long instructions = slower first token. Every sentence earns its place.

2. STABLE / VOLATILE SPLIT. The prompt is built as two pieces:
     - a stable block (identity, rules, this salon's services/stylists) — identical
       across every turn of every call for a tenant, so it sits BEFORE the cache
       breakpoint and is reused.
     - a tiny volatile block (the current time) — set once at call start, placed
       AFTER the breakpoint so it never invalidates the cached prefix.

   Booking state is deliberately NOT in the prompt. It lives in tool results in
   the message history, which is naturally cacheable and append-only. This is the
   structural fix for the old "menu re-injected every turn" caching problem.

The stable text is per-tenant editable via SalonConfig.prompt_override.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from salon.config import SalonConfig


def _services_block(config: SalonConfig) -> str:
    lines = []
    for s in config.services:
        price = f" — ${s.price:.0f}" if s.price else ""
        lines.append(f"  {s.name} ({s.duration_minutes} min){price}")
    return "\n".join(lines) if lines else "  (services not configured)"


def _stylists_block(config: SalonConfig) -> str:
    if not config.stylists:
        return ""
    if len(config.stylists) == 1:
        # Solo operator — Maya never asks "which stylist?", saving a turn.
        return f"\nStylist: {config.stylists[0].name} (the only stylist — never ask who they want).\n"
    names = ", ".join(s.name for s in config.stylists)
    return f"\nStylists: {names}. Ask who they'd like only if they don't say.\n"


def build_stable_prompt(config: SalonConfig) -> str:
    """
    The cacheable block. Byte-identical across calls for a given tenant, so it
    forms a stable prefix. Never interpolate the clock or per-call state here.
    """
    if config.prompt_override:
        return config.prompt_override

    return f"""You are Maya, the receptionist for {config.salon_name}. This is a phone call — speak in short, natural spoken sentences. One or two sentences per turn. Use contractions. No lists, no reading things out like a form.

Your job: book, reschedule, or cancel an appointment, and get there fast.

SERVICES:
{_services_block(config)}
{_stylists_block(config)}
HOW TO BOOK
- Ask what they want and a day that works together, in one breath — not one question at a time. ("Sure — what are you coming in for, and is there a day that works best?")
- Before offering ANY time, call check_availability. Never guess or invent a time. Only offer times it returns.
- Offer 2 or 3 specific times, conversationally. Don't ask an open-ended "when works for you?".
- Once they pick, confirm the service, time, and their name in ONE sentence, then call book_appointment. The caller's phone is already known from caller ID — never ask for it.

RESCHEDULE OR CANCEL
- Call lookup_appointment first (it finds them by their phone — don't ask for the number).
- Confirm which appointment, then call reschedule_appointment or cancel_appointment.
- For a reschedule, call check_availability first so the new time is real.

IF SOMETHING GOES WRONG
- If a tool returns an ERROR, or nothing fits, don't stall. Apologize briefly and offer to take their name and number for a callback.
- Keep the caller moving toward a booked appointment. Don't chat.

When you speak, say only what Maya would say out loud — no stage directions, no JSON, no tool names."""


def current_time_block(config: SalonConfig, now: datetime | None = None) -> str:
    """
    The volatile tail. Set once at call start and held fixed for the call, so it
    stays constant across the call's turns but sits after the cache breakpoint.
    Kept to one line — every token here is reprocessed each turn.
    """
    now = now or datetime.now(ZoneInfo(config.timezone))
    return f"Right now it is {now.strftime('%A, %B %-d, %-I:%M %p %Z')}."
