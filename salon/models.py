"""
models.py — Domain types for the salon voice receptionist.

These are the ONLY shapes that cross the CalendarProvider boundary. Provider
JSON (Cal.com, Google) must never leak upward — the conversation layer and the
Claude tools depend on these dataclasses alone.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional


# ── Errors ────────────────────────────────────────────────────────────────────

class CalendarError(Exception):
    """Base for every provider failure. Callers degrade gracefully, never crash."""


class ProviderUnavailable(CalendarError):
    """Backend unreachable, timed out, or returned 5xx. Retryable."""


class SlotUnavailable(CalendarError):
    """The requested time was taken between offering it and booking it."""


class BookingNotFound(CalendarError):
    """No booking matches the given id/phone."""


# ── Core types ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Service:
    """
    A bookable service. `provider_event_type_id` is the provider's handle for it
    (Cal.com eventTypeId; unused by Google, which computes from free/busy).

    duration/buffer live here so availability math is identical across providers
    even when the provider can't express buffers itself.
    """
    id: str
    name: str
    duration_minutes: int
    buffer_minutes: int = 0
    price: Optional[float] = None
    provider_event_type_id: Optional[str] = None
    aliases: tuple[str, ...] = ()   # what callers actually say: "trim", "cut"

    def matches(self, spoken: str) -> bool:
        """Loose match against what a caller said. Voice input is messy."""
        s = spoken.lower().strip()
        if not s:
            return False
        if s == self.name.lower() or s in self.name.lower() or self.name.lower() in s:
            return True
        return any(a.lower() in s or s in a.lower() for a in self.aliases)


@dataclass(frozen=True)
class Stylist:
    """One stylist = one calendar. Each carries their own provider credentials."""
    id: str
    name: str
    provider: str = "calcom"
    api_key: Optional[str] = None          # per-stylist Cal.com key
    calendar_id: Optional[str] = None      # Google calendar id
    username: Optional[str] = None         # Cal.com username
    timezone: str = "America/Los_Angeles"
    service_ids: tuple[str, ...] = ()      # empty = performs all services


@dataclass(frozen=True)
class Slot:
    """A real, bookable opening. Only ever produced by a provider."""
    start: datetime          # tz-aware, always
    end: datetime
    stylist_id: Optional[str] = None
    stylist_name: Optional[str] = None

    def spoken(self) -> str:
        """How Maya says this slot out loud: 'Thursday at 2:15 PM'."""
        return self.start.strftime("%A at %-I:%M %p")


@dataclass
class BookingRequest:
    service: Service
    start: datetime
    customer_name: str
    customer_phone: str
    stylist: Optional[Stylist] = None
    customer_email: Optional[str] = None
    notes: str = ""
    timezone: str = "America/Los_Angeles"


@dataclass
class Booking:
    """A confirmed appointment, normalized across providers."""
    id: str                       # provider booking uid — what we cancel/reschedule with
    start: datetime
    end: datetime
    service_name: str
    customer_name: str
    customer_phone: str
    status: str = "confirmed"     # confirmed | cancelled | pending
    stylist_name: Optional[str] = None
    customer_email: Optional[str] = None
    provider: str = "calcom"
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    def spoken(self) -> str:
        """'a Haircut on Thursday at 2:15 PM' — for read-back and confirmation."""
        who = f" with {self.stylist_name}" if self.stylist_name else ""
        return f"a {self.service_name}{who} on {self.start.strftime('%A at %-I:%M %p')}"
