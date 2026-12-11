# callcenter

AI receptionist platform for hospitals and clinics. Each clinic gets an assistant that answers patients on WhatsApp and on the phone (email comes next), in their own language, books, moves and cancels appointments, answers questions from the clinic's own information, and hands the chat to front-desk staff when a person is needed.

It is multi-tenant: one deployment serves many clinics, each with its own WhatsApp number, doctors, timings, knowledge and staff contact.

## What works today

### Phone calls (milestone 2)

- **Answers calls on the clinic's number** through LiveKit telephony (Exotel or any SIP provider). The number dialled picks the clinic; the caller's number links the call to their patient record. A withheld number gets its own record, so it never sees anyone else's appointments.
- **Speaks Indian languages**: Sarvam speech-to-text detects the caller's language (and code-mixed speech like Manglish) and Sarvam text-to-speech switches to it: Malayalam, Tamil, Kannada, Telugu, Hindi, Bengali, Marathi, Gujarati, Punjabi, Odia, Assamese and English.
- **Same brain as WhatsApp**: the same booking tools and safety rules, streamed so the caller hears the first words while the rest is still being written. Interruptions are handled; what was said is kept.
- **Live transfer** to the front desk (`staff_phone`) when the caller needs a person. With no transfer number, it takes a message and alerts staff on WhatsApp to call back.
- **After the call**: a WhatsApp confirmation (approved template) for any booking, change or cancellation, and a call record with outcome, language, actions and the full transcript.

### WhatsApp and the core (milestone 1)

- **WhatsApp agent** on the Meta WhatsApp Cloud API: signed webhook, replies in the patient's language and script (Malayalam, Manglish, Hindi, Tamil, Kannada, Telugu, English and more), duplicate-delivery protection, one message at a time per patient.
- **Booking** on a built-in calendar: doctors, weekly OP sessions, slot length, double-booking protection at the database level. Behind a `BookingProvider` interface so a clinic's own HIS / PMS can plug in later.
- **Staff handoff**: the agent hands off for emergencies, complaints, billing, reports or anything it can't answer. Staff get a WhatsApp alert and reply from their own phone with `#<chat> message`, then `#<chat> done` to hand back. The agent sees what staff said when it picks up again.
- **Safety**: no diagnosis or medicine advice (prompt rules), plus a multilingual emergency keyword net that sends the emergency number and alerts staff even if the model is slow or down.
- **Admin API** to set up clinics, doctors and timings, list appointments and chats, and reply as staff. A **dev chat endpoint** to try any clinic's assistant without WhatsApp.

## How it fits together

```
Phone ─▶ Exotel ─SIP─▶ LiveKit ─▶ app/voice/worker.py (Sarvam STT/TTS) ─▶ app/voice/engine.py ─┐
                                                                                             │ same tools,
WhatsApp (Meta) ──webhook──▶ app/api/webhooks.py ──▶ app/conversations.py ──▶ app/agent/runner.py ──▶ Claude
                                                       │  handoff, staff relay,    │  tools: doctors, slots,
                                                       │  emergency net, logging   │  book, reschedule, cancel,
                                                       ▼                           ▼  handoff
                                                   Postgres  ◀───────────── app/booking.py (BookingProvider)
```

| Path | What it is |
|-|-|
| `app/models.py` | Tables: tenants, doctors, availability, patients, appointments, conversations, message log |
| `app/booking.py` | Slot finding and booking rules; the `BookingProvider` interface |
| `app/agent/` | System prompt, tool definitions and the Claude tool loop |
| `app/conversations.py` | Channel-independent message handling: handoff, staff relay, emergency net |
| `app/channels/whatsapp.py` | WhatsApp webhook parsing, signature check, sending |
| `app/voice/` | Call routing and follow-ups (`calls.py`), streaming engine (`engine.py`), LiveKit worker (`worker.py`) |
| `app/api/` | Webhooks, admin API, dev chat |

The model and effort level are set by environment (`CLAUDE_MODEL`, default `claude-opus-5-5`; `CLAUDE_EFFORT`, default `medium`). Server-side refusal fallbacks are on (`CLAUDE_FALLBACKS`). Conversation history is stored exactly as sent and only appended to; a chat idle for 24 hours starts fresh, with the patient's name and upcoming appointments carried over.

## Run it locally

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'            # add ,voice for the phone worker
cp .env.example .env            # fill in ANTHROPIC_API_KEY and ADMIN_API_KEY at least
docker compose up -d db         # or leave DATABASE_URL unset to use SQLite
python -m scripts.seed_demo     # a demo clinic with three doctors
uvicorn app.main:app --reload
```

Chat with the demo clinic (no WhatsApp needed):

```bash
curl -X POST localhost:8000/dev/tenants/1/chat \
  -H "X-Admin-Key: $ADMIN_API_KEY" -H 'Content-Type: application/json' \
  -d '{"text": "Naale Dr Meera-ude appointment kittumo?"}'
```

API docs are at `http://localhost:8000/docs`.

## Tests

```bash
pytest                                                     # SQLite
TEST_DATABASE_URL=postgresql+psycopg://user@host/db pytest # Postgres
```

Tests use a scripted fake in place of Claude, so they need no API key.

## Connect a clinic's WhatsApp number

1. In Meta for Developers, create an app with the WhatsApp product, under the business's verified Meta Business account.
2. Add the clinic's phone number and note its **Phone number ID**. Create a System User access token with `whatsapp_business_messaging` permission.
3. Under WhatsApp → Configuration, set the webhook URL to `https://<your-domain>/webhooks/whatsapp`, the verify token to `WHATSAPP_VERIFY_TOKEN`, and subscribe to `messages`. Put the app secret in `WHATSAPP_APP_SECRET`.
4. Create the clinic: `POST /admin/tenants` with `whatsapp_phone_number_id`, `whatsapp_access_token` and `staff_whatsapp` (the front-desk number that receives handoffs).

Self-service onboarding (WhatsApp Embedded Signup as a Tech Provider) is milestone 3.

## Connect a clinic's phone number

You need a LiveKit Cloud project with Telephony (or self-hosted LiveKit with `livekit/sip` 1.6.0 or later), an Exotel account with KYC and a DID, and a Sarvam API key.

1. **LiveKit**: create an inbound SIP trunk listing the clinic's number in E.164 (`+9147...`). Create a dispatch rule that puts each caller in their own room (`dispatchRuleIndividual`) and dispatches the agent named `receptionist`. For India, use the India SIP host `<subdomain>.india.sip.livekit.cloud`.
2. **Exotel**: follow [Connect Exotel SIP Trunk to LiveKit](https://docs.exotel.com/exotel-agentstream/connect-exotel-sip-trunk-to-livekit): create a trunk, map the DID to it, set digest credentials, and point its destination at the LiveKit SIP host. Enable call transfer on the trunk if you want live transfers.
3. **The clinic**: `PATCH /admin/tenants/{id}` with `voice_numbers` (e.g. `["914712345678"]`), `staff_phone` for transfers (e.g. `+914712000000`), and optionally `voice_speaker` and `voice_greeting`.
4. **WhatsApp confirmations**: in WhatsApp Manager, create a Utility template, e.g. `appointment_update` with body `Your appointment at <clinic>: {{1}}. Reply here to change it.` Once approved, set `whatsapp_confirmation_template` (and `whatsapp_template_language`) on the clinic.
5. **Run the worker**: `pip install -e '.[voice]'`, set `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`, `SARVAM_API_KEY`, then `python -m app.voice.worker download-files` once and `python -m app.voice.worker start` (or `dev` while testing). `docker compose up voice` does the same.

Voice uses `VOICE_CLAUDE_MODEL` (default `claude-opus-5-5`) at `VOICE_CLAUDE_EFFORT` (default `low`, to keep the pause before each reply short).

## Known gaps, next up

- Staff alerts are free-form messages, which WhatsApp only delivers if the staff number messaged the clinic number in the last 24 hours. Next: an approved `handoff_alert` template as fallback.
- Appointment reminders (template messages), voice notes and images.
- Database migrations with Alembic (tables are created on startup for now).
- Encrypt stored WhatsApp tokens; per-clinic console logins (the admin key is platform-wide).
- The per-patient lock is in-process; use a Redis lock before running more than one worker.
- Voice: no call recording storage yet (LiveKit Egress), no maximum call length, transfers don't check front-desk hours, and the greeting is always spoken in Indian English (replies then follow the caller's language).
- Clinic console, billing and email (milestone 3).
