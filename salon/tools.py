"""
tools.py — The five Claude tools, backed by CalendarProvider.

Two rules shape everything here:

1. Claude never invents a time. `check_availability` is the only source of
   offerable slots, and `book_appointment` re-validates against the provider.
2. Tool results are SHORT and speech-shaped. They land back in Claude's context
   on a hot path, so every token costs first-token latency on the next turn.
   We return "Thursday at 2:15 PM", not an ISO timestamp Claude has to narrate.

Tool definitions are static and go in the CACHED prompt prefix (Stage 2).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from salon.config import SalonConfig, build_provider
from salon.models import (
    Booking,
    BookingRequest,
    BookingNotFound,
    CalendarError,
    ProviderUnavailable,
    Slot,
    SlotUnavailable,
)

logger = logging.getLogger(__name__)

# Maya offers 2-3 concrete options — never an open-ended "when works for you?".
MAX_OFFERED_SLOTS = 3
DEFAULT_SEARCH_DAYS = 7
MAX_SEARCH_DAYS = 30


# ── Tool definitions (sent to Claude; cached) ─────────────────────────────────

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "check_availability",
        "description": (
            "Get real open appointment times. You MUST call this before offering any "
            "time to the caller — never guess or invent availability. Returns 2-3 "
            "concrete options to offer."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "service": {
                    "type": "string",
                    "description": "Service the caller wants, e.g. 'haircut', 'bang trim'.",
                },
                "stylist": {
                    "type": "string",
                    "description": "Requested stylist name, if the caller named one.",
                },
                "preferred_date": {
                    "type": "string",
                    "description": (
                        "Natural language date from the caller: 'tomorrow', 'thursday', "
                        "'next week', '2026-07-25'. Omit for soonest available."
                    ),
                },
                "time_of_day": {
                    "type": "string",
                    "enum": ["morning", "afternoon", "evening", "any"],
                    "description": "Caller's stated time preference.",
                },
            },
            "required": ["service"],
        },
    },
    {
        "name": "book_appointment",
        "description": (
            "Book the appointment. Call this only after the caller has confirmed the "
            "service, time, and their name. start_time must be exactly one of the times "
            "returned by check_availability."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "service": {"type": "string"},
                "stylist": {"type": "string"},
                "start_time": {
                    "type": "string",
                    "description": "ISO 8601 start time exactly as returned by check_availability.",
                },
                "customer_name": {"type": "string"},
                "notes": {"type": "string", "description": "Any special request."},
            },
            "required": ["service", "start_time", "customer_name"],
        },
    },
    {
        "name": "lookup_appointment",
        "description": (
            "Find the caller's existing appointments by their phone number. Call this "
            "first for any reschedule or cancellation request. The caller's phone is "
            "known from caller ID — never ask for it."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "cancel_appointment",
        "description": "Cancel an existing appointment and free the slot. Confirm with the caller first.",
        "input_schema": {
            "type": "object",
            "properties": {
                "appointment_id": {
                    "type": "string",
                    "description": "id from lookup_appointment.",
                },
                "reason": {"type": "string"},
            },
            "required": ["appointment_id"],
        },
    },
    {
        "name": "reschedule_appointment",
        "description": (
            "Move an existing appointment to a new time. Call check_availability first "
            "so the new time is real."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "appointment_id": {"type": "string"},
                "new_start_time": {
                    "type": "string",
                    "description": "ISO 8601, exactly as returned by check_availability.",
                },
            },
            "required": ["appointment_id", "new_start_time"],
        },
    },
]


# ── Dispatch ──────────────────────────────────────────────────────────────────

class ToolContext:
    """
    Per-call state the tools need but Claude shouldn't have to carry: who the
    caller is, which salon, and the slots we most recently offered.

    `offered_slots` is the anti-hallucination guard — book_appointment will only
    accept a start_time we actually offered this call.
    """

    def __init__(self, config: SalonConfig, caller_phone: str, call_sid: str = ""):
        self.config = config
        self.caller_phone = caller_phone
        self.call_sid = call_sid
        self.offered_slots: dict[str, Slot] = {}   # iso -> Slot
        self.last_lookup: dict[str, Booking] = {}  # id -> Booking
        self.booking: Optional[Booking] = None     # set on success
        self.background: list = []                  # fire-and-forget notify tasks
        self.did_book: bool = False                 # any booking action this call?

    def now(self) -> datetime:
        return datetime.now(ZoneInfo(self.config.timezone))


async def dispatch_tool(name: str, args: dict, ctx: ToolContext) -> str:
    """
    Run one tool call and return a short string for Claude's tool_result.

    Never raises: every failure becomes a spoken-language instruction telling
    Maya how to degrade. A tool that throws would kill the call (Directive #3).
    """
    try:
        if name == "check_availability":
            return await _check_availability(args, ctx)
        if name == "book_appointment":
            return await _book_appointment(args, ctx)
        if name == "lookup_appointment":
            return await _lookup_appointment(args, ctx)
        if name == "cancel_appointment":
            return await _cancel_appointment(args, ctx)
        if name == "reschedule_appointment":
            return await _reschedule_appointment(args, ctx)
        return f"Unknown tool '{name}'."
    except ProviderUnavailable as e:
        logger.error(f"Provider down | tool={name} | {e}")
        return (
            "ERROR: the booking system is not responding. Apologize briefly, offer to "
            "take their name and number so the stylist can call them right back."
        )
    except CalendarError as e:
        logger.warning(f"Calendar error | tool={name} | {e}")
        return f"ERROR: {e}. Apologize briefly and offer a callback."
    except Exception as e:
        logger.exception(f"Tool crashed | tool={name}")
        return (
            "ERROR: something went wrong on our end. Apologize briefly and offer to "
            "take their name and number for a callback."
        )


# ── Tool implementations ──────────────────────────────────────────────────────

async def _check_availability(args: dict, ctx: ToolContext) -> str:
    cfg = ctx.config
    service = cfg.find_service(args.get("service", ""))
    if not service:
        names = ", ".join(s.name for s in cfg.services)
        return f"We don't offer that. Services available: {names}. Ask which one they want."

    stylist = cfg.find_stylist(args.get("stylist", "")) or cfg.single_stylist
    if args.get("stylist") and not cfg.find_stylist(args["stylist"]):
        available = ", ".join(s.name for s in cfg.stylists_for(service))
        return f"No stylist by that name. Available: {available}. Ask who they'd like."

    start, end = _resolve_date_range(args.get("preferred_date", ""), ctx)

    provider = build_provider(cfg, stylist)
    try:
        slots = await provider.get_availability(
            service=service, start=start, end=end,
            stylist=stylist, timezone_name=cfg.timezone,
        )
    finally:
        await provider.close()

    slots = _filter_time_of_day(slots, args.get("time_of_day", "any"))
    if not slots:
        return (
            f"No {service.name} openings in that range. Offer to check a different day, "
            f"or take their name and number for a callback."
        )

    # Spread the offers out — three consecutive 15-min slots is a useless choice.
    offered = _spread(slots, MAX_OFFERED_SLOTS)
    ctx.offered_slots = {s.start.isoformat(): s for s in offered}

    lines = [f"{s.spoken()} [start_time={s.start.isoformat()}]" for s in offered]
    who = f" with {stylist.name}" if stylist else ""
    return (
        f"Real openings for {service.name}{who} ({service.duration_minutes} min):\n"
        + "\n".join(lines)
        + "\nOffer these times conversationally. Use the exact start_time when booking."
    )


async def _book_appointment(args: dict, ctx: ToolContext) -> str:
    cfg = ctx.config
    service = cfg.find_service(args.get("service", ""))
    if not service:
        return "Unknown service — ask the caller to clarify what they're coming in for."

    start_raw = args.get("start_time", "")
    slot = ctx.offered_slots.get(start_raw)
    if not slot:
        # Claude produced a time we never offered. Do not book it.
        return (
            "That time was not one of the offered options. Call check_availability "
            "again and offer only the times it returns."
        )

    stylist = cfg.find_stylist(args.get("stylist", "")) or cfg.single_stylist
    name = (args.get("customer_name") or "").strip()
    if not name:
        return "Missing the caller's name — ask for it, then book."

    provider = build_provider(cfg, stylist)
    try:
        booking = await provider.create_booking(
            BookingRequest(
                service=service,
                start=slot.start,
                customer_name=name,
                customer_phone=ctx.caller_phone,
                stylist=stylist,
                notes=args.get("notes", ""),
                timezone=cfg.timezone,
            )
        )
    except SlotUnavailable:
        return (
            "That slot was just taken. Apologize briefly, call check_availability "
            "again, and offer the next options."
        )
    finally:
        await provider.close()

    ctx.booking = booking
    ctx.did_book = True
    logger.info(f"Booked | {booking.id} | {name} | {booking.start.isoformat()}")

    # Fire-and-forget confirmations — never block Maya's verbal confirmation.
    from salon import ops
    ops.notify_booking(booking, cfg, "booked", tasks=ctx.background)

    return (
        f"BOOKED. Confirmation id {booking.id}. {booking.spoken()}. "
        f"Tell the caller it's confirmed and that a text confirmation is on the way."
    )


async def _lookup_appointment(args: dict, ctx: ToolContext) -> str:
    provider = build_provider(ctx.config, ctx.config.single_stylist)
    try:
        bookings = await provider.find_booking_by_phone(ctx.caller_phone)
    finally:
        await provider.close()

    if not bookings:
        return (
            "No upcoming appointment found for this number. Ask if they booked under "
            "a different number, or offer to book a new appointment."
        )

    ctx.last_lookup = {b.id: b for b in bookings}
    if len(bookings) == 1:
        b = bookings[0]
        return f"One appointment: {b.spoken()} [appointment_id={b.id}]. Confirm this is the one."

    lines = [f"{b.spoken()} [appointment_id={b.id}]" for b in bookings]
    return "Multiple appointments:\n" + "\n".join(lines) + "\nAsk which one they mean."


async def _cancel_appointment(args: dict, ctx: ToolContext) -> str:
    appt_id = args.get("appointment_id", "")
    if not appt_id:
        return "Missing appointment_id — call lookup_appointment first."

    provider = build_provider(ctx.config, ctx.config.single_stylist)
    try:
        await provider.cancel_booking(appt_id, args.get("reason", ""))
    except BookingNotFound:
        return "That appointment no longer exists — it may already be cancelled. Tell the caller."
    finally:
        await provider.close()

    ctx.did_book = True
    logger.info(f"Cancelled | {appt_id}")

    # Notify off the hot path. Use the looked-up booking if we have it (so the
    # SMS/Slack can name the service and time); otherwise the cancel still stands.
    from salon import ops
    cancelled = ctx.last_lookup.get(appt_id)
    if cancelled:
        cancelled.status = "cancelled"
        ops.notify_booking(cancelled, ctx.config, "cancelled", tasks=ctx.background)

    return "CANCELLED. Confirm to the caller and ask if they'd like to rebook."


async def _reschedule_appointment(args: dict, ctx: ToolContext) -> str:
    appt_id = args.get("appointment_id", "")
    new_start = args.get("new_start_time", "")
    if not appt_id:
        return "Missing appointment_id — call lookup_appointment first."

    slot = ctx.offered_slots.get(new_start)
    if not slot:
        return (
            "That new time was not one of the offered options. Call check_availability "
            "first and offer only real times."
        )

    provider = build_provider(ctx.config, ctx.config.single_stylist)
    try:
        booking = await provider.reschedule_booking(appt_id, slot.start)
    except SlotUnavailable:
        return "That slot was just taken. Call check_availability again and offer new times."
    except BookingNotFound:
        return "That appointment no longer exists. Offer to book a new one."
    finally:
        await provider.close()

    ctx.booking = booking
    ctx.did_book = True
    logger.info(f"Rescheduled | {appt_id} -> {booking.id} | {booking.start.isoformat()}")

    from salon import ops
    ops.notify_booking(booking, ctx.config, "rescheduled", tasks=ctx.background)

    return f"RESCHEDULED to {booking.spoken()}. Confirm the new time to the caller."


# ── Helpers ───────────────────────────────────────────────────────────────────

_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _resolve_date_range(spoken: str, ctx: ToolContext) -> tuple[datetime, datetime]:
    """
    Turn what a caller said into a search window. Deliberately generous — the
    provider decides what's actually open; we only decide where to look.
    """
    now = ctx.now()
    s = (spoken or "").lower().strip()

    if not s or "soon" in s or "asap" in s or "any" in s:
        return now, now + timedelta(days=DEFAULT_SEARCH_DAYS)
    if "today" in s:
        return now, now.replace(hour=23, minute=59)
    if "tomorrow" in s:
        d = now + timedelta(days=1)
        return d.replace(hour=0, minute=1), d.replace(hour=23, minute=59)
    if "next week" in s:
        d = now + timedelta(days=7 - now.weekday())
        return d.replace(hour=0, minute=1), d + timedelta(days=7)
    if "this week" in s:
        return now, now + timedelta(days=max(1, 6 - now.weekday()))

    for i, day in enumerate(_WEEKDAYS):
        if day in s:
            ahead = (i - now.weekday()) % 7 or 7
            d = now + timedelta(days=ahead)
            return d.replace(hour=0, minute=1), d.replace(hour=23, minute=59)

    try:  # explicit ISO date
        d = datetime.fromisoformat(s).replace(tzinfo=ZoneInfo(ctx.config.timezone))
        return d.replace(hour=0, minute=1), d.replace(hour=23, minute=59)
    except ValueError:
        pass

    return now, now + timedelta(days=DEFAULT_SEARCH_DAYS)


def _filter_time_of_day(slots: list[Slot], pref: str) -> list[Slot]:
    if pref not in ("morning", "afternoon", "evening"):
        return slots
    bounds = {"morning": (0, 12), "afternoon": (12, 17), "evening": (17, 24)}[pref]
    filtered = [s for s in slots if bounds[0] <= s.start.hour < bounds[1]]
    # If the preference empties the list, fall back rather than telling the
    # caller there's nothing — Maya can say "nothing that morning, but..."
    return filtered or slots


def _spread(slots: list[Slot], n: int) -> list[Slot]:
    """Pick n options spread across the window, not n adjacent 15-minute slots."""
    if len(slots) <= n:
        return slots
    step = max(1, len(slots) // n)
    picked = [slots[i * step] for i in range(n)]
    return picked[:n]
