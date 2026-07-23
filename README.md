# Maya for Salons

Real-time voice receptionist for independent hair/nail salons. Answers an inbound
Twilio call, converses at sub-1-second speech-to-speech, checks real Cal.com
availability, and books / reschedules / cancels an appointment — with SMS
confirmation, an optional email record, and a Slack ping to the stylist.

Same pipeline shape as Anthropic's Maya restaurant build (Twilio → Deepgram →
Claude → ElevenLabs), with the calendar as the source of truth instead of a menu.

## Architecture

```
Caller ──phone──> Twilio (Media Streams, 8kHz μ-law)
                     │
                  Deepgram (streaming STT, endpointing ~300ms)
                     │
                  Claude (streaming, tool-use: check_availability / book /
                          reschedule / cancel / lookup)
                     │
                  ElevenLabs (flash v2.5, streaming, μ-law out — no transcode)
                     │
                  Twilio (media frames back on the same socket) ──> Caller
```

Off the hot path (fire-and-forget after the verbal confirmation): booking index
write, SMS confirmation, Slack ping, optional email.

## Layout

```
salon/
  main.py                 FastAPI: /twilio/voice, /ws/media
  conversation.py         Claude streaming + tool-use loop
  prompt.py               Maya's system prompt (stable/volatile cache split)
  tools.py                The five booking tools
  config.py               Per-tenant config, provider factory
  booking_index.py         Local phone -> booking index (Cal.com has no phone filter)
  models.py                Domain types (Service, Stylist, Slot, Booking)
  ops.py                   SMS / email / Slack notifications, off the hot path
  calendar/
    base.py                 CalendarProvider interface
    calcom.py                Cal.com v2 (default, verified live)
    google.py                Google Calendar (written, not yet exercised live)
    acuity.py                stub
  voice/
    media_stream.py          Twilio Media Streams handler, barge-in
    stt_stream.py             Deepgram WS client
    tts_stream.py             ElevenLabs WS client
    llm_stream.py             Claude stream + clause chunker
    timing.py                 stage-boundary latency instrumentation
  scripts/
    list_availability.py      Stage 1 verification against live Cal.com
    chat.py                   typed-transcript conversation harness
    pipeline_check.py         full STT->LLM->TTS pipeline check, no telephony
    ops_check.py               SMS/email/Slack sink check
    send_reminders.py          24h reminder batch job
  tenants/
    test_salon.json            example tenant config
```

## Local setup

```bash
python -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # fill in your keys
```

Verify the calendar backend against your real Cal.com account:

```bash
python -m salon.scripts.list_availability --days 5
```

Drive a full typed conversation (no telephony):

```bash
python -m salon.scripts.chat
```

## Deploy

See [DEPLOY.md](DEPLOY.md).
