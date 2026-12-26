"""Step 9 workflows for Dellivery NDR Rescue.

Responsibilities:
1. Lazy, bounded polling of open NDRs.
2. Validate external TMS records before processing.
3. Suppress opted-out customers.
4. Create conversations and timeline records.
5. Send at most one reminder using an atomic CAS claim.
6. Hand silent conversations to staff after the configured window.
7. Return an Ops-safe conversation detail representation.

Important:
- Database operations use the existing Database interface.
- Reminder claiming and recording are transactional.
- External message delivery still requires an idempotent provider
  or a transactional outbox for true delivery guarantees.
"""

from __future__ import annotations

import json
import logging
import uuid

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator

from app.db import Database, DuplicateAWBError
from app.language import normalize_language
from app.rules import hash_phone


logger = logging.getLogger("ndr.worker")


# ---------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------

DEFAULT_POLL_LIMIT = 20
DEFAULT_MAX_SCANNED = 200
DEFAULT_REMINDER_DELAY = 30
DEFAULT_HANDOFF_DELAY = 60
DEFAULT_REMINDER_BATCH = 100

MAX_POLL_LIMIT = 200
MAX_SCAN_LIMIT = 2000
MAX_REMINDER_BATCH = 500

ALLOWED_STATUSES = {"waiting_for_reply"}

ALLOWED_ACTIONS = {
    "reminder_sent",
    "handed_to_staff",
    "skipped",
    "not_due",
    "already_reminded",
    "not_found",
}

REMINDER_TEMPLATES = {
    "english": (
        "Friendly reminder: we still need your preferred delivery date/slot "
        "or updated address for your order. Please reply whenever convenient."
    ),
    "hinglish": (
        "Ek gentle reminder: aapke order ki delivery date/slot ya updated "
        "address ka intezaar hai. Jab convenient ho, please reply kar dein."
    ),
    "hindi": (
        "कृपया ध्यान दें: आपके ऑर्डर के लिए पसंदीदा डिलीवरी तिथि/स्लॉट "
        "या नया पता अभी भी प्रतीक्षित है। कृपया सुविधा अनुसार उत्तर दें।"
    ),
    "tamil": (
        "நினைவூட்டல்: உங்கள் ஆர்டருக்கான விருப்பமான டெலிவரி தேதி/நேரம் "
        "அல்லது புதிய முகவரிக்காகக் காத்திருக்கிறோம். வசதியானபோது பதிலளிக்கவும்."
    ),
}


# ---------------------------------------------------------------------
# General helpers
# ---------------------------------------------------------------------

def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)

    return value.astimezone(timezone.utc).isoformat(
        timespec="milliseconds"
    )


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None

    try:
        parsed = datetime.fromisoformat(
            value.strip().replace("Z", "+00:00")
        )

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)

        return parsed.astimezone(timezone.utc)

    except (ValueError, TypeError, OverflowError):
        return None


def _load_state(value: Any) -> dict[str, Any] | None:
    """Safely decode conversation state."""

    if isinstance(value, dict):
        return dict(value)

    if not isinstance(value, str):
        return None

    try:
        state = json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return None

    return state if isinstance(state, dict) else None


def _positive_int(value: int, name: str, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")

    if value <= 0 or value > maximum:
        raise ValueError(
            f"{name} must be between 1 and {maximum}"
        )

    return value


def _reminder_text(language: str | None) -> str | None:
    """Never silently send a reminder in an unintended language."""

    try:
        normalized = normalize_language(language)
    except (TypeError, ValueError):
        return None

    if not normalized:
        return None

    return REMINDER_TEMPLATES.get(normalized)


def _safe_log(event: str, **fields: Any) -> None:
    """Log operational identifiers only, never customer information."""

    allowed = {
        "conv_id",
        "reason",
        "count",
        "forced",
    }

    safe_fields = {
        key: value
        for key, value in fields.items()
        if key in allowed
    }

    logger.info("%s %s", event, safe_fields)


# ---------------------------------------------------------------------
# Conversation lookup helpers
# ---------------------------------------------------------------------

def has_conversation_for_awb(
    db: Database,
    awb: str,
) -> bool:
    """Check whether an AWB already has a conversation."""

    row = db._fetchone(
        """
        SELECT id
        FROM conversations
        WHERE awb = ?
        LIMIT 1
        """,
        (awb,),
    )

    return row is not None


def _has_customer_reply(
    db: Database,
    conv_id: str,
) -> bool:
    row = db._fetchone(
        """
        SELECT id
        FROM messages
        WHERE conversation_id = ?
          AND role = 'customer'
        LIMIT 1
        """,
        (conv_id,),
    )

    return row is not None


def _conversation_row(
    db: Database,
    conv_id: str,
) -> dict[str, Any] | None:
    return db._fetchone(
        """
        SELECT
            id,
            awb,
            status,
            state_json,
            phone_hash,
            created_at
        FROM conversations
        WHERE id = ?
        """,
        (conv_id,),
    )


# ---------------------------------------------------------------------
# Atomic reminder claim
# ---------------------------------------------------------------------

def _claim_and_record_reminder(
    db: Database,
    *,
    conv_id: str,
    awb: str,
    old_state_json: str,
    new_state: dict[str, Any],
    text: str,
    now_iso: str,
    reason: str,
) -> bool:
    """Atomically claim and record a single reminder.

    The CAS update prevents concurrent workers from claiming the
    same reminder twice.

    Message and event insertion happen in the same transaction.
    """

    new_state_json = json.dumps(
        new_state,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )

    with db._connection() as conn:
        cursor = conn.cursor()

        # Check again immediately before claiming.
        cursor.execute(
            db._sql(
                """
                SELECT id
                FROM messages
                WHERE conversation_id = ?
                  AND role = 'customer'
                LIMIT 1
                """
            ),
            (conv_id,),
        )

        if cursor.fetchone() is not None:
            return False

        # Compare-and-set.
        cursor.execute(
            db._sql(
                """
                UPDATE conversations
                SET state_json = ?,
                    updated_at = ?
                WHERE id = ?
                  AND status = 'waiting_for_reply'
                  AND state_json = ?
                """
            ),
            (
                new_state_json,
                now_iso,
                conv_id,
                old_state_json,
            ),
        )

        if cursor.rowcount != 1:
            return False

        # Insert reminder message.
        cursor.execute(
            db._sql(
                """
                INSERT INTO messages (
                    id,
                    conversation_id,
                    role,
                    text,
                    created_at
                )
                VALUES (?, ?, 'agent', ?, ?)
                """
            ),
            (
                str(uuid.uuid4()),
                conv_id,
                text,
                now_iso,
            ),
        )

        # Insert timeline event.
        cursor.execute(
            db._sql(
                """
                INSERT INTO events (
                    id,
                    conversation_id,
                    awb,
                    event_type,
                    detail,
                    reason,
                    created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """
            ),
            (
                str(uuid.uuid4()),
                conv_id,
                awb,
                "REMINDER_SENT",
                "single follow-up reminder sent",
                reason,
                now_iso,
            ),
        )

    return True


# ---------------------------------------------------------------------
# Atomic staff handoff
# ---------------------------------------------------------------------

def _claim_no_reply_handoff(
    db: Database,
    *,
    conv_id: str,
    awb: str,
    old_state_json: str,
    new_state: dict[str, Any],
    now_iso: str,
) -> bool:
    """Transition a silent conversation to staff exactly once."""

    new_state_json = json.dumps(
        new_state,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )

    with db._connection() as conn:
        cursor = conn.cursor()

        cursor.execute(
            db._sql(
                """
                SELECT id
                FROM messages
                WHERE conversation_id = ?
                  AND role = 'customer'
                LIMIT 1
                """
            ),
            (conv_id,),
        )

        if cursor.fetchone() is not None:
            return False

        cursor.execute(
            db._sql(
                """
                UPDATE conversations
                SET status = 'handed_to_staff',
                    state_json = ?,
                    updated_at = ?
                WHERE id = ?
                  AND status = 'waiting_for_reply'
                  AND state_json = ?
                """
            ),
            (
                new_state_json,
                now_iso,
                conv_id,
                old_state_json,
            ),
        )

        if cursor.rowcount != 1:
            return False

        cursor.execute(
            db._sql(
                """
                INSERT INTO events (
                    id,
                    conversation_id,
                    awb,
                    event_type,
                    detail,
                    reason,
                    created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """
            ),
            (
                str(uuid.uuid4()),
                conv_id,
                awb,
                "NO_REPLY_HANDOFF",
                "handed to staff",
                "no customer reply after opening message and reminder",
                now_iso,
            ),
        )

    return True


# ---------------------------------------------------------------------
# Reminder workflow
# ---------------------------------------------------------------------

def send_reminder_if_due(
    db: Database,
    conv_id: str,
    *,
    force: bool = False,
    reminder_delay_minutes: int = DEFAULT_REMINDER_DELAY,
    handoff_delay_minutes: int = DEFAULT_HANDOFF_DELAY,
    now: datetime | None = None,
) -> dict[str, Any]:

    reminder_delay_minutes = _positive_int(
        reminder_delay_minutes,
        "reminder_delay_minutes",
        10080,
    )

    handoff_delay_minutes = _positive_int(
        handoff_delay_minutes,
        "handoff_delay_minutes",
        10080,
    )

    current_time = now or _utcnow()

    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)

    current_time = current_time.astimezone(timezone.utc)
    now_iso = _iso(current_time)

    row = _conversation_row(db, conv_id)

    if row is None:
        return {"action": "not_found"}

    if row.get("status") not in ALLOWED_STATUSES:
        return {
            "action": "skipped",
            "reason": "conversation_not_waiting",
        }

    if _has_customer_reply(db, conv_id):
        return {
            "action": "skipped",
            "reason": "customer_already_replied",
        }

    phone_hash = row.get("phone_hash")

    if phone_hash and db.is_opted_out(phone_hash):
        return {
            "action": "skipped",
            "reason": "opted_out",
        }

    old_state_json = row.get("state_json")
    state = _load_state(old_state_json)

    if state is None:
        logger.error(
            "invalid_conversation_state conv_id=%s",
            conv_id,
        )

        return {
            "action": "skipped",
            "reason": "invalid_state",
        }

    # -------------------------------------------------------------
    # First stage: reminder
    # -------------------------------------------------------------

    if not state.get("reminder_sent"):

        created_at = _parse_iso(row.get("created_at"))

        due = force or (
            created_at is not None
            and current_time - created_at
            >= timedelta(minutes=reminder_delay_minutes)
        )

        if not due:
            return {
                "action": "not_due",
                "reason": "reminder_delay_not_elapsed",
            }

        reminder = _reminder_text(state.get("language"))

        if reminder is None:
            return {
                "action": "skipped",
                "reason": "unsupported_language",
            }

        new_state = dict(state)

        new_state["reminder_sent"] = True
        new_state["reminder_sent_at"] = now_iso

        reason = (
            "manual demo trigger"
            if force
            else "no customer reply before reminder window"
        )

        claimed = _claim_and_record_reminder(
            db,
            conv_id=conv_id,
            awb=row["awb"],
            old_state_json=old_state_json,
            new_state=new_state,
            text=reminder,
            now_iso=now_iso,
            reason=reason,
        )

        if not claimed:
            return {
                "action": "skipped",
                "reason": "state_changed_or_customer_replied",
            }

        _safe_log(
            "reminder_sent",
            conv_id=conv_id,
            awb=row["awb"],
            forced=force,
        )

        return {
            "action": "reminder_sent",
            "text": reminder,
        }

    # -------------------------------------------------------------
    # Second stage: staff handoff
    # -------------------------------------------------------------

    reminded_at = _parse_iso(
        state.get("reminder_sent_at")
    )

    if reminded_at is None:
        return {
            "action": "skipped",
            "reason": "invalid_reminder_timestamp",
        }

    handoff_due = (
        current_time - reminded_at
        >= timedelta(minutes=handoff_delay_minutes)
    )

    if not handoff_due:
        return {"action": "already_reminded"}

    new_state = dict(state)

    new_state["status"] = "handed_to_staff"
    new_state["handoff_reason"] = "no_reply_after_reminder"
    new_state["handed_off_at"] = now_iso

    handed = _claim_no_reply_handoff(
        db,
        conv_id=conv_id,
        awb=row["awb"],
        old_state_json=old_state_json,
        new_state=new_state,
        now_iso=now_iso,
    )

    if not handed:
        return {
            "action": "skipped",
            "reason": "state_changed_or_customer_replied",
        }

    _safe_log(
        "no_reply_handoff",
        conv_id=conv_id,
        awb=row["awb"],
    )

    return {"action": "handed_to_staff"}


# ---------------------------------------------------------------------
# Reminder scheduler
# ---------------------------------------------------------------------

def process_due_reminders(
    db: Database,
    *,
    reminder_delay_minutes: int = DEFAULT_REMINDER_DELAY,
    handoff_delay_minutes: int = DEFAULT_HANDOFF_DELAY,
    now: datetime | None = None,
    batch_size: int = DEFAULT_REMINDER_BATCH,
) -> dict[str, int]:
    """Process a bounded batch of waiting conversations."""

    batch_size = _positive_int(
        batch_size,
        "batch_size",
        MAX_REMINDER_BATCH,
    )

    rows = db._fetchall(
        """
        SELECT id
        FROM conversations
        WHERE status = 'waiting_for_reply'
        ORDER BY created_at ASC, id ASC
        LIMIT ?
        """,
        (batch_size,),
    )

    summary = {
        "reminders_sent": 0,
        "handed_to_staff": 0,
        "skipped": 0,
        "failed": 0,
        "checked": len(rows),
    }

    for row in rows:
        try:
            result = send_reminder_if_due(
                db,
                row["id"],
                reminder_delay_minutes=reminder_delay_minutes,
                handoff_delay_minutes=handoff_delay_minutes,
                now=now,
            )

            action = result.get("action")

            if action == "reminder_sent":
                summary["reminders_sent"] += 1

            elif action == "handed_to_staff":
                summary["handed_to_staff"] += 1

            else:
                summary["skipped"] += 1

        except Exception:
            summary["failed"] += 1

            logger.exception(
                "reminder_processing_failed conv_id=%s",
                row.get("id"),
            )

    return summary


# ---------------------------------------------------------------------
# TMS record validation
# ---------------------------------------------------------------------

def _valid_text(
    value: Any,
    *,
    maximum: int = 200,
) -> str | None:
    if not isinstance(value, str):
        return None

    value = value.strip()

    if not value or len(value) > maximum:
        return None

    return value


def _validate_ndr(
    ndr: Any,
) -> dict[str, Any] | None:
    """Validate and normalize one external TMS NDR record."""

    if not isinstance(ndr, dict):
        return None

    awb = _valid_text(
        ndr.get("awb"),
        maximum=100,
    )

    if awb is None:
        return None

    customer = ndr.get("customer")

    if customer is None:
        customer = {}

    if not isinstance(customer, dict):
        return None

    address = ndr.get("address")

    if address is None:
        address = {}

    if not isinstance(address, dict):
        return None

    return {
        "awb": awb,
        "brand": (
            _valid_text(ndr.get("brand"), maximum=100)
            or "Dellivery"
        ),
        "reason_code": (
            _valid_text(ndr.get("reason_code"), maximum=100)
            or "CUSTOMER_NOT_REACHABLE"
        ),
        "customer": customer,
        "address": address,
        "preferred_language": customer.get(
            "preferred_language"
        ),
    }


def _phone_hash(customer: dict[str, Any]) -> str | None:
    phone = customer.get("phone")

    if not isinstance(phone, str) or not phone.strip():
        return None

    try:
        return hash_phone(phone.strip())
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------
# Bounded NDR polling
# ---------------------------------------------------------------------

def _save_polled_conversation_atomic(
    db: Database,
    *,
    conv_id: str,
    awb: str,
    brand: str,
    reason_code: str,
    language: str | None,
    status: str,
    state: dict[str, Any],
    tms_api_key: str,
    phone_hash: str | None,
    reply: str | None,
    event_reason: str,
    now_iso: str,
) -> None:
    encrypted_key = db._encrypt_api_key(tms_api_key)
    state_json = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    with db._connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            db._sql(
                """
                INSERT INTO conversations (
                    id, awb, brand, reason_code, language, status,
                    state_json, tms_api_key_enc, phone_hash, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """
            ),
            (conv_id, awb, brand, reason_code, language, status, state_json, encrypted_key, phone_hash, now_iso, now_iso),
        )
        # The row must exist before its claim row can satisfy the FK. If the
        # AWB is already claimed, raising rolls the whole transaction back.
        db._claim_awb_in_transaction(
            cursor,
            awb=awb,
            conv_id=conv_id,
            created_at=now_iso,
        )
        if reply:
            cursor.execute(
                db._sql(
                    """
                    INSERT INTO messages (id, conversation_id, role, text, created_at)
                    VALUES (?, ?, 'agent', ?, ?)
                    """
                ),
                (str(uuid.uuid4()), conv_id, reply, now_iso),
            )
        cursor.execute(
            db._sql(
                """
                INSERT INTO events (id, conversation_id, awb, event_type, detail, reason, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """
            ),
            (
                str(uuid.uuid4()),
                conv_id,
                awb,
                "POLLED_OPENING_SENT" if reply else "POLLED_CONVERSATION_CREATED",
                reason_code,
                event_reason,
                now_iso,
            ),
        )

def poll_open_ndrs(
    db: Database,
    tms: Any,
    *,
    start_conversation_fn: Callable[
        [dict[str, Any]], dict[str, Any]
    ],
    tms_api_key: str,
    limit: int = DEFAULT_POLL_LIMIT,
    max_scanned: int = DEFAULT_MAX_SCANNED,
) -> dict[str, Any]:
    """Start conversations from a bounded lazy TMS NDR iterator."""

    limit = _positive_int(
        limit,
        "limit",
        MAX_POLL_LIMIT,
    )

    max_scanned = _positive_int(
        max_scanned,
        "max_scanned",
        MAX_SCAN_LIMIT,
    )

    summary = {
        "started": 0,
        "scanned": 0,
        "skipped_invalid": 0,
        "skipped_existing": 0,
        "skipped_opt_out": 0,
        "failed": 0,
        "conversation_ids": [],
    }

    try:
        ndr_iterator = iter(
            tms.ndr_events(status="open")
        )

    except Exception:
        logger.exception("ndr_poll_initialization_failed")
        summary["failed"] += 1
        return summary

    while (
        summary["started"] < limit
        and summary["scanned"] < max_scanned
    ):
        try:
            ndr = next(ndr_iterator)

        except StopIteration:
            break

        except Exception:
            logger.exception("ndr_poll_iteration_failed")
            summary["failed"] += 1
            break

        summary["scanned"] += 1

        shipment = _validate_ndr(ndr)

        if shipment is None:
            summary["skipped_invalid"] += 1
            _safe_log(
                "poll_skip",
                reason="invalid_ndr",
            )
            continue

        awb = shipment["awb"]

        try:
            if has_conversation_for_awb(db, awb):
                summary["skipped_existing"] += 1
                _safe_log(
                    "poll_skip",
                    awb=awb,
                    reason="existing_conversation",
                )
                continue

            customer = shipment["customer"]

            phone_hash = _phone_hash(customer)

            if phone_hash and db.is_opted_out(phone_hash):
                summary["skipped_opt_out"] += 1

                _safe_log(
                    "poll_skip",
                    awb=awb,
                    reason="opted_out",
                )
                continue

            result = start_conversation_fn(shipment)

            if not isinstance(result, dict):
                raise ValueError(
                    "Conversation starter returned an invalid result"
                )

            state = result.get("state")

            if not isinstance(state, dict):
                raise ValueError(
                    "Conversation starter returned invalid state"
                )

            reply = result.get("reply")

            if reply is not None and not isinstance(reply, str):
                raise ValueError(
                    "Conversation reply must be a string or None"
                )

            conv_id = str(uuid.uuid4())

            status = state.get(
                "status",
                "waiting_for_reply",
            )

            _save_polled_conversation_atomic(
                db,
                conv_id=conv_id,
                awb=awb,
                brand=shipment["brand"],
                reason_code=shipment["reason_code"],
                language=state.get("language"),
                status=status,
                state=state,
                tms_api_key=tms_api_key,
                phone_hash=phone_hash,
                reply=reply,
                event_reason=(
                    result.get("reason")
                    or "started by bounded NDR poll batch"
                ),
                now_iso=_iso(_utcnow()),
            )

            summary["started"] += 1
            summary["conversation_ids"].append(conv_id)

            _safe_log(
                "conversation_started",
                conv_id=conv_id,
                awb=awb,
            )

        except DuplicateAWBError:
            # Another poller (or another conversation-creation path) claimed
            # this AWB after the optimistic lookup above.
            summary["skipped_existing"] += 1
            _safe_log(
                "poll_skip",
                reason="concurrent_existing_conversation",
            )

        except Exception:
            summary["failed"] += 1

            logger.exception("ndr_processing_failed")

    return summary


# ---------------------------------------------------------------------
# Ops-safe conversation details
# ---------------------------------------------------------------------

def get_conversation_detail(
    db: Database,
    conv_id: str,
) -> dict[str, Any] | None:
    """Build an explicit allowlisted Ops Console response."""

    conv = db.get_conversation(conv_id)

    if conv is None:
        return None

    state = conv.get("state") or {}

    if not isinstance(state, dict):
        state = {}

    writes = db._fetchall(
        """
        SELECT
            op_id,
            action,
            status,
            attempts,
            last_error,
            created_at,
            updated_at
        FROM writes
        WHERE conversation_id = ?
        ORDER BY created_at ASC, id ASC
        """,
        (conv_id,),
    )

    return {
        "id": conv["id"],
        "awb": conv["awb"],
        "brand": conv.get("brand"),
        "reason_code": conv.get("reason_code"),
        "language": conv.get("language"),
        "status": conv.get("status"),
        "reminder_sent": bool(
            state.get("reminder_sent", False)
        ),
        "reminder_sent_at": state.get(
            "reminder_sent_at"
        ),
        "handoff_reason": state.get(
            "handoff_reason"
        ),
        "proposed_action": state.get(
            "proposed_action"
        ),
        "created_at": conv.get("created_at"),
        "updated_at": conv.get("updated_at"),
        "messages": db.get_messages(conv_id),
        "events": db.get_events(conv_id),
        "writes": writes,
    }

