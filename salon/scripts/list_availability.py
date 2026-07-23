"""
list_availability.py — Stage 1 verification.

Proves the calendar backend returns REAL slots from the live provider, and
exercises each of the five tools through the same path Claude will use.

    python -m salon.scripts.list_availability
    python -m salon.scripts.list_availability --tenant test_salon --service haircut --days 5
    python -m salon.scripts.list_availability --book       # actually creates + cancels a booking

Without --book it is strictly read-only.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from salon import booking_index
from salon.config import build_provider, load_tenant
from salon.tools import ToolContext, dispatch_tool


def _hr(title: str) -> None:
    print(f"\n{'─' * 68}\n{title}\n{'─' * 68}")


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tenant", default="test_salon")
    ap.add_argument("--service", default="haircut")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--phone", default="4155550137")
    ap.add_argument("--book", action="store_true",
                    help="Create a real booking, look it up, then cancel it.")
    args = ap.parse_args()

    cfg = load_tenant(args.tenant)
    if not cfg:
        print(f"✗ No tenant config: salon/tenants/{args.tenant}.json")
        return 1

    await booking_index.init_db()

    print(f"Salon:    {cfg.salon_name}  ({cfg.timezone})")
    print(f"Provider: {cfg.provider_name}")
    print(f"Services: {', '.join(f'{s.name} [{s.duration_minutes}min]' for s in cfg.services)}")
    print(f"Stylists: {', '.join(s.name for s in cfg.stylists) or '(none)'}")

    service = cfg.find_service(args.service)
    if not service:
        print(f"✗ Unknown service '{args.service}'")
        return 1
    stylist = cfg.single_stylist

    # ── 1. Raw provider call ──────────────────────────────────────────────────
    _hr(f"1. RAW PROVIDER — real slots for '{service.name}', next {args.days} days")
    now = datetime.now(ZoneInfo(cfg.timezone))
    provider = build_provider(cfg, stylist)
    try:
        slots = await provider.get_availability(
            service=service, start=now, end=now + timedelta(days=args.days),
            stylist=stylist, timezone_name=cfg.timezone,
        )
    finally:
        await provider.close()

    if not slots:
        print("⚠️  No slots returned. Check the Cal.com event type's schedule.")
    else:
        print(f"{len(slots)} open slots. First 8:")
        for s in slots[:8]:
            print(f"   {s.spoken():<28} {s.start.isoformat()}")

    # ── 2. Through the tool layer ─────────────────────────────────────────────
    _hr("2. TOOL LAYER — check_availability (what Claude actually sees)")
    ctx = ToolContext(config=cfg, caller_phone=args.phone, call_sid="verify-script")
    print(await dispatch_tool("check_availability", {"service": args.service}, ctx))

    _hr("3. TOOL LAYER — natural-language date handling")
    for phrase in ("tomorrow", "next week", "thursday"):
        ctx2 = ToolContext(config=cfg, caller_phone=args.phone)
        result = await dispatch_tool(
            "check_availability", {"service": args.service, "preferred_date": phrase}, ctx2
        )
        first = next((ln for ln in result.splitlines() if "start_time=" in ln), "(none)")
        print(f"   '{phrase}':  {first}")

    _hr("4. GUARDRAIL — booking a time that was never offered must be refused")
    bad = await dispatch_tool(
        "book_appointment",
        {"service": args.service, "start_time": "2026-12-25T10:00:00-08:00",
         "customer_name": "Hallucination Test"},
        ctx,
    )
    print(f"   {bad}")
    assert "not one of the offered" in bad, "GUARDRAIL FAILED — invented time was accepted!"
    print("   ✓ refused as expected")

    # ── 5. Full write path (opt-in) ───────────────────────────────────────────
    if args.book:
        if not ctx.offered_slots:
            print("\n✗ No offered slots to book — aborting write test.")
            return 1
        chosen = sorted(ctx.offered_slots)[0]

        _hr(f"5. WRITE PATH — booking {chosen}")
        print(await dispatch_tool(
            "book_appointment",
            {"service": args.service, "start_time": chosen, "customer_name": "Stage One Test"},
            ctx,
        ))
        if not ctx.booking:
            print("✗ Booking failed — stopping before cleanup.")
            return 1
        booking_id = ctx.booking.id

        _hr("6. LOOKUP BY PHONE — the local-index path")
        print(await dispatch_tool("lookup_appointment", {}, ctx))

        _hr("7. CLEANUP — cancelling the test booking")
        print(await dispatch_tool(
            "cancel_appointment",
            {"appointment_id": booking_id, "reason": "Stage 1 verification"},
            ctx,
        ))
    else:
        print("\n(Skipped write path. Re-run with --book to create + cancel a real booking.)")

    print("\n✓ Stage 1 verification complete.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
