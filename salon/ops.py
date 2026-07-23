"""
ops.py — Confirmations & notifications, all OFF the hot path.

The caller hears "you're all set" from Maya the instant the booking write
returns. Everything here — the customer's SMS, the salon's email record, the
Slack ping — happens after that, fire-and-forget, and must never block or crash
the call. Every sink degrades to a logged skip when unconfigured or on error.

Sinks (reusing the platform's existing env vars):
  Twilio SMS   → the CUSTOMER (we have their phone from caller ID). The primary
                 confirmation, plus the 24h reminder.
  SendGrid     → the SALON owner as a booking record. (Voice callers rarely give
                 an email; if one is ever captured, it's cc'd.)
  Slack        → real-time ping to the stylist on book / reschedule / cancel /
                 missed call.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Optional

from salon.config import SalonConfig
from salon.models import Booking

logger = logging.getLogger(__name__)


# ── Public API — spawn these; never await them on the hot path ────────────────

def notify_booking(booking: Booking, config: SalonConfig, event: str = "booked",
                   *, tasks: Optional[list] = None) -> None:
    """
    Fan out confirmations for a booking event. Returns immediately; the work runs
    as background tasks. Pass `tasks` (e.g. ToolContext.background) to let the
    caller drain them at teardown so they aren't dropped mid-flight.
    """
    coros = [
        _send_sms(booking.customer_phone, _sms_body(booking, config, event), label=event),
        _send_email(booking, config, event),
        _post_slack(_slack_text(booking, config, event), config),
    ]
    _spawn_all(coros, tasks)


def notify_missed_call(config: SalonConfig, caller_phone: str, reason: str,
                       *, tasks: Optional[list] = None) -> None:
    """Ping the salon when a call ended without a booking (abandoned/error)."""
    who = _fmt_phone(caller_phone) if caller_phone else "unknown number"
    text = f":telephone_receiver: Missed call from {who} — {reason}. No appointment booked."
    _spawn_all([_post_slack(text, config)], tasks)


async def send_reminder(booking_row: dict, config: SalonConfig) -> bool:
    """Send a 24h reminder SMS for one indexed booking row. Awaitable (batch job)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    when = datetime.fromisoformat(booking_row["start_utc"]).astimezone(ZoneInfo(config.timezone))
    body = (
        f"Reminder from {config.salon_name}: your {booking_row.get('service_name','appointment')} "
        f"is {when.strftime('%A at %-I:%M %p')}. Reply or call if you need to change it. "
        f"See you soon!"
    )
    return await _send_sms(booking_row.get("customer_phone", ""), body, label="reminder")


# ── Message builders ──────────────────────────────────────────────────────────

def _sms_body(booking: Booking, config: SalonConfig, event: str) -> str:
    when = booking.start.strftime("%A, %B %-d at %-I:%M %p")
    who = f" with {booking.stylist_name}" if booking.stylist_name else ""
    if event == "cancelled":
        return (f"{config.salon_name}: your {booking.service_name} on {when} is cancelled. "
                f"Call us anytime to rebook.")
    if event == "rescheduled":
        return (f"{config.salon_name}: your {booking.service_name}{who} is moved to {when}. "
                f"See you then!")
    return (f"{config.salon_name}: you're booked for a {booking.service_name}{who} on {when}. "
            f"Reply or call if anything changes. See you soon!")


def _slack_text(booking: Booking, config: SalonConfig, event: str) -> str:
    icon = {"booked": ":white_check_mark:", "rescheduled": ":arrows_counterclockwise:",
            "cancelled": ":x:"}.get(event, ":bell:")
    verb = {"booked": "New booking", "rescheduled": "Rescheduled",
            "cancelled": "Cancelled"}.get(event, event.title())
    return (f"{icon} *{verb}* — {booking.spoken()}\n"
            f"Client: {booking.customer_name or '—'} ({_fmt_phone(booking.customer_phone)})")


# ── Sinks ─────────────────────────────────────────────────────────────────────

async def _send_sms(to_phone: str, body: str, *, label: str = "") -> bool:
    sid = os.getenv("TWILIO_ACCOUNT_SID", "")
    token = os.getenv("TWILIO_AUTH_TOKEN", "")
    from_phone = os.getenv("TWILIO_PHONE_NUMBER", "")
    if not all([sid, token, from_phone]):
        logger.info(f"SMS skipped ({label}) — Twilio not configured")
        return False
    to_e164 = _to_e164(to_phone)
    if not to_e164:
        logger.warning(f"SMS skipped ({label}) — no valid destination number")
        return False
    try:
        from twilio.rest import Client as TwilioClient
        client = TwilioClient(sid, token)
        await asyncio.get_running_loop().run_in_executor(
            None, lambda: client.messages.create(body=body, from_=from_phone, to=to_e164)
        )
        logger.info(f"SMS sent ({label}) to {to_e164}")
        return True
    except Exception as e:
        logger.error(f"SMS failed ({label}): {e}")
        return False


async def _send_email(booking: Booking, config: SalonConfig, event: str) -> bool:
    # Email is opt-in: SMS (customer) + Slack (staff) cover confirmations, and the
    # SendGrid account is out of credits. Set SALON_SEND_EMAIL=true to re-enable.
    if os.getenv("SALON_SEND_EMAIL", "false").lower() != "true":
        return False
    key = os.getenv("SENDGRID_API_KEY", "")
    to_email = config.owner_email or os.getenv("ORDER_NOTIFICATION_EMAIL", "")
    from_email = os.getenv("SENDGRID_FROM_EMAIL", to_email)
    if not key or not to_email:
        logger.info("Email skipped — SendGrid not configured")
        return False

    verb = {"booked": "New booking", "rescheduled": "Rescheduled", "cancelled": "Cancelled"}.get(event, event)
    when = booking.start.strftime("%A, %B %-d, %Y at %-I:%M %p")
    html = f"""
    <div style="font-family:Arial,sans-serif;max-width:560px;margin:0 auto">
      <div style="background:#1a1a2e;color:#fff;padding:18px;border-radius:8px 8px 0 0">
        <h2 style="margin:0">{verb} — {config.salon_name}</h2>
      </div>
      <div style="background:#f9f9f9;padding:18px;border:1px solid #ddd;border-top:none;border-radius:0 0 8px 8px">
        <p><strong>Service:</strong> {booking.service_name}</p>
        <p><strong>When:</strong> {when}</p>
        <p><strong>Stylist:</strong> {booking.stylist_name or '—'}</p>
        <p><strong>Client:</strong> {booking.customer_name or '—'} ({_fmt_phone(booking.customer_phone)})</p>
        <p style="color:#888;font-size:.85em">Confirmation {booking.id} · booked by phone via Maya</p>
      </div>
    </div>"""
    # cc the customer if we ever captured a real (non-placeholder) email
    ccs = []
    if booking.customer_email and "voice." not in booking.customer_email and "+maya" not in booking.customer_email:
        ccs.append(booking.customer_email)
    try:
        from sendgrid import SendGridAPIClient
        from sendgrid.helpers.mail import Mail
        msg = Mail(from_email=from_email, to_emails=to_email,
                   subject=f"{verb}: {booking.service_name} — {when}", html_content=html)
        for c in ccs:
            msg.add_cc(c)
        sg = SendGridAPIClient(key)
        await asyncio.get_running_loop().run_in_executor(None, lambda: sg.send(msg))
        logger.info(f"Email sent ({event}) to {to_email}")
        return True
    except Exception as e:
        logger.error(f"Email failed ({event}): {e}")
        return False


async def _post_slack(text: str, config: SalonConfig) -> bool:
    token = os.getenv("SLACK_BOT_TOKEN", "")
    channel = getattr(config, "slack_channel", "") or os.getenv("SLACK_ORDERS_CHANNEL_ID", "")
    if not token or not channel:
        logger.info("Slack skipped — not configured")
        return False
    try:
        from slack_sdk import WebClient as SlackClient
        client = SlackClient(token=token)
        await asyncio.get_running_loop().run_in_executor(
            None, lambda: client.chat_postMessage(channel=channel, text=text)
        )
        logger.info("Slack posted")
        return True
    except Exception as e:
        logger.error(f"Slack failed: {e}")
        return False


# ── helpers ───────────────────────────────────────────────────────────────────

def _spawn_all(coros: list, tasks: Optional[list]) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("notify called with no running loop — notifications dropped")
        return
    for coro in coros:
        t = loop.create_task(coro)
        if tasks is not None:
            tasks.append(t)
            t.add_done_callback(lambda done: tasks.remove(done) if done in tasks else None)


def _to_e164(phone: str) -> str:
    d = "".join(c for c in (phone or "") if c.isdigit())
    if len(d) == 10:
        return f"+1{d}"
    if len(d) == 11 and d.startswith("1"):
        return f"+{d}"
    return f"+{d}" if d else ""


def _fmt_phone(phone: str) -> str:
    d = "".join(c for c in (phone or "") if c.isdigit())[-10:]
    return f"({d[0:3]}) {d[3:6]}-{d[6:]}" if len(d) == 10 else (phone or "—")
