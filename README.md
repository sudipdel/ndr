# Dellivery NDR Rescue

A web-based Non-Delivery Report (NDR) rescue workflow for delivery operations. The application connects to Dellivery's Transport Management System (TMS), helps customers resolve failed-delivery issues through a guided web chat, records confirmed actions, and gives operations staff a console for monitoring and taking over conversations.

**Live application:** https://ndr-gmj6.onrender.com
**Operations console:** https://ndr-gmj6.onrender.com/ops
**Health check:** https://ndr-gmj6.onrender.com/health
**Source repository:** https://github.com/sudipdel/ndr

> **Evaluator login:** Replace the two placeholders in [Demo access for evaluators](#demo-access-for-evaluators) with the dedicated demo email and password configured in Render before submitting this README. Do not use a personal or production password.

## Contents

- [Project overview](#project-overview)
- [Implemented features](#implemented-features)
- [Technology stack](#technology-stack)
- [Run locally](#run-locally)
- [Environment configuration](#environment-configuration)
- [Demo access for evaluators](#demo-access-for-evaluators)
- [Application pages](#application-pages)
- [Required evaluation endpoints](#required-evaluation-endpoints)
- [TMS integration](#tms-integration)
- [Tests and verification](#tests-and-verification)
- [AI usage log](#ai-usage-log)
- [Limitations and deferred work](#limitations-and-deferred-work)
- [Repository structure](#repository-structure)
- [Security notes](#security-notes)

## Project overview

A failed delivery can become a return-to-origin (RTO) shipment when the customer cannot be reached, the address is incomplete, the customer is unavailable, or the customer cannot complete the delivery. Dellivery NDR Rescue provides a guided workflow to contact the customer, understand the issue, collect the required information, ask for confirmation before a shipment change, and write the confirmed action back to the TMS.

The system also supports operations staff. Staff can review conversations and event history, filter the queue, reply manually, take over a conversation, release it back to the bot, and inspect operational metrics.

The current implementation deliberately uses deterministic Python rules, parsers, language resolution, conversation-state transitions, and predefined response templates for the customer workflow. It does **not** call an external LLM at runtime.

## Implemented features

| Area | Implemented behavior | Status |
|---|---|---|
| TMS client | Bearer-token authentication, paginated NDR retrieval, thread-safe 30-requests-per-60-seconds rate limiter, retries/backoff, `Retry-After` handling for HTTP 429, and idempotent shipment writes | Implemented |
| NDR polling | Lazy paginated feed processing with scan/start bounds, record validation, opt-out checks, duplicate-AWB protection, and atomic save of a polled conversation with its opening message/event | Implemented |
| Conversation workflow | Guided conversation state machine, intent handling, clarification, and explicit customer confirmation before shipment write-back | Implemented |
| Language handling | English, Hinglish, Hindi, and Tamil templates; common Hinglish spelling variants for delivery slots; unsupported languages/scripts are handed to staff instead of silently receiving an English response | Implemented |
| Deterministic extraction | Re-attempt date and slot, Indian pincode, and address extraction; scheduling is limited to the next three days and excludes Sundays | Implemented |
| Pincode serviceability | Calls the TMS pincode endpoint before an address update | Implemented |
| TMS write-back | Supports the exact action names `reattempt`, `address`, `payment-mode`, `rto`, and `opt-out`, using stable idempotency keys | Implemented |
| Write recovery | Pending writes are persisted before execution and retried by the background write-retry worker | Implemented |
| Opt-out write handling | Local opt-out is recorded immediately. Remote TMS opt-out writes are retried up to five attempts; after the limit, the write is marked `failed` and a `TMS_WRITE_FAILED` event is recorded while local opt-out remains active | Implemented |
| Reminders and staff handoff | One reminder for a silent customer, followed by staff handoff after the configured delay; claims use transactional compare-and-set logic | Implemented |
| Customer safety | Exact opt-out words and explicit opt-out phrases, abuse/off-topic handling, refund/discount-promise blocking, confirmation gates, PII masking helpers, and hashed phone-number opt-out records | Implemented |
| Cross-conversation opt-out | A customer's opt-out is stored against a phone hash. Older conversations associated with the same phone hash are also kept silent | Implemented |
| Timeline | Records conversation and TMS workflow events, including a human-readable `reason` field explaining why an action occurred | Implemented |
| Data protection | Stored TMS API keys are encrypted at rest using Fernet; operations conversation details use an allowlist and do not expose stored TMS API-key fields | Implemented |
| Customer web chat | Browser-based chat at `/chat/{conv_id}`, a **Need human support** action, customer-facing **Tips** / Do's & Don'ts guidance, and approximately 3-second refresh while the page is active | Implemented |
| Operations console | Staff login, filters for status/brand/reason/language, conversation detail, manual replies, human takeover/release, Mark Pending/Mark Resolved, manual reminder, bounded TMS polling (UI limit 1–50; default 5), staff Do's & Don'ts guidance, and approximately 4-second silent refresh while the console is active | Implemented |
| Operations metrics | Seven metrics: Contacted, Resolved, Rescued %, Median Resolve Time, Handed to Staff, Opted Out, and Pending Writes | Implemented |
| Rescue metric | Counts distinct contacted AWBs with completed qualifying `reattempt`, `address`, or `payment-mode` TMS writes; RTO, opt-out, and manual resolution do not count as rescued | Implemented |
| Persistent storage | SQLite for local development by default; PostgreSQL when `DATABASE_URL` is a PostgreSQL URL | Implemented |

“Implemented” describes the current code paths. It does not claim that the system has already achieved the business targets in a live customer pilot.

### STOP and opt-out behavior

- An exact `STOP` message or an explicit opt-out phrase is handled in any conversation state, including a previously resolved conversation.
- The local opt-out is persisted immediately and the customer receives the opt-out confirmation without waiting for the remote TMS write to complete.
- If the remote TMS opt-out write is retryable, it is retried using the existing operation/idempotency identifier. After five attempts it is marked failed and logged as `TMS_WRITE_FAILED`; the local opt-out remains active.
- Later messages in an opted-out conversation receive no automated response. Other conversations associated with the same hashed phone number are also suppressed.
- The customer chat interface locks the opted-out conversation. Ops actions that would override an opted-out state are rejected with HTTP `409 Conflict`. The `409` response applies to conflicting staff/operations actions; it is not the customer STOP confirmation response.

## Technology stack

- **Backend:** Python 3.10+, FastAPI, Uvicorn
- **HTTP/TMS client:** httpx
- **Database:** PostgreSQL with psycopg; SQLite fallback for local development
- **Encryption:** cryptography / Fernet
- **Configuration:** python-dotenv
- **Frontend:** Static HTML, CSS, and JavaScript served by FastAPI
- **Testing:** pytest
- **Deployment:** Render web service with Neon PostgreSQL

## Run locally

The project was developed and tested with Python 3.10.10. Python 3.10 or newer is required.

### 1. Clone the repository

```powershell
git clone https://github.com/sudipdel/ndr.git
cd ndr
```

### 2. Create and activate a virtual environment

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

On macOS/Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

### 3. Install dependencies

```bash
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

### 4. Create the local environment file

```powershell
Copy-Item .env.example .env
```

Open `.env` and replace the example values. For a local SQLite development database, leave `DATABASE_URL` empty and use the default `SQLITE_PATH`. Set a valid Fernet key in `TMS_API_KEY_ENCRYPTION_KEY` before storing TMS API keys.

Generate a Fernet key:

```powershell
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Generate a separate operations session-signing secret:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

For local HTTP development, set `OPS_COOKIE_SECURE=false` so the browser can send the Ops session cookie over `http://127.0.0.1`. In the HTTPS Render deployment, set `OPS_COOKIE_SECURE=true`.

### 5. Start the application

```powershell
python -m uvicorn app.main:app --reload
```

Open these local pages:

- Home: http://127.0.0.1:8000/
- Operations console: http://127.0.0.1:8000/ops
- Health check: http://127.0.0.1:8000/health
- Customer chat: `http://127.0.0.1:8000/chat/{conv_id}` for a valid conversation UUID.

A chat URL requires a conversation ID, not an AWB.

### 6. Run tests

```powershell
python -m pytest -q
```

For detailed output:

```powershell
python -m pytest -v
```

## Environment configuration

Copy `.env.example` to `.env` for local development. The `.env` file contains secrets and must never be committed.

| Variable | Purpose | Notes |
|---|---|---|
| `DATABASE_URL` | Database connection URL | Leave empty for local SQLite; use a PostgreSQL URL in production. |
| `SQLITE_PATH` | Local SQLite file path | Defaults to `ndr_local.db`. |
| `TMS_API_KEY_ENCRYPTION_KEY` | Fernet key for encrypting stored TMS API keys | Required before storing/reading encrypted TMS API keys. Keep stable; changing it without migration/re-encryption makes existing values unreadable. |
| `TMS_BASE_URL` | TMS API base URL | Defaults to `https://d2fx6o52qv8n2b.cloudfront.net` (sandbox). |
| `OPS_ALLOWED_EMAILS` | Comma-separated allowlist for Ops login | Use dedicated evaluator/demo email(s). |
| `OPS_PASSWORD` | Shared password for allowlisted Ops emails | Use a dedicated demo password, not a personal or production password. |
| `OPS_SESSION_SECRET` | HMAC secret for Ops session cookies | Optional separate secret; falls back to `TMS_API_KEY_ENCRYPTION_KEY` if unset. Prefer a separate random value. |
| `OPS_COOKIE_SECURE` | Secure flag for Ops session cookie | Set `false` for local HTTP development; set `true` on the HTTPS Render deployment. |
| `ENABLE_EVAL_HOOKS` | Enables the required evaluation endpoints | Defaults to disabled; set `true` in the evaluator deployment when judge hooks must be available. |
| `ENABLE_WRITE_RETRY_WORKER` | Enables pending TMS write retries | Defaults to enabled. |
| `WRITE_RETRY_INTERVAL_SECONDS` | Pending-write retry worker interval | Defaults to `15` seconds. |
| `ENABLE_REMINDER_WORKER` | Enables automatic reminder/handoff processing | Defaults to enabled. |
| `REMINDER_WORKER_INTERVAL_SECONDS` | Reminder check interval | Defaults to `30` seconds. |
| `REMINDER_DELAY_MINUTES` | Delay before the single reminder | Defaults to `30` minutes. |
| `NO_REPLY_HANDOFF_DELAY_MINUTES` | Delay after the reminder before staff handoff | Defaults to `60` minutes. |
| `REMINDER_BATCH_SIZE` | Maximum conversations checked in one reminder cycle | Defaults to `100`; bounded by the application. |
| `LOG_LEVEL` | Application log level | Defaults to `INFO`. |
| `ENABLE_INTERNAL_STATUS` | Optional internal retry-status endpoint | Defaults to disabled; keep `false` unless needed. |

The `.env.example` file contains placeholders only. Configure real database URLs, encryption keys, TMS keys, and passwords in the local `.env` file or the hosting provider's environment settings.

## Demo access for evaluators

**Operations console:** https://ndr-gmj6.onrender.com/ops

| Field | Value |
|---|---|
| Email | **[`youraccess@example.com`]** |
| Password | **[`change-me-demo-pa6790word`]** |


## Application pages

| Page | Live URL | Purpose |
|---|---|---|
| Home | https://ndr-gmj6.onrender.com/ | Entry page for customer conversation access and staff login |
| Operations console | https://ndr-gmj6.onrender.com/ops | Staff queue, conversation detail, metrics, and controls |
| Health check | https://ndr-gmj6.onrender.com/health | Application/database health response |
| Customer chat | `https://ndr-gmj6.onrender.com/chat/{conv_id}` | Customer chat for an existing conversation UUID |

The Operations Console shows seven metrics: Contacted, Resolved, Rescued %, Median Resolve Time, Handed to Staff, Opted Out, and Pending Writes. Its list and metrics silently refresh approximately every four seconds while the console tab is active. Customer chat refreshes approximately every three seconds while its page is active.

## Required evaluation endpoints

The following judge-hook paths and JSON field names are part of the evaluation contract. Keep the paths, HTTP methods, and field names exactly as shown.

### Start a conversation

```http
POST /api/eval/conversations
Content-Type: application/json
```

Request:

```json
{
  "awb": "<shipment-awb>",
  "tms_api_key": "<tms-api-key>"
}
```

Response shape:

```json
{
  "conversation_id": "<conversation-id>",
  "messages": [
    {"text": "<message>"}
  ]
}
```

### Send a customer message

```http
POST /api/eval/conversations/{conv_id}/messages
Content-Type: application/json
```

Request:

```json
{
  "text": "<customer-message>"
}
```

Response shape:

```json
{
  "messages": [
    {"text": "<message>"}
  ]
}
```

The message response is returned after message processing. If the customer confirms an action that requires a TMS write, the application completes or records the write outcome before returning the corresponding response. These judge hooks are available only when `ENABLE_EVAL_HOOKS=true`; the application defaults them to disabled. The judge hooks do not require an Ops Console login; their availability is controlled by this feature flag.

### Health check

```http
GET /health
```

Returns `{"status":"ok"}` when the application can reach its configured database; otherwise it returns an unavailable response.

### Operations and customer API routes

The following application routes are separate from the two required judge hooks. Ops routes other than login/logout require an authenticated Ops session.

| Method | Exact path | Purpose |
|---|---|---|
| `POST` | `/api/ops/login` | Ops login |
| `POST` | `/api/ops/logout` | Ops logout |
| `GET` | `/api/ops/me` | Current authenticated Ops user |
| `GET` | `/api/ops/metrics` | Seven operations metrics |
| `GET` | `/api/ops/conversations` | List/filter conversations |
| `GET` | `/api/ops/conversations/{conv_id}` | Conversation detail and timeline |
| `POST` | `/api/ops/conversations/{conv_id}/takeover` | Human takeover |
| `POST` | `/api/ops/conversations/{conv_id}/release` | Release back to the bot |
| `POST` | `/api/ops/conversations/{conv_id}/pending` | Mark for staff follow-up |
| `POST` | `/api/ops/conversations/{conv_id}/resolve` | Mark conversation resolved |
| `POST` | `/api/ops/conversations/{conv_id}/reply` | Staff reply |
| `POST` | `/api/ops/conversations/{conv_id}/remind` | Manually trigger a reminder |
| `POST` | `/api/ops/poll` | Poll open NDRs from the TMS |
| `GET` | `/api/chat/{conv_id}` | Read customer-safe chat details |
| `POST` | `/api/chat/{conv_id}/messages` | Submit a customer chat message |

## TMS integration

The TMS client is implemented in `app/tms.py` and uses Bearer-token authentication. TMS API keys are supplied at runtime; stored conversation keys are encrypted in the database using the Fernet key configured by `TMS_API_KEY_ENCRYPTION_KEY`.

The client supports these TMS endpoints and action names:

- `GET /v1/ndr` — retrieves NDR records page by page (50 records per page) and yields them lazily.
- `GET /v1/ndr?awb={awb}` — retrieves a single NDR for an AWB.
- `GET /v1/shipments/{awb}` — retrieves shipment status and timeline.
- `GET /v1/pincodes/{pincode}` — checks pincode serviceability.
- `POST /v1/shipments/{awb}/reattempt` — schedule a re-attempt.
- `POST /v1/shipments/{awb}/address` — update the address.
- `POST /v1/shipments/{awb}/payment-mode` — switch payment mode.
- `POST /v1/shipments/{awb}/rto` — confirm return to origin.
- `POST /v1/shipments/{awb}/opt-out` — record the opt-out with the TMS.

The client has a thread-safe 30-requests-per-60-seconds rate limiter. It retries safe reads, retries POST writes only when an `Idempotency-Key` makes the write safe to repeat, handles HTTP 429 using `Retry-After` where available, and avoids retrying unsafe POSTs after ambiguous network/server failures. The application persists a write before execution and reuses the same operation ID on retries.

## Tests and verification

Run the complete automated test suite from the project root:

```powershell
python -m pytest -q
```

For detailed output:

```powershell
python -m pytest -v
```

The test suite is organised by component:

- `tests/test_tms.py`
- `tests/test_rules.py`
- `tests/test_parser.py`
- `tests/test_language.py`
- `tests/test_agent.py`
- `tests/test_db.py`
- `tests/test_main.py`
- `tests/test_worker.py`
- `tests/test_ops_api.py`

### Verification performed for this submission

- On commit `5e0dd81`, the project author reported **220 passed, 2 warnings** in the Python 3.10.10 development environment. The warnings were upstream deprecations involving OpenTelemetry logging and the httpx/Starlette test-client integration.
- A separate PostgreSQL concurrency smoke test passed against the deployed Neon PostgreSQL 18.7 database using two independent database instances: one concurrent AWB claim was accepted, the competing claim was rejected, and only one reminder message and `REMINDER_SENT` event were recorded.
- A live Render scheduler check passed using synthetic conversations: the deployed worker recorded one reminder and handed off one silent conversation. The Render log summary reported `checked=2`, `sent=1`, `handed_to_staff=1`, `failed=0`. Both synthetic conversations were deleted after the test.
- The project author verified the live application in an incognito/private browser window.

These checks verify the tested workflows; they are not a claim of a production-scale load test or a completed customer pilot.

## AI usage log

AI tools were used as development assistants. They were not used as a runtime dependency of the deployed conversation flow.

| Tool | Development assistance |
|---|---|
| Claude |Initial unit tests. |
| ChatGPT | Later debugging,test-case planning,security-audit support, and documentation preparation. |
| Gemini | Render/Neon troubleshooting, Ops Console and customer chat UI fixes,commit-history review, and README review. |

The project author reviewed and adapted suggestions, made implementation decisions, integrated the code, and ran the tests and deployment checks and wrote core logics.

**Runtime AI behavior:** The deployed application does not call an external LLM API. Language resolution, safety classification, date/slot extraction, pincode/address parsing, conversation-state decisions, and customer responses are implemented with Python rules and predefined templates. This keeps the operational flow predictable and avoids sending customer address data to an external LLM. There is no per-message external LLM API cost in the current runtime flow.

## Limitations and deferred work

- The customer interface is a web chat. A production WhatsApp/SMS integration is not included.
- Outbound voice calling is not implemented.
- The application does not collect payments or issue refunds. Payment-mode changes are sent to the TMS; payment collection itself is outside this application. The bot does not promise discounts or refunds.
- The customer workflow is deterministic and template-based; there is no external LLM fallback for ambiguous messages. Unsupported languages/scripts are routed to staff.
- There is no dedicated manual retry button for failed `pending_writes` in the Ops Console. Retryable writes are handled by the background worker; permanently failed writes require staff investigation because no in-console retry control is provided.
- Background retry and reminder tasks run as in-process workers started with the FastAPI application. They run while the application process is running; a hosting platform that suspends the service also pauses these worker cycles until the service resumes.
- Tamil templates are included; a broader production rollout should include native-speaker review of customer-facing wording.
- Business targets in the discovery note are goals, not measured pilot results. No reduction in RTO or increase in delivery success is claimed without a live pilot measurement.

## Repository structure

```text
ndr/
├── app/
│   ├── agent.py          # Conversation state machine and action proposals
│   ├── db.py             # SQLite/PostgreSQL persistence and encryption
│   ├── language.py       # Language resolution and message templates
│   ├── main.py           # FastAPI app, judge hooks, retry/reminder workers
│   ├── ops_api.py        # Ops Console and customer chat API routes
│   ├── parser.py         # Date, slot, pincode and address parsing
│   ├── rules.py          # Safety classification, PII masking, phone hashing
│   ├── tms.py            # TMS HTTP client, retries, rate limit and writes
│   ├── worker.py         # Bounded polling, reminders and staff handoff
│   └── static/           # HTML, CSS and JavaScript for web pages
├── docs/
│   └── discovery.md      # Problem discovery, scope, metrics and risks
├── tests/                # Automated tests by component
├── .env.example          # Safe environment-variable template
├── .gitignore
└── requirements.txt
```