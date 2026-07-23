"""
acuity.py — Acuity Scheduling provider. STUB — deliberately not implemented.

Some stylists already run on Acuity and we may integrate rather than replace.
Per the build plan this is a placeholder only: it exists so the factory has a
registered name and so adding Acuity later touches no calling code.

When building it out: Acuity uses HTTP Basic auth (user id + API key),
/api/v1/availability/times for slots and /api/v1/appointments for booking.
Appointment types map onto Service.provider_event_type_id.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from salon.calendar.base import CalendarProvider
from salon.models import Booking, BookingRequest, ProviderUnavailable, Service, Slot, Stylist

_NOT_BUILT = "Acuity provider is not implemented yet — use calcom or google."


class AcuityProvider(CalendarProvider):
    name = "acuity"

    def __init__(self, *args, **kwargs):
        raise NotImplementedError(_NOT_BUILT)

    async def get_availability(
        self, service: Service, start: datetime, end: datetime,
        stylist: Optional[Stylist] = None, timezone_name: str = "", limit: int = 0,
    ) -> list[Slot]:
        raise ProviderUnavailable(_NOT_BUILT)

    async def create_booking(self, request: BookingRequest) -> Booking:
        raise ProviderUnavailable(_NOT_BUILT)

    async def cancel_booking(self, booking_id: str, reason: str = "") -> bool:
        raise ProviderUnavailable(_NOT_BUILT)

    async def reschedule_booking(
        self, booking_id: str, new_start: datetime, reason: str = ""
    ) -> Booking:
        raise ProviderUnavailable(_NOT_BUILT)

    async def find_booking_by_phone(self, phone: str) -> list[Booking]:
        raise ProviderUnavailable(_NOT_BUILT)
