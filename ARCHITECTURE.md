# Dellivery NDR Rescue — Architecture

This document describes the implementation in the current application source. It distinguishes the deployed workflow from optional integrations and future work. The architecture is intentionally a small FastAPI application with a deterministic conversation engine, a relational persistence layer, a TMS adapter, and static browser interfaces.

## 1. System overview

Dellivery NDR Rescue helps resolve a failed-delivery report before a shipment is returned to origin. It reads NDR information from Dellivery's Transport Management System (TMS), guides the customer through a web conversation, waits for explicit confirmation before ordinary shipment changes, records the TMS result, and gives operations staff a console for supervision and takeover.

The customer conversation engine is deterministic. It uses Python safety rules, language detection, parsers, a state machine, and predefined templates. **No external LLM is called at runtime.**

### High-level component diagram

```mermaid
flowchart TB
    subgraph Users[Users]
        Customer[Customer browser]
        Staff[Operations staff browser]
        Evaluator[Evaluation system]
    end

    subgraph App[FastAPI application]
        Pages[Static HTML / CSS / JavaScript]
        OpsAPI[Ops API and signed-session checks]
        ChatAPI[Customer chat API]
        EvalAPI[Evaluation hooks]
        Agent[Deterministic conversation agent]
        Rules[Safety rules and PII utilities]
        Language[Language detection and templates]
        Parser[Date, slot, pincode and address parsers]
        TMS[TMSClient and per-key rate limiter]
        Worker[Process-local background worker thread]
        DBAdapter[Database adapter]
    end

    subgraph Storage[Persistence]
        PostgreSQL[(Neon PostgreSQL in production)]
        SQLite[(SQLite for local development)]
    end

    TMSSystem["Dellivery TMS API"]

    Customer --> Pages
    Staff --> Pages
    Evaluator --> EvalAPI
    Pages --> OpsAPI
    Pages --> ChatAPI
    OpsAPI --> TMS
    OpsAPI --> DBAdapter
    ChatAPI --> Agent
    EvalAPI --> Agent
    Agent --> Rules
    Agent --> Language
    Agent --> Parser
    Agent --> DBAdapter
    Agent --> TMS
    TMS <--> TMSSystem
    Worker --> DBAdapter
    Worker --> TMS
    DBAdapter --> PostgreSQL
    DBAdapter --> SQLite
```

The database adapter selects PostgreSQL when `DATABASE_URL` begins with `postgres://` or `postgresql://`. Otherwise, it uses SQLite, with `SQLITE_PATH` defaulting to `ndr_local.db`.

## 2. Main request and processing flows

### 2.1 Start a conversation from an evaluation hook

1. The evaluator calls `POST /api/eval/conversations` with `awb` and `tms_api_key`.
2. The route is available only when `ENABLE_EVAL_HOOKS=true`.
3. The backend creates or reuses a cached `TMSClient` for that API key and retrieves the NDR for the AWB.
4. The backend extracts shipment and customer context, hashes a valid phone number for opt-out lookup, and checks whether the customer has previously opted out.
5. If the phone hash is already opted out, the conversation is persisted in an opted-out state and no opening message is returned.
6. Otherwise, `start_conversation()` produces the initial state and opening reply. The backend stores the conversation, opening message, and timeline event.
7. The response contains `conversation_id` and `messages` in the judge-required shape.

Evaluation-hook sessions intentionally use `enforce_awb_unique=False`. This permits isolated evaluator conversations for the same AWB. Automatic NDR polling uses the separate atomic AWB-claim path described below.

### 2.2 Start conversations from the Ops Console polling action

Polling is initiated by an authenticated staff member through `POST /api/ops/poll`; it is not a continuously running TMS polling loop.

1. The Ops API accepts the TMS API key and a bounded `limit` (default 10; allowed range 1–50).
2. `TMSClient.ndr_events(status="open")` yields records page by page, 50 records per page.
3. `poll_open_ndrs()` validates each record and stops when it reaches the requested number of new conversations or its scan bound (default 200 records).
4. It skips invalid records, existing AWBs, and customers whose normalized phone hash is already opted out.
5. For a new AWB, `_save_polled_conversation_atomic()` creates the conversation, claims the AWB, and writes the opening message and first timeline event in one database transaction.
6. If another poller wins the AWB claim first, the competing transaction rolls back and the record is counted as an existing conversation rather than creating a duplicate.

The `conversation_awb_claims` table enforces one polling-created conversation owner per AWB. The schema initialization backfills claims for existing data by choosing the oldest conversation for each AWB. Existing duplicate conversation history is preserved; it is not automatically deleted or merged.

### 2.3 Customer conversation and deterministic decision flow

The evaluation message endpoint and browser chat endpoint both pass customer text to the same message-processing path. A per-conversation in-process lock prevents two messages for the same conversation from being processed simultaneously within one application process.

```mermaid
flowchart TD
    Input[Customer message] --> OptOut{Explicit STOP / opt-out?}
    OptOut -- Yes --> LocalOptOut[Persist local opt-out and pending TMS write]
    LocalOptOut --> Confirm[Send opt-out confirmation]
    Confirm --> Retry[Retry remote TMS opt-out in background]

    OptOut -- No --> Guard{Terminal, opted-out, or pending-write guard}
    Guard -- Suppress / wait --> SafeReply[No automated reply or recovery response]
    Guard -- Continue --> Safety[Safety classification]
    Safety --> Lang[Resolve supported language]
    Lang --> Parse[Parse intent and required details]
    Parse --> NeedInfo{Details missing or unclear?}
    NeedInfo -- Yes --> Clarify[Ask a clarification using a template]
    NeedInfo -- No --> Proposal[Build proposed shipment action]
    Proposal --> Ask[Show action summary and ask for confirmation]
    Ask --> CustomerConfirm{Explicit confirmation?}
    CustomerConfirm -- No --> Revise[Revise proposal or clarify]
    CustomerConfirm -- Yes --> Save[Persist write, state, and idempotency ID]
    Save --> TMSWrite[Call TMS with Idempotency-Key]
    TMSWrite --> Result{TMS result}
    Result -- Success --> Done[Mark write done and resolve conversation]
    Result -- Retryable failure --> Pending[Keep write pending; retry same operation]
    Result -- Permanent failure --> Staff[Hand conversation to staff]
```

The ordinary shipment actions are proposed by the agent but executed by the backend. The agent module does not call `TMSClient.write()` itself. The backend persists a pending write before making the external request and calls `complete_tms_write()` after the outcome is known.

The customer's explicit opt-out is a special case: the local opt-out is saved immediately and the customer receives a confirmation without waiting for the remote TMS opt-out write. The remote write is retried separately. If it reaches the five-attempt limit or is permanently rejected, the write is marked failed and the local opt-out remains active.

### 2.4 TMS write lifecycle and idempotency

1. After customer confirmation, the backend uses the confirming customer-message ID as the stable operation ID (`op_id`).
2. `Database.save_pending_write()` atomically inserts the pending `writes` row and updates the conversation state. For opt-out, it also inserts the phone hash into `opt_outs` in the same transaction.
3. The backend calls `TMSClient.write()` with the AWB, action, body, and original operation ID.
4. The client generates an `Idempotency-Key` from the AWB, action, and operation ID. Retries reuse the same operation ID.
5. On success, `Database.finish_write()` updates the write status and conversation state in one transaction. A `TMS_WRITE_DONE` event is recorded and the customer success reply is appended for non-opt-out actions.
6. Retryable failures leave the write pending. The background worker retries pending records. Permanent failures are marked failed and the conversation is routed to staff.

This design separates the durable local record of an intended operation from the outcome reported by the TMS. A pending database row is not treated as proof that the remote shipment update succeeded.

### 2.5 Background work

The FastAPI lifespan starts one process-local daemon thread through `start_retry_worker()`. Its loop has two responsibilities:

- **Pending TMS write retry:** when `ENABLE_WRITE_RETRY_WORKER=true`, inspect pending writes and attempt recovery at the configured `WRITE_RETRY_INTERVAL_SECONDS` (default 15 seconds).
- **Reminder and no-reply handoff:** when `ENABLE_REMINDER_WORKER=true`, call `process_due_reminders()` at `REMINDER_WORKER_INTERVAL_SECONDS` (default 30 seconds), processing at most `REMINDER_BATCH_SIZE` conversations (default 100, maximum 500).

For a customer who has not replied, the reminder processor sends at most one language-specific reminder after `REMINDER_DELAY_MINUTES` (default 30). If the customer remains silent for `NO_REPLY_HANDOFF_DELAY_MINUTES` (default 60) after the reminder, it hands the conversation to staff.

Reminder claims use a compare-and-set transaction: the stored conversation state is checked and conditionally updated, and the reminder message plus `REMINDER_SENT` event are inserted in the same transaction. The handoff path also conditionally updates the conversation and inserts `NO_REPLY_HANDOFF` in one transaction. This prevents two competing workers from both recording the same reminder or handoff when they race against the same database state.

The worker runs inside the web-service process. It is not a separate queue service. On a hosting plan where the web process sleeps or is stopped, its in-process scheduled work does not run until the process is active again.

## 3. Persistence model

The application uses a small SQL schema managed by `Database.init_schema()`. SQLite and PostgreSQL use the same logical tables. JSON workflow state and write bodies are serialized into text columns for portability.

### Entity relationship diagram

```mermaid
erDiagram
    CONVERSATIONS ||--o{ MESSAGES : contains
    CONVERSATIONS ||--o{ WRITES : has
    CONVERSATIONS ||--o{ EVENTS : records
    CONVERSATIONS ||--o| CONVERSATION_AWB_CLAIMS : owns

    CONVERSATIONS {
        text id PK
        text awb
        text brand
        text reason_code
        text language
        text status
        text state_json
        text tms_api_key_enc
        text phone_hash
        text created_at
        text updated_at
    }

    CONVERSATION_AWB_CLAIMS {
        text awb PK
        text conversation_id FK,UK
        text created_at
    }

    MESSAGES {
        text id PK
        text conversation_id FK
        text role
        text text
        text created_at
    }

    WRITES {
        text id PK
        text conversation_id FK
        text awb
        text action
        text body_json
        text op_id UK
        text status
        integer attempts
        text last_error
        text created_at
        text updated_at
    }

    EVENTS {
        text id PK
        text conversation_id FK
        text awb
        text event_type
        text detail
        text reason
        text created_at
    }

    OPT_OUTS {
        text phone_hash PK
        text created_at
    }
```

`opt_outs` is keyed by a phone hash and is logically independent of a single conversation: one opt-out suppresses later contact for the same normalized phone number across conversations.

### Tables and responsibilities

| Table | Purpose | Important fields and constraints |
|---|---|---|
| `conversations` | One customer conversation/session for an AWB | Primary key `id`; stores brand, NDR reason, language, status, serialized state, encrypted TMS API key, phone hash, and timestamps. |
| `conversation_awb_claims` | Atomic AWB ownership for automatic polling | `awb` is the primary key; `conversation_id` is unique and references `conversations(id)`. It prevents concurrent pollers from creating duplicate polling conversations. |
| `messages` | Conversation transcript | Foreign key to conversation with `ON DELETE CASCADE`; stores role, text, and creation time. Roles include customer, agent, and staff. |
| `writes` | Durable TMS operation queue and result | Unique `op_id`; stores action, JSON body, pending/done/failed status, attempt count, last error, and timestamps. |
| `events` | Per-conversation operational timeline | Stores event type, detail, human-readable reason, AWB, and timestamp. |
| `opt_outs` | Persistent customer opt-out registry | SHA-256 hash of a normalized Indian mobile number is the primary key; raw phone number is not stored in this table. |

Foreign-key relationships from `messages`, `writes`, `events`, and `conversation_awb_claims` to `conversations` use cascading deletion. The schema also creates indexes for message/event chronology, pending-write lookup, writes by conversation, and conversation status.

### Conversation state

`conversations.state_json` holds the workflow state needed by the deterministic agent. It includes the current state/status, selected language, collected draft details, proposed action, clarification state, and reminder/handoff metadata where applicable. It is stored as serialized JSON text rather than a separate set of columns for each state-machine field.

### Write states

- `pending`: the operation is durably recorded but has not yet been confirmed complete by the TMS.
- `done`: the TMS request succeeded and the local conversation/write records were finalized.
- `failed`: the operation reached a permanent failure or retry limit and requires staff visibility or follow-up.

The same `op_id` cannot be reused for a different conversation, action, or body; the database checks that an existing operation ID matches its original request.

## 4. TMS integration boundary

`app/tms.py` contains the `TMSClient` adapter. The backend passes the TMS API key to a cached client; the client uses Bearer authentication and a thread-safe rolling rate limiter of 30 requests per 60 seconds per client/API key.

### TMS client methods and read operations

The `TMSClient` exposes these implementation method names: `ndr_events(status="open")`, `single_ndr(awb)`, `shipment(awb)`, `pincode(pincode)`, `write(awb, action, body, op_id)`, and `create_sandbox_ndr(...)`.

The corresponding read operations include:

- `GET /v1/ndr` — open NDR feed, paginated with 50 records per page.
- `GET /v1/shipments/{awb}` — shipment status and timeline.
- `GET /v1/pincodes/{pincode}` — pincode serviceability.

### Supported write actions

The action names below are part of the TMS contract and must remain exact:

- `reattempt`
- `address`
- `payment-mode`
- `rto`
- `opt-out`

They are sent to `POST /v1/shipments/{awb}/{action}` with an `Idempotency-Key` header.

### Retry policy

- GET/HEAD/OPTIONS calls are safe to retry.
- POST calls are retried only when an idempotency key makes the operation safe to repeat.
- The client allows up to five attempts.
- HTTP 429 responses honor `Retry-After` when supplied; otherwise the backoff is used.
- Temporary 5xx responses are retried only for retry-safe operations.
- Other 4xx responses are treated as permanent client errors.
- A transport failure during an unsafe POST is treated as an unknown outcome and is not blindly retried.

The application keeps one `TMSClient` per API key in its process so the client's rate limiter is reused for that key. This limiter is process-local, not a distributed quota coordinator across multiple application replicas.

## 5. API and browser interfaces

### Pages

| Page | Route | Purpose |
|---|---|---|
| Home | `GET /` | Entry page for customer conversation access and staff login. |
| Ops Console | `GET /ops` | Staff queue and controls. |
| Customer chat | `GET /chat/{conv_id}` | Browser interface for an existing conversation UUID. |
| Health | `GET /health` | Checks database connectivity and returns `{"status":"ok"}` when available. |

### Required evaluation endpoints

These paths and methods are fixed evaluation contracts. Do not rename them:

- `POST /api/eval/conversations` — request fields: `awb`, `tms_api_key`; response fields: `conversation_id`, `messages`.
- `POST /api/eval/conversations/{conv_id}/messages` — request field: `text`; response field: `messages`.

Both are gated by `ENABLE_EVAL_HOOKS`. When the flag is false, they return 404.

### Operations API

All operations endpoints other than login/logout require a valid Ops session cookie.

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/ops/login` | Verify allowlisted email and shared Ops password; issue signed session cookie. |
| `POST` | `/api/ops/logout` | Clear Ops session cookie. |
| `GET` | `/api/ops/me` | Return the authenticated staff identity. |
| `GET` | `/api/ops/metrics` | Return seven aggregate operational metrics. |
| `GET` | `/api/ops/conversations` | List conversations with status, brand, reason, language, and AWB query filters. |
| `GET` | `/api/ops/conversations/{conv_id}` | Return allowlisted conversation, message, event, and write details. |
| `POST` | `/api/ops/conversations/{conv_id}/takeover` | Pause bot handling and assign the conversation to staff. |
| `POST` | `/api/ops/conversations/{conv_id}/release` | Return a staff-owned conversation to bot handling. |
| `POST` | `/api/ops/conversations/{conv_id}/pending` | Mark a conversation as pending staff follow-up. |
| `POST` | `/api/ops/conversations/{conv_id}/resolve` | Mark a conversation resolved by staff. |
| `POST` | `/api/ops/conversations/{conv_id}/reply` | Append a staff message. |
| `POST` | `/api/ops/conversations/{conv_id}/remind` | Force the reminder workflow for a conversation. |
| `POST` | `/api/ops/poll` | Poll a bounded batch of open NDRs from TMS. |

### Customer chat API

- `GET /api/chat/{conv_id}` — retrieve customer-safe conversation metadata and messages.
- `POST /api/chat/{conv_id}/messages` — submit a customer message to the shared message-processing path.

Customer chat does not use the Ops login. The conversation UUID is the reference needed to open a chat; treat a customer chat URL as private. Ops details are assembled using an explicit allowlist and do not include stored TMS API-key fields.

### Ops authentication

- `OPS_ALLOWED_EMAILS` is a comma-separated email allowlist.
- `OPS_PASSWORD` is the shared password checked by the server.
- Successful login creates a signed HMAC-SHA256 token in an HttpOnly cookie.
- The cookie lifetime is 12 hours and uses `SameSite=Lax`; its `Secure` flag is controlled by `OPS_COOKIE_SECURE`.
- `OPS_SESSION_SECRET` is preferred for signing. If it is absent, the implementation falls back to `TMS_API_KEY_ENCRYPTION_KEY`.

Use a separate random session secret in production. Use HTTPS and set `OPS_COOKIE_SECURE=true` in the deployed environment.

## 6. Safety and data protection

- **Confirmation gate:** ordinary shipment changes are not written to the TMS until the customer explicitly confirms the proposed action.
- **Opt-out:** explicit STOP/opt-out is recognized across conversation states. The phone hash is stored in `opt_outs`, the local conversation is suppressed immediately, and related older conversations with the same hash remain silent.
- **Phone hashing:** `hash_phone()` normalizes an Indian mobile number and stores its SHA-256 digest for opt-out matching.
- **TMS key encryption:** TMS API keys stored with conversations are encrypted using Fernet in `tms_api_key_enc`. The encryption key must remain stable unless stored values are deliberately migrated/re-encrypted.
- **Ops response allowlist:** the conversation detail builder selects safe fields and does not return `tms_api_key` or `tms_api_key_enc`.
- **Operational logging:** the worker's safe-log helper only emits an allowlist of operational fields rather than arbitrary customer data.
- **PII helper:** `mask_pii()` is implemented and unit-tested as a utility for masking known addresses, phones, emails, and names. It is not an external-LLM prompt pipeline; no LLM service is invoked at runtime.
- **Promise control:** responses are selected from templates and the workflow does not promise refunds or discounts.

## 7. Operational metrics

`GET /api/ops/metrics` returns:

- `contacted`: distinct AWBs represented by conversations.
- `resolved`: distinct AWBs with a conversation status of `resolved` or `closed`.
- `rescued_pct`: distinct contacted AWBs with at least one completed (`done`) `reattempt`, `address`, or `payment-mode` write divided by distinct contacted AWBs.
- `median_time_to_resolve_minutes`: median per-AWB elapsed time from the earliest conversation creation to the earliest resolved/closed update for that AWB.
- `handed_to_staff`: distinct AWBs in `human_takeover` or `handed_to_staff` status.
- `opted_out`: distinct AWBs with a conversation in `opted_out` status.
- `pending_writes`: count of write records whose status is `pending`.

These are operational counters based on application records. They are not independently audited pilot outcomes and do not prove the business targets in the competition brief have been achieved.

## 8. Technology and key trade-offs

| Choice | Why it is used | Trade-off / boundary |
|---|---|---|
| FastAPI with synchronous route handlers | Small Python API surface and simple integration with the synchronous TMS client/database adapter. | Synchronous work occupies a request thread while external calls run; this is a compact application, not an async high-throughput service. |
| Deterministic rules, parser, state machine, and templates | Predictable actions, auditable decisions, low runtime cost, and reduced risk of invented shipment promises. | Less flexible than an LLM for unusual free-form customer messages; unsupported/unclear input is clarified or handed to staff. |
| `httpx` TMS adapter | Centralizes Bearer auth, pagination, rate limiting, retry decisions, and idempotent writes. | Rate limiter and client cache are process-local; a distributed deployment needs coordinated rate limiting if several replicas share one API key. |
| SQLite locally and PostgreSQL in production | Lightweight local setup with a production relational database. | Both use the same logical schema, but production migrations and concurrency should be verified against PostgreSQL, not inferred from SQLite-only tests. |
| JSON text for workflow state and write bodies | Keeps the schema portable between SQLite and PostgreSQL and allows state-machine evolution without many columns. | Individual state fields are not independently constrained/queried by the relational schema. |
| One in-process daemon worker thread | Avoids adding a separate queue or worker service for the current scope. | Work runs only while the web process is alive; multiple replicas start process-local workers, so database CAS and TMS idempotency remain important. |
| Static HTML/CSS/JavaScript frontend | No separate frontend build pipeline; served directly by FastAPI. | Browser interfaces use periodic polling (chat about 3 seconds; Ops about 4 seconds) rather than WebSockets or push events. |
| Signed cookie with allowlisted email/shared password | Provides a simple staff login without a separate identity provider. | Not an enterprise identity system; use dedicated credentials, HTTPS, a separate session secret, and rotate demo credentials after evaluation. |

## 9. Known limitations and scope boundaries

- Customer interaction is through the web chat. WhatsApp, SMS, and outbound voice calling are not implemented.
- There is no runtime LLM fallback or model-based generation. The conversation workflow is deterministic.
- Payment collection and refund/discount processing are outside the application.
- NDR polling is initiated by the Ops Console action; the background worker handles write retries and reminder/handoff processing.
- The reminder and write-retry workers are in-process background threads, not a separate durable queue service. A sleeping/stopped host process cannot run scheduled work during that period.
- External channel delivery guarantees (for example, exactly-once WhatsApp/SMS delivery) are not implemented. The current chat and reminder messages are persisted in the application's database and presented through the web chat.
- The customer chat API uses the conversation UUID rather than a customer login. Treat the URL as private and avoid exposing it unnecessarily.
- A manual retry workflow for failed writes is not implemented as a dedicated staff control. Failed writes remain visible in conversation/write details for operational review.

## 10. Source-code map

| Path | Responsibility |
|---|---|
| `app/main.py` | FastAPI application, evaluation hooks, shared customer-message processing, durable TMS write execution, pending-write retry worker, and page routes. |
| `app/agent.py` | Deterministic conversation state machine, action proposals, confirmation handling, and TMS write completion state transitions. |
| `app/rules.py` | Safety classification, PII masking utility, and normalized phone hashing. |
| `app/language.py` | Language detection/resolution, supported language handling, and predefined response templates. |
| `app/parser.py` | Deterministic reattempt date/slot, pincode, address, and serviceability parsing helpers. |
| `app/tms.py` | TMS HTTP client, rate limiter, pagination, retry policy, shipment reads, pincode checks, and idempotent write methods. |
| `app/db.py` | SQLite/PostgreSQL adapter, schema creation/migrations, transactions, encryption, conversation/message/event/write persistence, AWB claims, and opt-out storage. |
| `app/worker.py` | Bounded NDR polling, transactional reminder and handoff claims, reminder processing, and Ops-safe conversation-detail builder. |
| `app/ops_api.py` | Ops authentication, metrics, conversation filters/details, staff controls, manual polling, and customer chat API routes. |
| `app/static/` | Static home, Ops Console, and customer chat HTML/CSS/JavaScript. |
| `docs/discovery.md` | Discovery note and initial problem/workflow framing. |
| `tests/` | Automated tests for TMS, rules, parsing, language, agent, database, main API, Ops API, and worker workflows. |

## 11. Configuration reference

The complete placeholder template is maintained in `.env.example`. Important settings include:

- `TMS_BASE_URL`, `DATABASE_URL`, `SQLITE_PATH`
- `TMS_API_KEY_ENCRYPTION_KEY`
- `OPS_ALLOWED_EMAILS`, `OPS_PASSWORD`, `OPS_SESSION_SECRET`, `OPS_COOKIE_SECURE`
- `ENABLE_EVAL_HOOKS`
- `ENABLE_WRITE_RETRY_WORKER`, `WRITE_RETRY_INTERVAL_SECONDS`
- `ENABLE_REMINDER_WORKER`, `REMINDER_WORKER_INTERVAL_SECONDS`, `REMINDER_DELAY_MINUTES`, `NO_REPLY_HANDOFF_DELAY_MINUTES`, `REMINDER_BATCH_SIZE`
- `LOG_LEVEL`, `ENABLE_INTERNAL_STATUS`

Keep real values in local `.env` files or hosting-provider environment settings. Do not commit `.env`, database credentials, TMS keys, Fernet keys, session secrets, or passwords.
