"""
google.py — Google Calendar CalendarProvider.

For the stylist who just wants their existing personal calendar. Unlike Cal.com,
Google has no concept of a service, a duration, or a buffer — it only knows
busy blocks. So THIS provider computes candidate slots itself: walk the
stylist's working hours, subtract free/busy, keep windows that fit
duration + 2*buffer.

Auth: service account with domain-wide delegation, or a shared calendar the
service account has write access to. Credentials come from
GOOGLE_CALENDAR_CREDENTIALS (path to JSON, or the JSON itself).

STATUS: written against the documented v3 API but NOT yet exercised against a
live Google account — no credentials configured. Cal.com is the verified path.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx

from salon import booking_index
from salon.calendar.base import CalendarProvider
from salon.models import (
    Booking,
    BookingRequest,
    BookingNotFound,
    ProviderUnavailable,
    Service,
    Slot,
    Stylist,
)

logger = logging.getLogger(__name__)

API_BASE = "https://www.googleapis.com/calendar/v3"
SCOPES = ["https://www.googleapis.com/auth/calendar"]

# Default working hours when a stylist config doesn't specify. Overridden per
# stylist via config; Airtable `Stylists.working_hours` feeds this in Stage 4.
DEFAULT_HOURS = {
    "monday":    ("09:00", "18:00"),
    "tuesday":   ("09:00", "18:00"),
    "wednesday": ("09:00", "18:00"),
    "thursday":  ("09:00", "19:00"),
    "friday":    ("09:00", "19:00"),
    "saturday":  ("09:00", "17:00"),
    "sunday":    None,
}

SLOT_GRANULARITY_MINUTES = 15   # offer times on clean :00/:15/:30/:45 boundaries


class GoogleCalendarProvider(CalendarProvider):
    name = "google"

    def __init__(
        self,
        credentials: str = "",
        calendar_id: str = "primary",
        default_timezone: str = "America/Los_Angeles",
        working_hours: Optional[dict] = None,
    ):
        self._raw_credentials = credentials or os.getenv("GOOGLE_CALENDAR_CREDENTIALS", "")
        self._calendar_id = calendar_id or "primary"
        self._tz = default_timezone
        self._working_hours = working_hours or DEFAULT_HOURS
        self._client: Optional[httpx.AsyncClient] = None
        self._creds = None

    # ── Auth ──────────────────────────────────────────────────────────────────

    def _get_credentials(self):
        """
        Lazy — google-auth is a heavy import and Cal.com stylists never need it.
        Refresh is handled by the library; we just ensure a valid token.
        """
        if self._creds is not None:
            return self._creds
        if not self._raw_credentials:
            raise ProviderUnavailable("GOOGLE_CALENDAR_CREDENTIALS not configured")
        try:
            from google.oauth2 import service_account
        except ImportError as e:
            raise ProviderUnavailable(
                "google-auth not installed — add it to requirements.txt"
            ) from e

        try:
            if self._raw_credentials.strip().startswith("{"):
                info = json.loads(self._raw_credentials)
            else:
                with open(self._raw_credentials) as f:
                    info = json.load(f)
            self._creds = service_account.Credentials.from_service_account_info(
                info, scopes=SCOPES
            )
        except Exception as e:
            raise ProviderUnavailable(f"Bad Google credentials: {e}") from e
        return self._creds

    async def _token(self) -> str:
        import asyncio

        creds = self._get_credentials()
        if not creds.valid:
            from google.auth.transport.requests import Request as GoogleRequest

            # Blocking refresh — keep it off the event loop.
            await asyncio.get_running_loop().run_in_executor(
                None, creds.refresh, GoogleRequest()
            )
        return creds.token

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(base_url=API_BASE, timeout=6.0)
        return self._client

    async def _request(
        self, method: str, path: str, *, params: dict | None = None,
        json_body: dict | None = None, timeout: float = 6.0,
    ) -> dict[str, Any]:
        token = await self._token()
        try:
            resp = await self._get_client().request(
                method, path, params=params, json=json_body, timeout=timeout,
                headers={"Authorization": f"Bearer {token}"},
            )
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise ProviderUnavailable(f"Google Calendar unreachable: {e}") from e

        if resp.status_code == 404:
            raise BookingNotFound(f"Google 404 for {method} {path}")
        if resp.status_code >= 400:
            raise ProviderUnavailable(f"Google {resp.status_code}: {resp.text[:200]}")
        return resp.json() if resp.content else {}

    # ── Availability ──────────────────────────────────────────────────────────

    async def get_availability(
        self,
        service: Service,
        start: datetime,
        end: datetime,
        stylist: Optional[Stylist] = None,
        timezone_name: str = "",
        limit: int = 0,
    ) -> list[Slot]:
        tz_name = timezone_name or (stylist.timezone if stylist else self._tz)
        tz = ZoneInfo(tz_name)
        cal_id = (stylist.calendar_id if stylist and stylist.calendar_id else self._calendar_id)

        data = await self._request(
            "POST",
            "/freeBusy",
            json_body={
                "timeMin": start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                "timeMax": end.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                "timeZone": tz_name,
                "items": [{"id": cal_id}],
            },
            timeout=3.0,
        )

        busy_raw = (data.get("calendars", {}).get(cal_id, {}) or {}).get("busy", [])
        busy = []
        for b in busy_raw:
            try:
                busy.append((
                    datetime.fromisoformat(b["start"].replace("Z", "+00:00")),
                    datetime.fromisoformat(b["end"].replace("Z", "+00:00")),
                ))
            except (KeyError, ValueError):
                continue

        block = timedelta(minutes=service.duration_minutes + 2 * service.buffer_minutes)
        step = timedelta(minutes=SLOT_GRANULARITY_MINUTES)
        now = datetime.now(timezone.utc)

        slots: list[Slot] = []
        day = start.astimezone(tz).date()
        last_day = end.astimezone(tz).date()

        while day <= last_day:
            hours = self._working_hours.get(day.strftime("%A").lower())
            if hours:
                open_h, open_m = map(int, hours[0].split(":"))
                close_h, close_m = map(int, hours[1].split(":"))
                cursor = datetime.combine(day, dtime(open_h, open_m), tzinfo=tz)
                day_close = datetime.combine(day, dtime(close_h, close_m), tzinfo=tz)

                while cursor + block <= day_close:
                    s_end = cursor + block
                    if cursor > now and not any(
                        cursor < b_end and s_end > b_start for b_start, b_end in busy
                    ):
                        slots.append(Slot(
                            start=cursor,
                            end=cursor + timedelta(minutes=service.duration_minutes),
                            stylist_id=stylist.id if stylist else None,
                            stylist_name=stylist.name if stylist else None,
                        ))
                    cursor += step
            day += timedelta(days=1)

        slots.sort(key=lambda x: x.start)
        return slots[:limit] if limit else slots

    # ── Booking ───────────────────────────────────────────────────────────────

    async def create_booking(self, request: BookingRequest) -> Booking:
        cal_id = (
            request.stylist.calendar_id
            if request.stylist and request.stylist.calendar_id
            else self._calendar_id
        )
        end = request.start + timedelta(minutes=request.service.duration_minutes)
        body = {
            "summary": f"{request.service.name} — {request.customer_name}",
            "description": (
                f"Booked by phone via Maya.\n"
                f"Phone: {request.customer_phone}\n{request.notes}"
            ).strip(),
            "start": {"dateTime": request.start.isoformat(), "timeZone": request.timezone},
            "end":   {"dateTime": end.isoformat(), "timeZone": request.timezone},
        }
        if request.customer_email:
            body["attendees"] = [{"email": request.customer_email,
                                  "displayName": request.customer_name}]

        data = await self._request("POST", f"/calendars/{cal_id}/events", json_body=body)
        booking = self._to_booking(data, request)

        try:
            await booking_index.record_booking(
                booking,
                stylist_id=request.stylist.id if request.stylist else "",
                service_id=request.service.id,
            )
        except Exception as e:
            logger.error(f"Booking index write failed | {booking.id} | {e}")
        return booking

    async def cancel_booking(self, booking_id: str, reason: str = "") -> bool:
        row = await booking_index.get_row(booking_id)
        cal_id = self._calendar_id
        await self._request("DELETE", f"/calendars/{cal_id}/events/{booking_id}")
        try:
            await booking_index.set_status(booking_id, "cancelled")
        except Exception as e:
            logger.error(f"Index status update failed | {booking_id} | {e}")
        return True

    async def reschedule_booking(
        self, booking_id: str, new_start: datetime, reason: str = ""
    ) -> Booking:
        row = await booking_index.get_row(booking_id)
        if not row:
            raise BookingNotFound(f"No indexed booking {booking_id}")

        duration = datetime.fromisoformat(row["end_utc"]) - datetime.fromisoformat(row["start_utc"])
        new_end = new_start + duration
        cal_id = self._calendar_id

        data = await self._request(
            "PATCH",
            f"/calendars/{cal_id}/events/{booking_id}",
            json_body={
                "start": {"dateTime": new_start.isoformat()},
                "end":   {"dateTime": new_end.isoformat()},
            },
        )
        booking = Booking(
            id=booking_id,
            start=new_start,
            end=new_end,
            service_name=row.get("service_name") or "appointment",
            customer_name=row.get("customer_name") or "",
            customer_phone=row.get("customer_phone") or "",
            stylist_name=row.get("stylist_name"),
            customer_email=row.get("customer_email"),
            provider=self.name,
            raw=data,
        )
        try:
            await booking_index.record_booking(booking)
        except Exception as e:
            logger.error(f"Index reschedule write failed | {booking_id} | {e}")
        return booking

    async def find_booking_by_phone(self, phone: str) -> list[Booking]:
        """Google can't search by phone either — the local index is the lookup."""
        from salon.calendar.calcom import _booking_from_row

        rows = await booking_index.find_ids_by_phone(phone)
        return [_booking_from_row(r, self._tz) for r in rows]

    def _to_booking(self, payload: dict, request: BookingRequest) -> Booking:
        end = request.start + timedelta(minutes=request.service.duration_minutes)
        return Booking(
            id=str(payload.get("id") or ""),
            start=request.start,
            end=end,
            service_name=request.service.name,
            customer_name=request.customer_name,
            customer_phone=request.customer_phone,
            customer_email=request.customer_email,
            stylist_name=request.stylist.name if request.stylist else None,
            provider=self.name,
            raw=payload,
        )

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
