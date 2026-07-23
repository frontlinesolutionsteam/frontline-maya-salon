"""
booking_index.py — Local phone -> booking index (SQLite).

WHY THIS EXISTS: Cal.com's GET /v2/bookings filters by attendeeEmail and
attendeeName, but NOT by phone. Google Calendar has no phone lookup either.
Since a voice caller is identified by caller ID, `lookup_appointment(phone)`
would be impossible against the provider alone.

So we own the index. Every booking we create is written here keyed by phone;
lookup resolves phone -> booking id locally (fast, no network on a near-hot
path), then the provider confirms current status.

Mirrors the aiosqlite pattern already used in maya2.0/execution/order_store.py.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import aiosqlite

logger = logging.getLogger(__name__)

_db_path_env = os.getenv("SALON_DB_PATH", "")
DB_PATH = (
    Path(_db_path_env)
    if _db_path_env
    else Path(__file__).resolve().parent.parent / ".tmp" / "salon.db"
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS bookings (
    booking_id      TEXT PRIMARY KEY,
    provider        TEXT NOT NULL,
    tenant_id       TEXT,
    stylist_id      TEXT,
    stylist_name    TEXT,
    service_id      TEXT,
    service_name    TEXT,
    start_utc       TEXT NOT NULL,
    end_utc         TEXT NOT NULL,
    customer_name   TEXT,
    customer_phone  TEXT NOT NULL,
    customer_email  TEXT,
    status          TEXT NOT NULL DEFAULT 'confirmed',
    source          TEXT NOT NULL DEFAULT 'voice',
    call_sid        TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    raw             TEXT
);
CREATE INDEX IF NOT EXISTS idx_bookings_phone  ON bookings(customer_phone, status);
CREATE INDEX IF NOT EXISTS idx_bookings_start  ON bookings(start_utc);
CREATE INDEX IF NOT EXISTS idx_bookings_tenant ON bookings(tenant_id, start_utc);
"""


def normalize_phone(phone: str) -> str:
    """
    Last 10 digits — the same normalization maya2.0 applies to Twilio's `From`.
    Callers give numbers a dozen ways; the index must not care.
    """
    digits = "".join(c for c in (phone or "") if c.isdigit())
    return digits[-10:] if len(digits) >= 10 else digits


async def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(_SCHEMA)
        await db.commit()
    logger.info(f"Salon booking index ready | {DB_PATH}")


async def record_booking(
    booking,
    *,
    tenant_id: str = "",
    stylist_id: str = "",
    service_id: str = "",
    call_sid: str = "",
    source: str = "voice",
) -> None:
    """Upsert a booking. Called after every create/reschedule."""
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO bookings (
                booking_id, provider, tenant_id, stylist_id, stylist_name,
                service_id, service_name, start_utc, end_utc, customer_name,
                customer_phone, customer_email, status, source, call_sid,
                created_at, updated_at, raw
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(booking_id) DO UPDATE SET
                start_utc=excluded.start_utc,
                end_utc=excluded.end_utc,
                status=excluded.status,
                updated_at=excluded.updated_at,
                raw=excluded.raw
            """,
            (
                booking.id,
                booking.provider,
                tenant_id,
                stylist_id,
                booking.stylist_name,
                service_id,
                booking.service_name,
                booking.start.astimezone(timezone.utc).isoformat(),
                booking.end.astimezone(timezone.utc).isoformat(),
                booking.customer_name,
                normalize_phone(booking.customer_phone),
                booking.customer_email,
                booking.status,
                source,
                call_sid,
                now,
                now,
                json.dumps(booking.raw or {})[:20000],
            ),
        )
        await db.commit()


async def set_status(booking_id: str, status: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE bookings SET status=?, updated_at=? WHERE booking_id=?",
            (status, datetime.now(timezone.utc).isoformat(), booking_id),
        )
        await db.commit()


async def find_ids_by_phone(phone: str, upcoming_only: bool = True) -> list[dict]:
    """
    Booking rows for this caller, soonest first. Returns dicts (not Booking) —
    the provider is what turns these into confirmed, current Bookings.
    """
    p = normalize_phone(phone)
    if not p:
        return []
    sql = "SELECT * FROM bookings WHERE customer_phone=? AND status='confirmed'"
    params: list = [p]
    if upcoming_only:
        sql += " AND start_utc >= ?"
        params.append(datetime.now(timezone.utc).isoformat())
    sql += " ORDER BY start_utc ASC LIMIT 10"

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(sql, params) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_row(booking_id: str) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM bookings WHERE booking_id=?", (booking_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def due_for_reminder(hours_ahead: int = 24) -> list[dict]:
    """Confirmed bookings starting within the window — feeds the Stage 4 reminder job."""
    from datetime import timedelta

    now = datetime.now(timezone.utc)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT * FROM bookings
               WHERE status='confirmed' AND start_utc BETWEEN ? AND ?
               ORDER BY start_utc ASC""",
            (now.isoformat(), (now + timedelta(hours=hours_ahead)).isoformat()),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]
