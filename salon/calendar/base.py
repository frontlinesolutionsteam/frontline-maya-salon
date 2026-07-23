"""
base.py — The CalendarProvider contract.

Everything above this file (Claude tools, conversation, voice pipeline) depends
ONLY on this interface. Onboarding a stylist onto a different backend is a
config change, never a code change.

Invariant: providers are the sole source of truth for availability. No layer
above may compute, guess, or cache-and-invent an open slot.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Optional

from salon.models import Booking, BookingRequest, Service, Slot, Stylist


class CalendarProvider(ABC):
    """
    All methods are async and must fail with a salon.models.CalendarError
    subclass — never a raw httpx/provider exception. The voice layer catches
    CalendarError and degrades to a callback offer; anything else kills the call.
    """

    name: str = "base"

    @abstractmethod
    async def get_availability(
        self,
        service: Service,
        start: datetime,
        end: datetime,
        stylist: Optional[Stylist] = None,
        timezone_name: str = "",
        limit: int = 0,
    ) -> list[Slot]:
        """
        Real open slots between start and end, already accounting for service
        duration and buffers. `limit` caps the result (0 = no cap) — Maya offers
        2-3 options, so we rarely need more.
        """

    @abstractmethod
    async def create_booking(self, request: BookingRequest) -> Booking:
        """Create the appointment. Raises SlotUnavailable if the time just went."""

    @abstractmethod
    async def cancel_booking(self, booking_id: str, reason: str = "") -> bool:
        """Cancel and free the slot. Raises BookingNotFound if it doesn't exist."""

    @abstractmethod
    async def reschedule_booking(
        self, booking_id: str, new_start: datetime, reason: str = ""
    ) -> Booking:
        """Move the appointment. Providers re-check availability themselves."""

    @abstractmethod
    async def find_booking_by_phone(self, phone: str) -> list[Booking]:
        """
        Upcoming bookings for this caller, soonest first.

        NOTE: no major calendar backend indexes by phone number, so
        implementations resolve phone -> booking id via our local booking index
        and then confirm current state with the provider. See booking_index.py.
        """

    async def close(self) -> None:
        """Release connection pools. Safe to call twice."""
        return None
