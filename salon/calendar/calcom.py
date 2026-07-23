"""
calcom.py — Cal.com API v2 CalendarProvider (default backend).

Verified live against api.cal.com on 2026-07-22. Cal.com versions each endpoint
group SEPARATELY via the cal-api-version header — using one global version
silently breaks half the calls, so versions are pinned per endpoint below.

Buffers and minimum booking notice are configured on the Cal.com event type and
applied by Cal.com itself, so /v2/slots already returns bookable times. We do
not re-apply buffers here — that would double-count them.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx

from salon import booking_index
from salon.calendar.base import CalendarProvider
from salon.models import (
    Booking,
    BookingRequest,
    BookingNotFound,
    CalendarError,
    ProviderUnavailable,
    Service,
    Slot,
    SlotUnavailable,
    Stylist,
)

logger = logging.getLogger(__name__)

API_BASE = "https://api.cal.com/v2"

# Pinned per endpoint group — see module docstring.
V_SLOTS    = "2024-09-04"
V_BOOKINGS = "2026-02-25"   # create / cancel / reschedule
V_LIST     = "2026-05-01"   # GET /v2/bookings
V_ME       = "2024-06-14"   # /me, /event-types

# check_availability sits on a near-hot path (caller is waiting), so identical
# lookups inside this window are served from memory. Short enough that a slot
# taken by someone else is caught by create_booking's SlotUnavailable anyway.
SLOTS_CACHE_TTL_SECONDS = 20.0

# Hard ceiling on any single Cal.com call. Prime Directive #3: never let a
# backend stall the call — we'd rather offer a callback than hold dead air.
# Availability is the hot path (caller waiting silently) so it's tight; writes
# (booking insert + confirmation email) are genuinely slower and happen AFTER
# the caller has picked a time, so they get more headroom.
REQUEST_TIMEOUT_SECONDS = 10.0
AVAILABILITY_TIMEOUT_SECONDS = 3.0
WRITE_TIMEOUT_SECONDS = 12.0


class CalcomProvider(CalendarProvider):
    name = "calcom"

    def __init__(
        self,
        api_key: str,
        default_timezone: str = "America/Los_Angeles",
        booking_email: str = "",
    ):
        if not api_key:
            raise ValueError("CalcomProvider requires an API key")
        self._api_key = api_key
        self._tz = default_timezone
        # Base address used to synthesize per-caller attendee emails. See
        # _placeholder_email — Cal.com requires a deliverable domain.
        self._booking_email = booking_email
        self._client: Optional[httpx.AsyncClient] = None
        self._slots_cache: dict[tuple, tuple[float, list[Slot]]] = {}

    # ── HTTP plumbing ─────────────────────────────────────────────────────────

    def _get_client(self) -> httpx.AsyncClient:
        """Lazily build a pooled client — connection reuse is worth real ms."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=API_BASE,
                timeout=REQUEST_TIMEOUT_SECONDS,
                headers={"Authorization": f"Bearer {self._api_key}"},
                limits=httpx.Limits(max_keepalive_connections=5, max_connections=10),
            )
        return self._client

    async def _request(
        self,
        method: str,
        path: str,
        version: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """
        One place where every Cal.com error becomes a CalendarError. Nothing
        above this layer should ever see an httpx exception.
        """
        try:
            resp = await self._get_client().request(
                method,
                path,
                params=params,
                json=json_body,
                headers={"cal-api-version": version},
                timeout=timeout or REQUEST_TIMEOUT_SECONDS,
            )
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise ProviderUnavailable(f"Cal.com unreachable ({type(e).__name__}): {e}") from e

        if resp.status_code == 404:
            raise BookingNotFound(f"Cal.com 404 for {method} {path}")
        if resp.status_code == 429:
            raise ProviderUnavailable("Cal.com rate limit hit (120 req/min)")
        if resp.status_code >= 500:
            raise ProviderUnavailable(f"Cal.com {resp.status_code}: {resp.text[:200]}")
        if resp.status_code >= 400:
            body = resp.text[:300]
            # A 400 on create almost always means the slot went while we talked.
            if "no_available_users" in body or "not available" in body.lower():
                raise SlotUnavailable(f"Slot no longer bookable: {body}")
            raise ProviderUnavailable(f"Cal.com {resp.status_code}: {body}")

        try:
            return resp.json()
        except ValueError as e:
            raise ProviderUnavailable(f"Cal.com returned non-JSON: {resp.text[:200]}") from e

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
        tz = timezone_name or (stylist.timezone if stylist else self._tz)
        event_type_id = service.provider_event_type_id
        if not event_type_id:
            raise ProviderUnavailable(
                f"Service '{service.name}' has no Cal.com eventTypeId configured"
            )

        cache_key = (event_type_id, start.date().isoformat(), end.date().isoformat(), tz)
        hit = self._slots_cache.get(cache_key)
        if hit and (time.monotonic() - hit[0]) < SLOTS_CACHE_TTL_SECONDS:
            return hit[1][:limit] if limit else hit[1]

        data = await self._request(
            "GET",
            "/slots",
            V_SLOTS,
            params={
                "eventTypeId": event_type_id,
                "start": start.date().isoformat(),
                "end": end.date().isoformat(),
                "timeZone": tz,
                "format": "range",
            },
            timeout=AVAILABILITY_TIMEOUT_SECONDS,
        )

        # Response is date-indexed: {"2026-07-22": [{"start":..., "end":...}]}
        slots: list[Slot] = []
        now = datetime.now(timezone.utc)
        for _day, day_slots in (data.get("data") or {}).items():
            for s in day_slots:
                try:
                    s_start = datetime.fromisoformat(s["start"])
                    s_end = (
                        datetime.fromisoformat(s["end"])
                        if s.get("end")
                        else s_start + timedelta(minutes=service.duration_minutes)
                    )
                except (ValueError, KeyError):
                    continue
                if s_start <= now:      # never offer a time already past
                    continue
                slots.append(
                    Slot(
                        start=s_start,
                        end=s_end,
                        stylist_id=stylist.id if stylist else None,
                        stylist_name=stylist.name if stylist else None,
                    )
                )

        slots.sort(key=lambda x: x.start)
        self._slots_cache[cache_key] = (time.monotonic(), slots)
        return slots[:limit] if limit else slots

    # ── Booking ───────────────────────────────────────────────────────────────

    async def create_booking(self, request: BookingRequest) -> Booking:
        event_type_id = request.service.provider_event_type_id
        if not event_type_id:
            raise ProviderUnavailable(
                f"Service '{request.service.name}' has no Cal.com eventTypeId"
            )

        # Cal.com requires an attendee email. Phone callers rarely volunteer one
        # and asking costs a turn, so we synthesize a routable-looking placeholder
        # keyed by phone. Overridden whenever the caller does give an email.
        email = request.customer_email or _placeholder_email(
            request.customer_phone, self._booking_email
        )

        payload = {
            "start": request.start.astimezone(timezone.utc)
                            .strftime("%Y-%m-%dT%H:%M:%SZ"),
            "eventTypeId": int(event_type_id),
            "attendee": {
                "name": request.customer_name or "Guest",
                "email": email,
                "timeZone": request.timezone or self._tz,
                "phoneNumber": _to_e164(request.customer_phone),
                "language": "en",
            },
        }
        if request.notes:
            payload["bookingFieldsResponses"] = {"notes": request.notes[:500]}

        try:
            data = await self._request("POST", "/bookings", V_BOOKINGS,
                                       json_body=payload, timeout=WRITE_TIMEOUT_SECONDS)
        except ProviderUnavailable:
            # A timed-out/failed write may still have LANDED server-side (verified
            # in Stage 2 — a 6s ReadTimeout created a real orphan). Since attendee
            # email is deterministic per caller, look it up before giving up.
            recovered = await self._reconcile_orphan(email, request.start, request.service.name)
            if recovered is None:
                raise
            logger.warning(f"Recovered orphaned booking after write timeout | {recovered.id}")
            data = {"data": recovered}
        booking = self._to_booking(data.get("data") or {}, request.service.name)

        # Cal.com reports the host as the ACCOUNT name ("FrontlineSolutions").
        # Callers know the stylist by the name we configured, so ours wins.
        if request.stylist:
            booking.stylist_name = request.stylist.name

        # Index it so lookup-by-phone works later (Cal.com can't filter by phone).
        try:
            await booking_index.record_booking(
                booking,
                stylist_id=request.stylist.id if request.stylist else "",
                service_id=request.service.id,
            )
        except Exception as e:
            # The appointment is real even if our index write failed. Log loudly
            # and keep going — never fail a confirmed booking on a local write.
            logger.error(f"Booking index write failed | {booking.id} | {e}")

        return booking

    async def _reconcile_orphan(
        self, email: str, start: datetime, fallback_service: str
    ) -> Optional[dict]:
        """
        After a write timeout, check whether the booking actually landed by
        querying Cal.com for this caller's attendee email at the target start.
        Returns the raw booking payload if found, else None. Best-effort — a
        failure here just means we couldn't confirm, so the caller re-books.
        """
        try:
            data = await self._request(
                "GET", "/bookings", V_LIST,
                params={"attendeeEmail": email, "status": "upcoming", "limit": 10},
                timeout=AVAILABILITY_TIMEOUT_SECONDS,
            )
        except CalendarError:
            return None
        target = start.astimezone(timezone.utc)
        for b in (data.get("data") or []):
            b_start = _parse_dt(b.get("start"))
            if b_start and abs((b_start.astimezone(timezone.utc) - target).total_seconds()) < 60:
                return b
        return None

    async def cancel_booking(self, booking_id: str, reason: str = "") -> bool:
        await self._request(
            "POST",
            f"/bookings/{booking_id}/cancel",
            V_BOOKINGS,
            json_body={"cancellationReason": reason or "Cancelled by phone"},
            timeout=WRITE_TIMEOUT_SECONDS,
        )
        try:
            await booking_index.set_status(booking_id, "cancelled")
        except Exception as e:
            logger.error(f"Index status update failed | {booking_id} | {e}")
        return True

    async def reschedule_booking(
        self, booking_id: str, new_start: datetime, reason: str = ""
    ) -> Booking:
        data = await self._request(
            "POST",
            f"/bookings/{booking_id}/reschedule",
            V_BOOKINGS,
            json_body={
                "start": new_start.astimezone(timezone.utc)
                                  .strftime("%Y-%m-%dT%H:%M:%SZ"),
                "reschedulingReason": reason or "Rescheduled by phone",
            },
            timeout=WRITE_TIMEOUT_SECONDS,
        )
        payload = data.get("data") or {}
        old = await booking_index.get_row(booking_id)
        booking = self._to_booking(
            payload, (old or {}).get("service_name", "appointment")
        )

        # Reschedule mints a NEW uid in Cal.com; retire the old row so a later
        # lookup doesn't surface a stale appointment.
        try:
            if booking.id != booking_id:
                await booking_index.set_status(booking_id, "rescheduled")
            await booking_index.record_booking(
                booking,
                stylist_id=(old or {}).get("stylist_id", ""),
                service_id=(old or {}).get("service_id", ""),
            )
        except Exception as e:
            logger.error(f"Index reschedule write failed | {booking_id} | {e}")

        return booking

    async def find_booking_by_phone(self, phone: str) -> list[Booking]:
        """
        Local index resolves phone -> booking ids (Cal.com has no phone filter),
        then we confirm each is still live. Confirmations run concurrently so a
        caller with several appointments doesn't pay serial round-trips.
        """
        rows = await booking_index.find_ids_by_phone(phone)
        if not rows:
            return []

        async def _confirm(row: dict) -> Optional[Booking]:
            try:
                data = await self._request(
                    "GET", f"/bookings/{row['booking_id']}", V_LIST
                )
                payload = data.get("data") or {}
                if str(payload.get("status", "")).lower() in ("cancelled", "rejected"):
                    await booking_index.set_status(row["booking_id"], "cancelled")
                    return None
                booking = self._to_booking(payload, row.get("service_name", "appointment"))
                # Cal.com reports the account name as host; the index has the
                # configured stylist name the caller actually knows. Prefer ours.
                if row.get("stylist_name"):
                    booking.stylist_name = row["stylist_name"]
                return booking
            except BookingNotFound:
                await booking_index.set_status(row["booking_id"], "cancelled")
                return None
            except ProviderUnavailable:
                # Degrade to the indexed copy rather than telling a caller with a
                # real appointment that we can't find it.
                logger.warning(f"Cal.com confirm failed, using index | {row['booking_id']}")
                return _booking_from_row(row, self._tz)

        results = await asyncio.gather(*(_confirm(r) for r in rows), return_exceptions=True)
        out = [b for b in results if isinstance(b, Booking)]
        out.sort(key=lambda b: b.start)
        return out

    # ── Mapping ───────────────────────────────────────────────────────────────

    def _to_booking(self, payload: dict, fallback_service: str) -> Booking:
        attendees = payload.get("attendees") or []
        attendee = attendees[0] if attendees else {}
        hosts = payload.get("hosts") or []

        start = _parse_dt(payload.get("start"))
        end = _parse_dt(payload.get("end")) or (
            start + timedelta(minutes=int(payload.get("duration") or 30))
            if start
            else None
        )
        if not start or not end:
            raise ProviderUnavailable(f"Cal.com booking missing start/end: {payload}")

        # Cal.com returns UTC. Everything spoken to a caller must be in the
        # salon's local time — otherwise Maya confirms "4:30 PM" for a 9:30 AM
        # appointment. Convert at the boundary so no layer above can get it wrong.
        local = ZoneInfo(self._tz)
        start = start.astimezone(local)
        end = end.astimezone(local)

        return Booking(
            id=str(payload.get("uid") or payload.get("id") or ""),
            start=start,
            end=end,
            # Prefer OUR configured service name ("Haircut") over Cal.com's
            # booking title ("30 min meeting between X and Y") — the latter is
            # unspeakable on a phone call.
            service_name=fallback_service or (payload.get("eventType") or {}).get("title")
                         or payload.get("title") or "appointment",
            customer_name=attendee.get("name") or "",
            customer_phone=attendee.get("phoneNumber") or "",
            customer_email=attendee.get("email") or "",
            status=_normalize_status(payload.get("status")),
            stylist_name=(hosts[0].get("name") if hosts else None),
            provider=self.name,
            raw=payload,
        )

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()


# ── Helpers ───────────────────────────────────────────────────────────────────

def _normalize_status(raw: Any) -> str:
    """
    Cal.com says "accepted"; Google says "confirmed". The booking index queries
    on OUR vocabulary, so normalize here or lookups silently return nothing.
    """
    s = str(raw or "confirmed").lower()
    if s in ("cancelled", "canceled", "rejected"):
        return "cancelled"
    if s in ("pending", "awaiting_host"):
        return "pending"
    return "confirmed"


def _parse_dt(value: Any) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _to_e164(phone: str) -> str:
    digits = "".join(c for c in (phone or "") if c.isdigit())
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    return f"+{digits}" if digits else ""


def _placeholder_email(phone: str, base_email: str = "") -> str:
    """
    Deterministic stand-in when a caller gives no email — see create_booking.

    Cal.com REJECTS addresses whose domain can't receive mail (verified: it
    returns 400 email_domain_cannot_receive_mail), so this must be a real,
    deliverable address. We plus-address the salon's own inbox, which is both
    deliverable and unique per caller — and, as a bonus, makes Cal.com's
    attendeeEmail filter a usable backup lookup path.
    """
    digits = "".join(c for c in (phone or "") if c.isdigit()) or "unknown"
    if base_email and "@" in base_email:
        local, _, domain = base_email.partition("@")
        local = local.split("+", 1)[0]          # don't stack plus-tags
        return f"{local}+maya{digits}@{domain}"
    return f"maya{digits}@frontlinesolutions.io"


def _booking_from_row(row: dict, tz_name: str = "America/Los_Angeles") -> Booking:
    """
    Rebuild a Booking from an index row when the provider is unreachable.
    Rows are stored in UTC; convert to local so spoken times stay correct even
    on the degraded path.
    """
    local = ZoneInfo(tz_name)
    return Booking(
        id=row["booking_id"],
        start=datetime.fromisoformat(row["start_utc"]).astimezone(local),
        end=datetime.fromisoformat(row["end_utc"]).astimezone(local),
        service_name=row.get("service_name") or "appointment",
        customer_name=row.get("customer_name") or "",
        customer_phone=row.get("customer_phone") or "",
        status=row.get("status") or "confirmed",
        stylist_name=row.get("stylist_name"),
        customer_email=row.get("customer_email"),
        provider=row.get("provider") or "calcom",
    )
