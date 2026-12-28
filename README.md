# AI Dental Receptionist

A multi-tenant, database-driven AI receptionist backend for dental clinics built with **Python 3.12**, **FastAPI**, **PostgreSQL 16**, **SQLAlchemy 2.0**, **Alembic**, and **Google Gemini (`google-genai`)**.

Patients can message clinics in **English or Hinglish** over **Telegram** or **WhatsApp Cloud API** to ask about services, prices, and hours—and to book, reschedule, or cancel appointments with explicit confirmation and PostgreSQL-backed overlap protection.

---

## Problem Statement

Small dental clinics often miss patient calls and juggle appointments across messaging apps, risking double bookings and inconsistent information. Multi-clinic platforms also need strict tenant isolation so one clinic can never see or modify another clinic's data—and adding a new clinic must not require code changes.

---

## Main Features

- **Multi-clinic architecture** — all clinic hours, closed days, dentists, services, and prices live in PostgreSQL.
- **English & Hinglish AI understanding** — powered by Google Gemini (`google-genai`) with structured JSON output validated by Pydantic.
- **Platform-independent chatbot** — core conversation logic has zero Telegram or WhatsApp dependencies.
- **Safe booking lifecycle** — explicit confirmation required before creating, rescheduling, or cancelling any appointment.
- **Concurrency-safe scheduling** — PostgreSQL `btree_gist` exclusion constraint prevents overlapping dentist bookings atomically.
- **Strict tenant isolation** — SHA-256 hashed clinic API keys (`X-API-Key`), separate platform admin key (`X-Platform-Admin-Key`), and composite foreign keys in PostgreSQL.
- **Telegram Bot API integration** — clinic-specific deep links (`?start=<clinic-slug>`), webhook secret verification, and `update_id` deduplication.
- **WhatsApp Cloud API integration** — Meta `GET` challenge verification, `X-Hub-Signature-256` HMAC validation, multi-clinic `phone_number_id` routing, and `wamid` deduplication.
- **Docker Compose deployment** — non-root Python 3.12 container, PostgreSQL 16 with persistent volume, health checks, and automatic startup migrations.

---

## Technology Stack

| Layer | Technology |
| --- | --- |
| Language | Python 3.12 |
| Web Framework | FastAPI, Uvicorn |
| Validation & Config | Pydantic v2, pydantic-settings |
| Database | PostgreSQL 16 (`btree_gist` extension) |
| ORM & Migrations | SQLAlchemy 2.0 (sync, `psycopg2`), Alembic |
| AI Provider | Google Gemini API (`google-genai` SDK) |
| Messaging | Telegram Bot API, Meta WhatsApp Cloud API (`httpx`) |
| Testing | Pytest |
| Deployment | Docker, Docker Compose |

---

## Architecture

```text
Patient (English / Hinglish)
   │
   ├── Telegram Bot API  ──► POST /api/v1/webhooks/telegram (secret header)
   │                              └── TelegramAdapter (app/integrations/telegram/)
   │
   └── WhatsApp Cloud API ─► GET/POST /api/v1/webhooks/whatsapp (verify token + HMAC)
                                  └── WhatsAppAdapter (app/integrations/whatsapp/)
                                         │
                                         ▼
                             ChatbotService (platform-independent)
                               ├── GeminiAIService (structured intent extraction only)
                               ├── conversation_service (PostgreSQL conversation_sessions)
                               ├── booking_service (validation, auto-dentist, txns)
                               └── clinic_service (DB-driven clinics, dentists, services)
                                         │
                                         ▼
                             PostgreSQL 16 (constraints + composite FKs + GiST)
```

---

## Multi-Clinic Design

No clinic rules are hardcoded in business logic. The idempotent seed script (`python -m app.database.seed`) creates two initial clinics:

| Clinic | Slug | Hours (`Asia/Kolkata`) | Closed | Dentists | Checkup | Cleaning |
| --- | --- | --- | --- | --- | --- | --- |
| Smile Dental | `smile-dental` | 10:00–19:00 | Sunday | 1 | 30 min, ₹300 | 45 min, ₹1,000 |
| City Dental | `city-dental` | 09:00–14:00 | Wednesday | 2 | 30 min, ₹500 | 45 min, ₹1,500 |

Adding another clinic requires only calling `POST /api/v1/clinics` (no code changes).

---

## Database Design

| Table | Purpose | Key Constraints |
| --- | --- | --- |
| `clinics` | Clinic configuration & hours | `UNIQUE (slug)`, `CHECK (opening_time < closing_time)` |
| `dentists` | Dentists per clinic | `UNIQUE (id, clinic_id)` |
| `services` | Services, duration & price per clinic | `UNIQUE (clinic_id, slug)`, `UNIQUE (id, clinic_id)`, positive duration, non-negative price |
| `patients` | Patients per clinic | `UNIQUE (id, clinic_id)`, `UNIQUE (clinic_id, platform, external_user_id)` |
| `appointments` | Booked appointments | Composite FKs to dentist/service/patient + clinic, `CHECK (end_time > start_time)`, GiST exclusion constraint |
| `api_keys` | Hashed clinic API keys | `UNIQUE (key_hash)` (SHA-256 only; raw key never stored) |
| `conversation_sessions` | Persistent chatbot state | `UNIQUE (clinic_id, platform, external_user_id)` |
| `telegram_user_contexts` | Active clinic per Telegram user | `UNIQUE (telegram_user_id)` |
| `processed_telegram_updates` | Telegram webhook idempotency | `UNIQUE (update_id)` |
| `clinic_channels` | External channel → clinic routing | `UNIQUE (platform, external_channel_id)` |
| `processed_whatsapp_messages` | WhatsApp webhook idempotency | `UNIQUE (wamid)` |

---

## Appointment Booking & Concurrency Protection

PostgreSQL enforces overlap prevention atomically via `btree_gist`:

```sql
CREATE EXTENSION IF NOT EXISTS btree_gist;

EXCLUDE USING gist (
    dentist_id WITH =,
    tstzrange(start_time, end_time, '[)') WITH &&
)
WHERE (status != 'cancelled');
```

- Half-open ranges `[)` allow **back-to-back** appointments (`10:00–10:30` then `10:30–11:00`).
- `WHERE (status != 'cancelled')` immediately frees cancelled slots.
- Concurrent requests competing for the same dentist result in exactly one success (`201`) and one conflict (`409`).
- On clinics with multiple dentists, `booking_service` automatically selects an available dentist and retries on concurrent `23P01` exclusion violations.

---

## AI Chatbot & Confirmation Flow

- **Gemini never queries PostgreSQL or mutates appointments.** It only extracts `ParsedPatientIntent` JSON (intent, service, ISO date, 24h time, patient name, phone, appointment ID, confirmation flag).
- Missing fields are collected across turns and saved in PostgreSQL `conversation_sessions` so conversations survive restarts.
- Before saving, rescheduling, or cancelling, the backend validates all business rules (hours, closed days, service ownership, dentist availability, patient ownership) and asks for **explicit confirmation**.
- Vague replies do not trigger mutations.
- Gemini API errors or malformed JSON safely fall back to `unknown` without exposing secrets or stack traces.

---

## Authentication & Secret Separation

Four distinct credentials are used—never reuse one for another:

| Credential | Header / Usage | Purpose |
| --- | --- | --- |
| `PLATFORM_ADMIN_API_KEY` | `X-Platform-Admin-Key` | Creating/listing clinics & registering WhatsApp channel mappings |
| Clinic API key (`cb_...`) | `X-API-Key` | Accessing/managing a single clinic's data; returned **once** on clinic creation, stored only as SHA-256 hash |
| `TELEGRAM_WEBHOOK_SECRET` | `X-Telegram-Bot-Api-Secret-Token` | Verifying incoming Telegram webhook requests |
| `WHATSAPP_VERIFY_TOKEN` / `WHATSAPP_APP_SECRET` | `hub.verify_token` (`GET`) / `X-Hub-Signature-256` (`POST`) | Verifying Meta webhook subscription and HMAC-SHA256 payloads |

Cross-clinic resource access attempts return `404 Not Found` so one clinic cannot discover another clinic's records.

---

## Environment Configuration

Copy `.env.example` to `.env` and fill in your values (never commit `.env`):

```bash
cp .env.example .env
```

Required variables: `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `PLATFORM_ADMIN_API_KEY`, `GEMINI_API_KEY`, `GEMINI_MODEL`.
Optional until enabling channels: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME`, `TELEGRAM_WEBHOOK_SECRET`, `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_APP_SECRET`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_API_VERSION`.

---

## Why I Built It This Way

- **Modular monolith over microservices:** For a multi-clinic receptionist, one well-structured FastAPI codebase is simpler to reason about, deploy, and test while keeping clear boundaries between `api/`, `services/`, `ai/`, and `integrations/`.
- **Platform-independent chatbot core:** `ChatbotService` contains zero Telegram, WhatsApp, or FastAPI imports. Adding WhatsApp (or web chat later) only requires a thin adapter implementing `MessagingAdapter`.
- **LLM for understanding only, never for database writes:** Google Gemini (`google-genai`) returns structured JSON (`ParsedPatientIntent`) validated by Pydantic. Python enforces clinic rules, explicit confirmation, and ownership checks—preventing hallucinated prices, slots, or accidental bookings.
- **Database-level safety over Python-only checks:** Python availability checks alone fail under concurrent requests. PostgreSQL's `btree_gist` exclusion constraint (`ex_appointments_no_overlap`) guarantees zero overlapping dentist bookings atomically, and composite foreign keys guarantee an appointment can never mix records across clinics.
- **Hashed API keys & secret separation:** Clinic API keys (`X-API-Key`) are stored only as SHA-256 hashes and returned once on creation. Platform admin keys (`X-Platform-Admin-Key`) and webhook secrets are kept strictly separate and compared with `hmac.compare_digest`.
- **Persistent state & idempotency in PostgreSQL (no Redis):** Storing `conversation_sessions`, `processed_telegram_updates`, and `processed_whatsapp_messages` in PostgreSQL keeps the stack minimal while surviving restarts and preventing duplicate webhook execution.
- **Docker Compose with internal DB network:** Running `alembic upgrade head` once in `entrypoint.sh` after PostgreSQL passes `pg_isready` ensures one-command reproducible setup without exposing port `5432` publicly or racing migrations across workers.

---

## Docker Compose Setup (Recommended)

```bash
# 1. Clone the repository and enter it
git clone <YOUR_REPO_URL>
cd ClinicBot

# 2. Create your local .env from the template and set strong secrets
cp .env.example .env

# 3. Build and start PostgreSQL 16 + FastAPI (runs `alembic upgrade head` automatically)
docker compose up -d --build

# 4. Verify both services are healthy
docker compose ps
curl http://localhost:8000/health

# 5. Seed Smile Dental and City Dental (idempotent; safe to run multiple times)
docker compose exec app python -m app.database.seed

# 6. Stop services (preserves the postgres_data volume)
docker compose stop
```

> **Note:** `docker-compose.yml` overrides `DATABASE_URL` inside the container to connect to `db:5432` on the internal bridge network, so PostgreSQL is not exposed on your host and won't conflict with any local PostgreSQL instance on port `5432`.

## Local Setup (Without Docker)

```bash
# 1. Clone the repository and enter it
git clone <YOUR_REPO_URL>
cd ClinicBot

# 2. Install Python dependencies
pip install -r requirements.txt

# 3. Create your local .env from the template and set your PostgreSQL and API credentials
cp .env.example .env

# 4. Run database migrations
python -m alembic upgrade head

# 5. Seed Smile Dental and City Dental (idempotent; safe to run multiple times)
python -m app.database.seed

# 6. Start the FastAPI server
uvicorn app.main:app --reload --port 8000

# 7. Verify health
curl http://localhost:8000/health
```

Swagger UI is available at `http://localhost:8000/docs`.

---

## API Endpoint Summary

| Method | Path | Auth | Description |
| --- | --- | --- | --- |
| `GET` | `/health` | Public | Liveness check |
| `POST` | `/api/v1/clinics` | Platform Admin | Create clinic & return one-time API key |
| `GET` | `/api/v1/clinics` | Platform Admin | List clinics |
| `PUT` | `/api/v1/clinics/{clinic_id}/channels` | Platform Admin | Map WhatsApp `phone_number_id` to clinic |
| `GET` | `/api/v1/clinics/{clinic_id}` | Clinic Key | Get clinic details |
| `PATCH` | `/api/v1/clinics/{clinic_id}/hours` | Clinic Key | Update opening hours / closed days |
| `GET` / `POST` | `/api/v1/clinics/{clinic_id}/dentists` | Clinic Key | List / create dentists |
| `GET` / `POST` | `/api/v1/clinics/{clinic_id}/services` | Clinic Key | List / create services |
| `PATCH` / `DELETE` | `/api/v1/clinics/{clinic_id}/services/{service_id}` | Clinic Key | Update / soft-deactivate service |
| `GET` | `/api/v1/clinics/{clinic_id}/bookings` | Clinic Key | List bookings (`?status=&date=`) |
| `POST` | `/api/v1/appointments` | Clinic Key | Book appointment |
| `GET` | `/api/v1/appointments/{appointment_id}` | Clinic Key | Get appointment |
| `PATCH` | `/api/v1/appointments/{appointment_id}/reschedule` | Clinic Key | Reschedule appointment |
| `POST` | `/api/v1/appointments/{appointment_id}/cancel` | Clinic Key | Soft-cancel appointment |
| `POST` | `/api/v1/webhooks/telegram` | Telegram Secret | Incoming Telegram updates |
| `GET` / `POST` | `/api/v1/webhooks/whatsapp` | Meta Verify / HMAC | Meta webhook verification & events |

### Example `curl` Commands (Placeholders Only)

```bash
# Create a clinic (returns raw api_key exactly once)
curl -X POST http://localhost:8000/api/v1/clinics \
  -H "Content-Type: application/json" \
  -H "X-Platform-Admin-Key: <PLATFORM_ADMIN_API_KEY>" \
  -d '{
    "name": "Apex Dental",
    "slug": "apex-dental",
    "timezone": "Asia/Kolkata",
    "opening_time": "09:30:00",
    "closing_time": "18:30:00",
    "closed_days": [6]
  }'

# List services for that clinic
curl http://localhost:8000/api/v1/clinics/1/services \
  -H "X-API-Key: <CLINIC_API_KEY>"

# Book an appointment
curl -X POST http://localhost:8000/api/v1/appointments \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <CLINIC_API_KEY>" \
  -d '{
    "clinic_id": 1,
    "service_id": 1,
    "patient": { "name": "Aarav", "phone": "+919999999999" },
    "start_time": "2026-12-28T11:00:00+05:30"
  }'

# Map a WhatsApp phone_number_id to a clinic
curl -X PUT http://localhost:8000/api/v1/clinics/1/channels \
  -H "Content-Type: application/json" \
  -H "X-Platform-Admin-Key: <PLATFORM_ADMIN_API_KEY>" \
  -d '{
    "platform": "whatsapp",
    "external_channel_id": "<PHONE_NUMBER_ID>",
    "is_active": true
  }'
```

---

## Telegram Integration & Deep Links

1. Create a bot with `@BotFather` (`/newbot`) and copy the token into `.env`.
2. Expose port `8000` over HTTPS (e.g., `ngrok` or `cloudflared`).
3. Register the webhook:
   ```bash
   curl -X POST "https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/setWebhook" \
     -d "url=https://<YOUR_HTTPS_HOST>/api/v1/webhooks/telegram" \
     -d "secret_token=<TELEGRAM_WEBHOOK_SECRET>"
   ```
4. Share clinic-specific deep links:
   - `https://t.me/<TELEGRAM_BOT_USERNAME>?start=smile-dental`
   - `https://t.me/<TELEGRAM_BOT_USERNAME>?start=city-dental`
5. Register native slash commands with BotFather (`/setcommands`) or via the Bot API:
   ```text
   start - Start the bot and select your clinic
   book - Book a new appointment
   services - View services and prices
   hours - View opening and closing hours
   mybookings - View your upcoming appointments
   reschedule - Reschedule an appointment
   cancel - Cancel an appointment
   contact - View clinic contact info
   help - Show available commands
   ```

---

## WhatsApp Cloud API Integration

1. Create a Meta Developer app with the **WhatsApp** product.
2. Add `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_APP_SECRET`, `WHATSAPP_PHONE_NUMBER_ID`, and `WHATSAPP_VERIFY_TOKEN` to `.env`.
3. Configure callback URL `https://<YOUR_HTTPS_HOST>/api/v1/webhooks/whatsapp` and subscribe to `messages`.
4. Register each clinic's `phone_number_id` via `PUT /api/v1/clinics/{clinic_id}/channels`.

---

## Running Tests

Automated tests run against a real PostgreSQL 16 test database (Gemini, Telegram, and Meta HTTP calls are mocked so no real API credentials are required):

```powershell
$env:TEST_DATABASE_URL = "postgresql+psycopg2://postgres:<YOUR_PASSWORD>@localhost:5432/dental_receptionist_test"
pytest -v
```

---

## Known Limitations

- **Clinic contact details:** The `clinics` table does not yet store `phone`, `email`, or `address` columns, so Telegram `/contact` currently displays clinic hours and closed days only.
- **API key management:** Provisioned once at clinic creation; key rotation/revocation endpoints are not implemented.
- **WhatsApp policies:** Only free-form replies within Meta's 24-hour customer service window are implemented; pre-approved message templates for business-initiated notifications are not implemented.
- **Media messages:** Only text messages are processed on Telegram and WhatsApp; image/audio messages receive a friendly text-only notice.
- **Rate limiting / audit logs:** Not yet implemented.
- **Live external API testing:** Automated tests mock Gemini, Telegram, and Meta Graph API calls.

---

## Security Considerations

- Never commit `.env` or share API keys, bot tokens, app secrets, or DB passwords.
- PostgreSQL in `docker-compose.yml` is bound to an internal bridge network and is not exposed on the host.
- The container runs as a non-root user (`appuser`).
- Clinic API keys are hashed with SHA-256 and compared in constant time (`hmac.compare_digest`).
- Set `DEBUG=false` and `ENVIRONMENT=production` in production deployments.
