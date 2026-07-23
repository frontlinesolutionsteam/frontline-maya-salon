# Deploying Maya for Salons

This is a standalone repo — one Railway service, root `railway.toml`, no
start-command override needed.

## Railway setup (Hobby plan)

1. In the Frontline Solutions Railway workspace: **+ New** → **GitHub Repo** →
   pick `frontlinesolutionsteam/frontline-maya-salon`.
2. Railway reads `railway.toml` automatically — no manual start command needed.
3. Open the service → **Settings → Networking → Generate Domain**. Copy the
   domain (e.g. `frontline-maya-salon-production.up.railway.app`).
4. Open **Variables** and set everything in the checklist below.
   - Set **`PUBLIC_HOST`** to the domain from step 3 (no `https://`).
5. Deploy. Hit `https://<domain>/health` — it should return `{"status":"ok", ...}`
   with all keys `true`.

## Twilio setup

1. Twilio Console → **Phone Numbers** → your number → **Voice Configuration**.
2. **A call comes in** → **Webhook** → `https://<your-domain>/twilio/voice`,
   method **HTTP POST**.
3. Save. Call the number — Maya answers and the Media Stream connects to
   `/ws/media` automatically (the TwiML builds the `wss://` URL from
   `PUBLIC_HOST`).

## Environment variables (Railway → Variables)

Required for the voice path:

| Var | Purpose |
|-----|---------|
| `ANTHROPIC_API_KEY` | Claude (the brain) |
| `DEEPGRAM_API_KEY` | STT |
| `ELEVENLABS_API_KEY` | TTS (Maya's voice) |
| `ELEVENLABS_VOICE_ID` | which voice (defaults to Rachel) |
| `CALCOM_API_KEY` | calendar backend |
| `PUBLIC_HOST` | your Railway domain, no scheme — **the one people forget** |

Confirmations (off the hot path, all optional — skip gracefully if unset):

| Var | Purpose |
|-----|---------|
| `TWILIO_ACCOUNT_SID` / `TWILIO_AUTH_TOKEN` / `TWILIO_PHONE_NUMBER` | SMS confirm + reminder |
| `SLACK_BOT_TOKEN` / `SLACK_ORDERS_CHANNEL_ID` | staff ping |
| `SALON_SEND_EMAIL` | `true` to enable SendGrid email (off by default) |
| `SENDGRID_API_KEY` / `SENDGRID_FROM_EMAIL` | only needed if the above is `true` |

Optional:

| Var | Default | Purpose |
|-----|---------|---------|
| `SALON_TENANT` | `test_salon` | which tenant config to use when a call can't be matched by number |
| `LLM_MODEL_HOTPATH` | `claude-haiku-4-5-20251001` | hot-path model (A/B latency vs quality) |
| `SALON_DB_PATH` | `.tmp/salon.db` | booking index location — **set to a Railway Volume path so bookings survive redeploys** |
| `GOOGLE_CALENDAR_CREDENTIALS` | — | only needed for `CALENDAR_PROVIDER=google` |

## Reminders (scheduled job)

The 24h reminder send is wired but not scheduled. Add a Railway **Cron Job**
service running:

```
python -m salon.scripts.send_reminders
```

once or twice a day. Check the script's docstring before running it more than
once/day — it is not yet idempotent (a booking due for a reminder in two
consecutive runs on the same day gets texted twice).

## Persistence warning

`SALON_DB_PATH` (the phone→booking lookup index) defaults to `.tmp/salon.db`,
which lives on the container's ephemeral filesystem — **it is wiped on every
redeploy**. Before going live with real customers, mount a
[Railway Volume](https://docs.railway.app/reference/volumes) and point
`SALON_DB_PATH` at a path inside it, or `lookup_appointment` (reschedule/cancel)
will stop finding bookings made before the last deploy.
