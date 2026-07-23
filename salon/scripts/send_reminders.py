"""
send_reminders.py — 24h appointment reminder job.

The scheduler itself is intentionally a stub — wire this to cron, a Railway
scheduled job, or an APScheduler tick. The SEND is real: it pulls bookings
starting within the window from the local index and fires a reminder SMS for each.

    python -m salon.scripts.send_reminders                 # default: next 24h
    python -m salon.scripts.send_reminders --hours 48
    python -m salon.scripts.send_reminders --dry-run       # list, don't send

Idempotency note: this does not yet track "already reminded" — running it twice
double-texts. Before production, add a `reminded_at` column to the booking index
and skip rows already stamped. Flagged, not yet built.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from salon import booking_index, ops
from salon.config import load_all_tenants, load_tenant


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=int, default=24)
    ap.add_argument("--tenant", default="", help="limit to one tenant id")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    await booking_index.init_db()
    rows = await booking_index.due_for_reminder(hours_ahead=args.hours)
    if args.tenant:
        rows = [r for r in rows if r.get("tenant_id") == args.tenant]

    if not rows:
        print(f"No bookings starting in the next {args.hours}h.")
        return 0

    # Resolve each row's tenant config (for salon name + Twilio creds context).
    tenants = {c.tenant_id: c for c in load_all_tenants()}
    default = load_tenant("test_salon")

    sent = 0
    for r in rows:
        cfg = tenants.get(r.get("tenant_id") or "", default)
        who = r.get("customer_phone", "—")
        when = r.get("start_utc", "")
        if args.dry_run:
            print(f"  [dry-run] would remind {who} — {r.get('service_name')} @ {when}")
            continue
        ok = await ops.send_reminder(r, cfg)
        print(f"  {'✓' if ok else '✗'} reminder → {who} ({r.get('service_name')} @ {when})")
        sent += int(ok)

    print(f"\n{'Listed' if args.dry_run else 'Sent'} {len(rows) if args.dry_run else sent} reminder(s).")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
