"""
ops_check.py — Stage 4 verification: confirmations fire off the hot path.

Books a real appointment through the tool layer (so the exact production path
runs), which fires SMS + email + Slack to the salon's OWN destinations, then
cancels it (firing the cancellation notifications). Also exercises the reminder
send and the timed-out-write reconciliation.

    python -m salon.scripts.ops_check

Caller phone is set to the salon's own team line so the confirmation SMS goes to
you, not a stranger.
"""

from __future__ import annotations

import asyncio
import logging
import sys

from salon import booking_index, ops
from salon.config import build_provider, load_tenant
from salon.tools import ToolContext, dispatch_tool


async def main() -> int:
    logging.basicConfig(level=logging.INFO, format="  · %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    cfg = load_tenant("test_salon")
    await booking_index.init_db()
    # Confirmation SMS goes here — the salon's own team line (test on self).
    caller = "".join(c for c in cfg.owner_phone if c.isdigit())
    print(f"Salon: {cfg.salon_name}")
    print(f"Test destinations → SMS: {caller}  Email: {cfg.owner_email}  Slack: "
          f"{cfg.slack_channel or 'default #orders'}\n")

    ctx = ToolContext(config=cfg, caller_phone=caller, call_sid="ops-check")

    print("─" * 60 + "\n1. BOOK — fires SMS + email + Slack\n" + "─" * 60)
    print(await dispatch_tool("check_availability", {"service": "haircut"}, ctx))
    slot = sorted(ctx.offered_slots)[0]
    print(await dispatch_tool(
        "book_appointment",
        {"service": "haircut", "start_time": slot, "customer_name": "Stage Four Test"},
        ctx,
    ))
    booking_id = ctx.booking.id if ctx.booking else None

    # Let the fire-and-forget notifications land.
    if ctx.background:
        await asyncio.wait(ctx.background, timeout=15)
    print(f"  → {len([t for t in ctx.background])} notify task(s) settled")

    print("\n" + "─" * 60 + "\n2. REMINDER — 24h SMS path\n" + "─" * 60)
    row = await booking_index.get_row(booking_id) if booking_id else None
    if row:
        ok = await ops.send_reminder(row, cfg)
        print(f"  reminder send: {'✓ sent' if ok else '✗ failed/skipped'}")

    print("\n" + "─" * 60 + "\n3. CANCEL — fires cancellation SMS + Slack\n" + "─" * 60)
    # lookup_appointment populates ctx.last_lookup so the cancel can name the appt
    print(await dispatch_tool("lookup_appointment", {}, ctx))
    print(await dispatch_tool("cancel_appointment", {"appointment_id": booking_id}, ctx))
    if ctx.background:
        await asyncio.wait(ctx.background, timeout=15)

    print("\n" + "─" * 60 + "\n4. RECONCILE — timed-out write recovery (unit)\n" + "─" * 60)
    await _test_reconcile(cfg)

    # Cleanup: make sure nothing is left on the calendar.
    provider = build_provider(cfg, cfg.single_stylist)
    try:
        leftover = await provider.find_booking_by_phone(caller)
        for b in leftover:
            await provider.cancel_booking(b.id, "ops check cleanup")
        print(f"\nCleanup: cancelled {len(leftover)} leftover booking(s).")
    finally:
        await provider.close()

    print("\n✓ Stage 4 verification complete. Check your phone / inbox / Slack.")
    return 0


async def _test_reconcile(cfg) -> None:
    """
    Verify the recovery FINDER: create a real booking (the "orphan" that landed
    server-side when the client thought the write failed), then confirm
    _reconcile_orphan locates it by attendee email + start — and that it returns
    None for a non-matching time so it can't false-match. Then clean up.

    (We can't force a real client-side timeout that still lands server-side
    deterministically, so we test the finder — the part that makes recovery work.)
    """
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from salon.calendar.calcom import _placeholder_email
    from salon.models import BookingRequest

    provider = build_provider(cfg, cfg.single_stylist)
    service = cfg.services[0]
    phone = "4155550170"
    now = datetime.now(ZoneInfo(cfg.timezone))
    slots = await provider.get_availability(service, now, now + timedelta(days=5),
                                            stylist=cfg.single_stylist, timezone_name=cfg.timezone)
    if not slots:
        print("  (no slots to test reconciliation — skipped)")
        await provider.close()
        return
    slot = slots[len(slots) // 2]
    try:
        booking = await provider.create_booking(BookingRequest(
            service=service, start=slot.start, customer_name="Reconcile Test",
            customer_phone=phone, stylist=cfg.single_stylist, timezone=cfg.timezone))
        email = _placeholder_email(phone, cfg.booking_email)
        found = await provider._reconcile_orphan(email, slot.start, service.name)
        miss = await provider._reconcile_orphan(email, slot.start + timedelta(days=3), service.name)
        print(f"  {'✓' if found else '✗'} finds the landed booking by email+start")
        print(f"  {'✓' if miss is None else '✗'} returns None for a non-matching time")
        await provider.cancel_booking(booking.id, "reconcile test cleanup")
    except Exception as e:
        print(f"  ✗ reconcile test error: {type(e).__name__}: {e}")
    finally:
        await provider.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
