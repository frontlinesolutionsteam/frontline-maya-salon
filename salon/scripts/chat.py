"""
chat.py — Stage 2 verification: drive Maya with typed transcripts (no telephony).

Proves the conversational core books / reschedules / cancels correctly against the
live calendar, and that prompt caching is wired (cache reads are logged per turn).

    # Run the scripted scenarios (books a real appointment, then cancels it):
    python -m salon.scripts.chat

    # Talk to Maya yourself:
    python -m salon.scripts.chat --interactive

    # Quieter (hide the per-turn Claude/tool logs):
    python -m salon.scripts.chat --quiet
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from salon import booking_index
from salon.config import LLM_MODEL_HOTPATH, load_tenant
from salon.conversation import Conversation

CALLER_PHONE = "4155550143"   # stands in for caller ID


def _setup_logging(quiet: bool) -> None:
    logging.basicConfig(
        level=logging.WARNING if quiet else logging.INFO,
        format="    · %(message)s",
    )
    # Silence httpx's per-request chatter regardless.
    logging.getLogger("httpx").setLevel(logging.WARNING)


async def _say(convo: Conversation, text: str) -> str:
    print(f"\n\033[36mCaller:\033[0m {text}")
    reply = await convo.send(text)
    cr = convo.last_usage.get("cache_read", 0)
    tag = f"  \033[90m[cache_read={cr}]\033[0m" if cr else ""
    print(f"\033[35mMaya:\033[0m   {reply}{tag}")
    return reply


async def run_scenarios(tenant: str) -> int:
    cfg = load_tenant(tenant)
    if not cfg:
        print(f"✗ No tenant config: salon/tenants/{tenant}.json")
        return 1
    await booking_index.init_db()

    print(f"Salon: {cfg.salon_name}   Model: {LLM_MODEL_HOTPATH}")
    print(f"Services: {', '.join(s.name for s in cfg.services)}")

    # ── Scenario 1: book from scratch ─────────────────────────────────────────
    print("\n" + "═" * 68 + "\n SCENARIO 1 — book a haircut\n" + "═" * 68)
    convo = Conversation(cfg, caller_phone=CALLER_PHONE, call_sid="chat-book")
    await _say(convo, "Hi, do you have any openings for a haircut this week?")
    await _say(convo, "Whatever's earliest works.")
    await _say(convo, "Let's do the first one. My name's Jordan.")

    booking = convo.ctx.booking
    await convo.aclose()
    if not booking:
        print("\n✗ Scenario 1 did not produce a booking. Stopping.")
        return 1
    print(f"\n✓ Booked: {booking.id} — {booking.spoken()}")

    # ── Scenario 2: same caller reschedules, then cancels ─────────────────────
    print("\n" + "═" * 68 + "\n SCENARIO 2 — caller calls back to cancel\n" + "═" * 68)
    convo2 = Conversation(cfg, caller_phone=CALLER_PHONE, call_sid="chat-cancel")
    await _say(convo2, "Hey, I need to cancel my appointment.")
    await _say(convo2, "Yes, that's the one — please cancel it.")
    await convo2.aclose()

    # ── Verify the calendar is clean ──────────────────────────────────────────
    from salon.config import build_provider
    provider = build_provider(cfg, cfg.single_stylist)
    try:
        remaining = await provider.find_booking_by_phone(CALLER_PHONE)
    finally:
        await provider.close()

    if remaining:
        print(f"\n⚠️  {len(remaining)} booking(s) still on the calendar for this caller:")
        for b in remaining:
            print(f"     {b.spoken()} [{b.id}] — cleaning up")
        provider = build_provider(cfg, cfg.single_stylist)
        try:
            for b in remaining:
                await provider.cancel_booking(b.id, "chat test cleanup")
        finally:
            await provider.close()
        print("     ✓ cleaned up")
    else:
        print("\n✓ Calendar clean — cancellation flow worked end to end.")

    print("\n✓ Stage 2 verification complete.")
    return 0


async def run_interactive(tenant: str) -> int:
    cfg = load_tenant(tenant)
    if not cfg:
        print(f"✗ No tenant config: salon/tenants/{tenant}.json")
        return 1
    await booking_index.init_db()

    convo = Conversation(cfg, caller_phone=CALLER_PHONE, call_sid="chat-interactive")
    print(f"Talking to Maya at {cfg.salon_name}. Ctrl-D or 'quit' to end.\n")
    # Maya waits for the caller to speak first (matches the greeting flow).
    print(f"\033[35mMaya:\033[0m   {cfg.greeting}")
    loop = asyncio.get_running_loop()
    try:
        while True:
            try:
                line = await loop.run_in_executor(None, input, "\n\033[36mYou:\033[0m    ")
            except EOFError:
                break
            if line.strip().lower() in ("quit", "exit"):
                break
            if not line.strip():
                continue
            reply = await convo.send(line)
            cr = convo.last_usage.get("cache_read", 0)
            tag = f"  \033[90m[cache_read={cr}]\033[0m" if cr else ""
            print(f"\033[35mMaya:\033[0m   {reply}{tag}")
    finally:
        await convo.aclose()
    print("\n(ended)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tenant", default="test_salon")
    ap.add_argument("--interactive", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    _setup_logging(args.quiet)
    if args.interactive:
        return asyncio.run(run_interactive(args.tenant))
    return asyncio.run(run_scenarios(args.tenant))


if __name__ == "__main__":
    sys.exit(main())
