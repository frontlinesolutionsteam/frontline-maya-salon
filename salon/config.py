"""
config.py — Per-salon (tenant) configuration and provider construction.

A tenant is one stylist or one small salon, resolved at call time by the Twilio
number that was dialed — the same pattern as maya2.0's _resolve_restaurant().

Tenants load from salon/tenants/*.json for now. Stage 4 moves the source of
truth to Airtable (Stylists / Services tables); this module is the seam, so
that swap won't touch the tools or the voice layer.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

from salon.calendar.base import CalendarProvider
from salon.models import Service, Stylist

logger = logging.getLogger(__name__)

load_dotenv(dotenv_path=Path(__file__).resolve().parent.parent / ".env", override=False)

TENANTS_DIR = Path(__file__).resolve().parent / "tenants"

# Model for the hot conversational path. Config value so we can A/B latency
# vs. quality without a code change (Prime Directive #1).
LLM_MODEL_HOTPATH = os.getenv("LLM_MODEL_HOTPATH", "claude-haiku-4-5-20251001")


class SalonConfig:
    """Everything Maya needs to answer one salon's phone."""

    def __init__(self, data: dict):
        self.raw = data
        self.tenant_id: str = data.get("tenant_id", "default")
        self.salon_name: str = data.get("salon_name", "the salon")
        self.timezone: str = data.get("timezone", "America/Los_Angeles")
        self.twilio_phone: str = data.get("twilio_phone", "")
        self.owner_phone: str = data.get("owner_phone", "")
        self.owner_email: str = data.get("owner_email", "")
        # Per-tenant Slack channel for booking pings; falls back to the platform
        # default (SLACK_ORDERS_CHANNEL_ID) when unset.
        self.slack_channel: str = data.get("slack_channel", "")
        # Callers on the phone rarely give an email, but Cal.com requires a
        # deliverable one. We plus-address this inbox per caller. Point it at a
        # dedicated mailbox if confirmation noise in the owner's inbox matters.
        self.booking_email: str = data.get("booking_email", self.owner_email)
        self.provider_name: str = data.get(
            "calendar_provider", os.getenv("CALENDAR_PROVIDER", "calcom")
        )
        # Per-stylist prompt tuning — editable config, never hardcoded.
        self.prompt_override: str = data.get("system_prompt", "")
        self.greeting: str = data.get(
            "greeting", f"Thanks for calling {self.salon_name}, this is Maya — how can I help?"
        )

        self.services: list[Service] = [
            Service(
                id=s["id"],
                name=s["name"],
                duration_minutes=int(s.get("duration_minutes", 30)),
                buffer_minutes=int(s.get("buffer_minutes", 0)),
                price=s.get("price"),
                provider_event_type_id=str(s["provider_event_type_id"])
                    if s.get("provider_event_type_id") else None,
                aliases=tuple(s.get("aliases", [])),
            )
            for s in data.get("services", [])
        ]

        self.stylists: list[Stylist] = [
            Stylist(
                id=st["id"],
                name=st["name"],
                provider=st.get("provider", self.provider_name),
                api_key=_resolve_secret(st.get("api_key", "")),
                calendar_id=st.get("calendar_id"),
                username=st.get("username"),
                timezone=st.get("timezone", self.timezone),
                service_ids=tuple(st.get("service_ids", [])),
            )
            for st in data.get("stylists", [])
        ]

    # ── Lookups (voice input is messy — match loosely) ────────────────────────

    def find_service(self, spoken: str) -> Optional[Service]:
        if not spoken:
            return None
        for svc in self.services:
            if svc.matches(spoken):
                return svc
        return None

    def find_stylist(self, spoken: str) -> Optional[Stylist]:
        if not spoken:
            return None
        s = spoken.lower().strip()
        for st in self.stylists:
            if s == st.name.lower() or s in st.name.lower() or st.name.lower().split()[0] == s:
                return st
        return None

    @property
    def single_stylist(self) -> Optional[Stylist]:
        """Solo operators skip the 'which stylist?' turn entirely — one less turn."""
        return self.stylists[0] if len(self.stylists) == 1 else None

    def stylists_for(self, service: Service) -> list[Stylist]:
        return [
            st for st in self.stylists
            if not st.service_ids or service.id in st.service_ids
        ]


# ── Provider factory ──────────────────────────────────────────────────────────

def build_provider(config: SalonConfig, stylist: Optional[Stylist] = None) -> CalendarProvider:
    """
    Construct the backend for a stylist. Provider choice is config, never code.
    """
    provider_name = (stylist.provider if stylist else config.provider_name).lower()

    if provider_name == "calcom":
        from salon.calendar.calcom import CalcomProvider

        api_key = (stylist.api_key if stylist and stylist.api_key else "") or os.getenv(
            "CALCOM_API_KEY", ""
        )
        if not api_key:
            raise ValueError(
                f"No Cal.com API key for tenant '{config.tenant_id}'"
                f"{f' / stylist {stylist.name}' if stylist else ''}"
            )
        return CalcomProvider(
            api_key=api_key,
            default_timezone=stylist.timezone if stylist else config.timezone,
            booking_email=config.booking_email,
        )

    if provider_name == "google":
        from salon.calendar.google import GoogleCalendarProvider

        return GoogleCalendarProvider(
            credentials=os.getenv("GOOGLE_CALENDAR_CREDENTIALS", ""),
            calendar_id=(stylist.calendar_id if stylist else "") or "primary",
            default_timezone=stylist.timezone if stylist else config.timezone,
        )

    if provider_name == "acuity":
        from salon.calendar.acuity import AcuityProvider

        return AcuityProvider()

    raise ValueError(f"Unknown calendar provider: '{provider_name}'")


# ── Tenant loading ────────────────────────────────────────────────────────────

_cache: dict[str, SalonConfig] = {}


def _resolve_secret(value: str) -> str:
    """Allow "env:CALCOM_API_KEY" in tenant JSON so keys never live in the file."""
    if isinstance(value, str) and value.startswith("env:"):
        return os.getenv(value[4:], "")
    return value or ""


def load_tenant(tenant_id: str) -> Optional[SalonConfig]:
    if tenant_id in _cache:
        return _cache[tenant_id]
    path = TENANTS_DIR / f"{tenant_id}.json"
    if not path.exists():
        return None
    cfg = SalonConfig(json.loads(path.read_text()))
    _cache[tenant_id] = cfg
    return cfg


def load_all_tenants() -> list[SalonConfig]:
    out = []
    for path in sorted(TENANTS_DIR.glob("*.json")):
        try:
            out.append(SalonConfig(json.loads(path.read_text())))
        except Exception as e:
            logger.error(f"Bad tenant config {path.name}: {e}")
    return out


def resolve_by_phone(to_phone: str) -> Optional[SalonConfig]:
    """Dialed Twilio number -> tenant. Mirrors maya2.0's multi-tenant routing."""
    digits = "".join(c for c in (to_phone or "") if c.isdigit())[-10:]
    if not digits:
        return None
    for cfg in load_all_tenants():
        if "".join(c for c in cfg.twilio_phone if c.isdigit()).endswith(digits):
            return cfg
    return None
