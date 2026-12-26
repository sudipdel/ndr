"""FastAPI backend for Dellivery NDR Rescue.

Judge hooks:
    POST /api/eval/conversations
    POST /api/eval/conversations/{conv_id}/messages

TMS writes are persisted before execution and use the original
idempotency operation ID for every retry.

Opt-outs are recorded locally and their confirmation is stored
durably until it can be delivered exactly once.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
import os
import re
import threading
import time
import uuid

from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

load_dotenv()

from app.agent import (
    complete_tms_write,
    handle_message,
    start_conversation,
)
from app.db import Database
from app.language import render_template
from app.rules import classify_safety, hash_phone
from app.tms import TMSError, TMSClient
from app.worker import process_due_reminders


# ============================================================
# 1. CONFIGURATION
# ============================================================

TMS_BASE_URL = os.getenv(
    "TMS_BASE_URL",
    "https://d2fx6o52qv8n2b.cloudfront.net",
).strip()

RETRY_INTERVAL_SECONDS = max(
    5,
    int(os.getenv("WRITE_RETRY_INTERVAL_SECONDS", "15")),
)
REMINDER_WORKER_INTERVAL_SECONDS = max(
    10,
    int(os.getenv("REMINDER_WORKER_INTERVAL_SECONDS", "30")),
)
REMINDER_DELAY_MINUTES = max(
    1,
    int(os.getenv("REMINDER_DELAY_MINUTES", "30")),
)
NO_REPLY_HANDOFF_DELAY_MINUTES = max(
    1,
    int(os.getenv("NO_REPLY_HANDOFF_DELAY_MINUTES", "60")),
)
REMINDER_BATCH_SIZE = min(
    500,
    max(1, int(os.getenv("REMINDER_BATCH_SIZE", "100"))),
)

@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Manage retry worker startup and shutdown."""
    start_retry_worker()
    try:
        yield
    finally:
        stop_retry_worker()


app = FastAPI(
    title="Dellivery NDR Rescue API",
    version="0.3.0",
    lifespan=lifespan,
)

db = Database()

logger = logging.getLogger("ndr")

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)

# One TMS client per API key, preserving its RateLimiter.
_clients: dict[str, TMSClient] = {}
_clients_lock = threading.Lock()

# Prevent parallel execution of the same write in this process.
_operation_locks: dict[str, threading.Lock] = {}
_operation_locks_lock = threading.Lock()

_retry_stop = threading.Event()
_retry_thread: threading.Thread | None = None

TERMINAL_STATUSES = {
    "resolved",
    "opted_out",
    "closed",
    "handed_to_staff",
    "human_takeover",
}


# ============================================================
# 2. REQUEST MODELS
# ============================================================

class EvalStartRequest(BaseModel):
    awb: str = Field(min_length=1, max_length=128)
    tms_api_key: str = Field(min_length=8, max_length=512)


class EvalMessageRequest(BaseModel):
    text: str = Field(max_length=10000)


# ============================================================
# 3. GENERAL HELPERS
# ============================================================

def _enabled(
    name: str,
    default: str = "false",
) -> bool:

    return os.getenv(name, default).strip().casefold() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _require_eval_hooks() -> None:
    if not _enabled("ENABLE_EVAL_HOOKS"):
        raise HTTPException(
            status_code=404,
            detail="Not found",
        )


def get_tms_client(api_key: str) -> TMSClient:
    """Return one cached TMSClient per API key."""

    key = (api_key or "").strip()

    if not key:
        raise ValueError("TMS API key is missing")

    with _clients_lock:

        client = _clients.get(key)

        if client is None:
            client = TMSClient(TMS_BASE_URL, key)
            _clients[key] = client

        return client


def _operation_lock(op_id: str) -> threading.Lock:
    with _operation_locks_lock:
        return _operation_locks.setdefault(
            op_id,
            threading.Lock(),
        )


def _safe_reason(reason: str | None) -> str:
    """Mask common PII before saving diagnostic reasons."""

    value = str(reason or "")[:300]

    value = re.sub(
        r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}",
        "[EMAIL]",
        value,
        flags=re.IGNORECASE,
    )

    value = re.sub(
        r"(?<!\d)(?:\+?91[- ]?)?[6-9]\d{9}(?!\d)",
        "[PHONE]",
        value,
    )

    return re.sub(
        r"(?<!\d)\d{6}(?!\d)",
        "[PINCODE]",
        value,
    )


def _record_event(
    row: dict[str, Any],
    event_type: str,
    *,
    detail: str = "",
    reason: str = "",
) -> None:

    db.add_event(
        str(uuid.uuid4()),
        row["id"],
        row["awb"],
        event_type,
        detail=str(detail or "")[:300],
        reason=_safe_reason(reason),
    )


def _append_agent_message(
    conv_id: str,
    text: str | None,
) -> None:

    if text:
        db.add_message(
            str(uuid.uuid4()),
            conv_id,
            "agent",
            text,
        )


def _save_state(
    row: dict[str, Any],
    state: dict,
) -> None:

    db.save_conversation(
        conv_id=row["id"],
        awb=row["awb"],
        brand=row.get("brand"),
        reason_code=row.get("reason_code"),
        language=state.get("language"),
        status=state.get("status", "waiting_for_reply"),
        state=state,
        phone_hash=row.get("phone_hash"),
    )


def _load_conversation_or_404(
    conv_id: str,
) -> dict[str, Any]:

    row = db.get_conversation(conv_id)

    if row is None:
        raise HTTPException(
            status_code=404,
            detail="Conversation not found",
        )

    if not row.get("tms_api_key"):
        raise HTTPException(
            status_code=503,
            detail="Stored TMS credentials are unavailable; check encryption configuration",
        )

    return row


def _is_retryable_tms_error(exc: Exception) -> bool:
    """Retry network errors, 429 and 5xx responses."""

    status = getattr(exc, "status", None)

    return (
        status is None
        or status == 429
        or status >= 500
    )


# ============================================================
# 4. ONE-TIME OPT-OUT CONFIRMATION
# ============================================================

def _deliver_pending_opt_out_confirmation(
    conv_id: str,
) -> str | None:
    """
    Deliver a queued opt-out confirmation exactly once.

    The database atomically:
    - Clears opt_out_confirmation_pending.
    - Inserts the agent confirmation message.

    Concurrent consumers cannot deliver the same confirmation twice.
    """

    row = db.get_conversation(conv_id)

    if row is None:
        return None

    state = row["state"]

    if not state.get("opt_out_confirmation_pending"):
        return None

    language = state.get("language") or "english"

    reply = render_template(
        language,
        "opt_out",
    )

    delivered = db.consume_opt_out_confirmation(
        conv_id=conv_id,
        message_id=str(uuid.uuid4()),
        reply=reply,
    )

    return reply if delivered else None


# ============================================================
# 5. DURABLE TMS WRITE EXECUTION
# ============================================================

def _execute_persisted_write(
    conv_id: str,
    op_id: str,
) -> tuple[bool, str | None]:
    """
    Execute a persisted write using its original idempotency ticket.

    Returns:
        (True, reply)  -> completed
        (False, None)  -> retryable failure; remains pending
    """

    with _operation_lock(op_id):
        return _execute_persisted_write_locked(
            conv_id,
            op_id,
        )


def _execute_persisted_write_locked(
    conv_id: str,
    op_id: str,
) -> tuple[bool, str | None]:

    row = db.get_conversation(conv_id)

    if row is None:
        raise KeyError(
            f"Conversation {conv_id!r} does not exist"
        )

    write = db.get_write(op_id)

    if write is None:
        raise KeyError(
            f"Write {op_id!r} does not exist"
        )

    if write["status"] == "done":
        return True, None

    if write["status"] in {"failed", "cancelled"}:
        return True, None

    if write["status"] != "pending":
        raise RuntimeError(
            f"Unexpected write status: {write['status']}"
        )

    attempts = db.increment_write_attempt(op_id)

    action = write["action"]
    body = write["body"]
    state = row["state"]

    # Only the network operation is inside this exception handler.
    # If database finalization fails after TMS success, the write remains
    # pending and the same op_id can safely be retried.

    try:
        tms = get_tms_client(row["tms_api_key"])

        tms.write(
            row["awb"],
            action,
            body,
            op_id=op_id,
        )

    except Exception as exc:

        retryable = _is_retryable_tms_error(exc)

        status = getattr(exc, "status", None)

        safe_error = (
            f"TMS status {status}"
            if status is not None
            else f"TMS/network error ({type(exc).__name__})"
        )

        # ----------------------------------------------------
        # OPT-OUT FAILURE
        # ----------------------------------------------------

        if action == "opt-out":

            if retryable:

                # The local opt-out was saved atomically with the pending
                # write. Keep the conversation opted out.
                    if attempts >= 5:
                        db.update_write_status(
                            op_id,
                            "failed",
                            attempts=attempts,
                            last_error=safe_error,
                        )
                        _record_event(
                            row,
                            "TMS_WRITE_FAILED",
                            detail="opt-out",
                            reason="local opt-out remains active; remote TMS failed after 5 retries",
                        )
                        return False, None

                    db.update_write_status(
                        op_id,
                        "pending",
                        attempts=attempts,
                        last_error=safe_error,
                    )

                    if attempts <= 1:
                        _record_event(
                            row,
                            "TMS_WRITE_PENDING",
                            detail="opt-out",
                            reason="local opt-out is active; remote TMS write will be retried",
                        )

                    return False, None


            # Permanent TMS rejection:
            # Local suppression remains active. Queue confirmation.

            final_state = dict(state)

            final_state["opt_out_confirmation_pending"] = False

            db.finish_write(
                op_id=op_id,
                conv_id=conv_id,
                write_status="failed",
                state=final_state,
                language=final_state.get("language"),
                conversation_status=final_state.get(
                    "status",
                    "opted_out",
                ),
                attempts=attempts,
                last_error=safe_error,
            )

            _record_event(
                row,
                "TMS_WRITE_FAILED",
                detail="opt-out",
                reason="local suppression remains active; TMS rejected remote opt-out",
            )

            return True, None

        # ----------------------------------------------------
        # RETRYABLE NORMAL WRITE FAILURE
        # ----------------------------------------------------

        if retryable:

            completion = complete_tms_write(
                state,
                success=False,
                retryable=True,
            )

            new_state = completion["state"]

            db.finish_write(
                op_id=op_id,
                conv_id=conv_id,
                write_status="pending",
                state=new_state,
                language=new_state.get("language"),
                conversation_status=new_state.get(
                    "status",
                    "write_pending",
                ),
                attempts=attempts,
                last_error=safe_error,
            )

            _record_event(
                row,
                "TMS_WRITE_PENDING",
                detail=action,
                reason="TMS outcome is uncertain; original idempotency ticket retained",
            )

            return False, None

        # ----------------------------------------------------
        # PERMANENT NORMAL WRITE FAILURE
        # ----------------------------------------------------

        completion = complete_tms_write(
            state,
            success=False,
            retryable=False,
        )

        new_state = completion["state"]
        new_state["proposed_action"] = None

        db.finish_write(
            op_id=op_id,
            conv_id=conv_id,
            write_status="failed",
            state=new_state,
            language=new_state.get("language"),
            conversation_status=new_state.get(
                "status",
                "handed_to_staff",
            ),
            attempts=attempts,
            last_error=safe_error,
        )

        _record_event(
            row,
            "TMS_WRITE_FAILED",
            detail=action,
            reason="TMS permanently rejected the operation; handed to staff",
        )

        failure_reply = completion.get("reply")

        _append_agent_message(
            conv_id,
            failure_reply,
        )

        return True, failure_reply

    # --------------------------------------------------------
    # TMS SUCCESS
    # --------------------------------------------------------

    if action == "opt-out":

        final_state = dict(state)

        # A durable one-time confirmation is queued.
        final_state["opt_out_confirmation_pending"] = False

        success_reply = None

    else:

        completion = complete_tms_write(
            state,
            success=True,
        )

        final_state = completion["state"]
        success_reply = completion.get("reply")

    # Write status and conversation state are committed together.
    db.finish_write(
        op_id=op_id,
        conv_id=conv_id,
        write_status="done",
        state=final_state,
        language=final_state.get("language"),
        conversation_status=final_state.get("status"),
        attempts=attempts,
        last_error=None,
    )

    _record_event(
        row,
        "TMS_WRITE_DONE",
        detail=action,
        reason="TMS confirmed the shipment update",
    )

    # Opt-out confirmation is delivered separately through the
    # durable one-time confirmation helper.
    if action != "opt-out":
        _append_agent_message(
            conv_id,
            success_reply,
        )

    return True, success_reply


# ============================================================
# 6. RETRY MANAGEMENT
# ============================================================

def retry_pending_writes_once() -> int:
    """Attempt every currently pending write once."""

    completed = 0

    for write in db.get_pending_writes():

        try:
            done, _ = _execute_persisted_write(
                write["conversation_id"],
                write["op_id"],
            )

            if done:
                completed += 1

        except Exception:
            logger.error(
                "pending_write_retry_failed conversation_id=%s",
                write["conversation_id"],
                exc_info=True,
            )

    return completed


def _recover_pending_for_conversation(
    conv_id: str,
) -> tuple[bool, list[str]]:
    """Synchronously recover one conversation's pending writes."""

    replies: list[str] = []

    for write in db.get_pending_writes(conv_id):

        try:
            completed, reply = _execute_persisted_write(
                conv_id,
                write["op_id"],
            )

        except Exception:
            logger.error(
                "conversation_write_recovery_failed conversation_id=%s",
                conv_id,
                exc_info=True,
            )

            return False, replies

        if not completed:
            return False, replies

        if reply:
            replies.append(reply)

    return True, replies


# ============================================================
# 7. BACKGROUND RETRY WORKER
# ============================================================

def _retry_worker_loop() -> None:
    last_reminder_run = 0.0
    while not _retry_stop.wait(RETRY_INTERVAL_SECONDS):
        if _enabled("ENABLE_WRITE_RETRY_WORKER", "true"):
            try:
                retry_pending_writes_once()
            except Exception:
                logger.error(
                    "pending_write_worker_error",
                    exc_info=True,
                )

        now = time.monotonic()
        if (
            _enabled("ENABLE_REMINDER_WORKER", "true")
            and now - last_reminder_run >= REMINDER_WORKER_INTERVAL_SECONDS
        ):
            try:
                summary = process_due_reminders(
                    db,
                    reminder_delay_minutes=REMINDER_DELAY_MINUTES,
                    handoff_delay_minutes=NO_REPLY_HANDOFF_DELAY_MINUTES,
                    batch_size=REMINDER_BATCH_SIZE,
                )
                if (
                    summary.get("reminders_sent")
                    or summary.get("handed_to_staff")
                    or summary.get("failed")
                ):
                    logger.info(
                        "reminder_worker_cycle checked=%s sent=%s handed_to_staff=%s failed=%s",
                        summary.get("checked", 0),
                        summary.get("reminders_sent", 0),
                        summary.get("handed_to_staff", 0),
                        summary.get("failed", 0),
                    )
            except Exception:
                logger.error(
                    "reminder_worker_error",
                    exc_info=True,
                )
            finally:
                last_reminder_run = now


def start_retry_worker() -> None:
    """Start one process-local worker."""

    global _retry_thread

    if not (
        _enabled("ENABLE_WRITE_RETRY_WORKER", "true")
        or _enabled("ENABLE_REMINDER_WORKER", "true")
    ):
        return

    if _retry_thread and _retry_thread.is_alive():
        return

    _retry_stop.clear()

    _retry_thread = threading.Thread(
        target=_retry_worker_loop,
        name="ndr-write-retry",
        daemon=True,
    )

    _retry_thread.start()


def stop_retry_worker() -> None:

    _retry_stop.set()

    if _retry_thread and _retry_thread.is_alive():
        _retry_thread.join(timeout=2)


# ============================================================
# 8. HEALTH CHECK
# ============================================================

@app.get("/health")
def health() -> dict[str, str]:

    try:
        db.ping()

    except Exception:
        logger.error(
            "health_database_check_failed",
            exc_info=True,
        )

        raise HTTPException(
            status_code=503,
            detail="Database unavailable",
        )

    return {"status": "ok"}


# ============================================================
# 9. JUDGE HOOK: START CONVERSATION
# ============================================================

@app.post("/api/eval/conversations")
def eval_start_conversation(
    req: EvalStartRequest,
) -> dict[str, Any]:

    _require_eval_hooks()

    try:
        tms = get_tms_client(req.tms_api_key)

        ndr = tms.single_ndr(req.awb)

    except TMSError as exc:

        logger.warning(
            "eval_start_tms_error status=%s",
            getattr(exc, "status", None),
        )

        raise HTTPException(
            status_code=502,
            detail="Could not retrieve the shipment NDR from TMS",
        )

    except Exception:

        logger.error(
            "eval_start_failed",
            exc_info=True,
        )

        raise HTTPException(
            status_code=502,
            detail="Could not start the conversation",
        )

    if not isinstance(ndr, dict) or not ndr:
        raise HTTPException(
            status_code=404,
            detail="NDR not found for AWB",
        )

    customer = ndr.get("customer") or {}

    phone_hash = None
    phone = customer.get("phone")

    if phone:
        try:
            phone_hash = hash_phone(phone)
        except ValueError:
            phone_hash = None

    conv_id = str(uuid.uuid4())
    shipment_awb = ndr.get("awb") or req.awb

    shipment = {
        "awb": shipment_awb,
        "brand": ndr.get("brand") or "Dellivery",
        "reason_code": ndr.get("reason_code") or "CUSTOMER_NOT_REACHABLE",
        "preferred_language": customer.get("preferred_language"),
        "customer": customer,
        "address": ndr.get("address") or {},
    }

    # Previously opted-out customers must not receive another opening message.

    if phone_hash and db.is_opted_out(phone_hash):

        state = {
            "awb": shipment_awb,
            "brand": shipment["brand"],
            "reason_code": shipment["reason_code"],
            "preferred_language": shipment["preferred_language"],
            "language": None,
            "language_source": "previous_opt_out",
            "status": "opted_out",
            "proposed_action": None,
            "draft": {},
            "clarify_count": 0,
        }

        try:

            db.save_conversation(
                conv_id,
                shipment_awb,
                shipment["brand"],
                shipment["reason_code"],
                None,
                "opted_out",
                state,
                tms_api_key=req.tms_api_key,
                phone_hash=phone_hash,
                # Judge hooks intentionally allow isolated runs for the same
                # AWB; automatic TMS polling uses the atomic AWB-claim path.
                enforce_awb_unique=False,
            )

            db.add_event(
                str(uuid.uuid4()),
                conv_id,
                shipment_awb,
                "OPT_OUT_SUPPRESSED",
                detail="new contact suppressed",
                reason="customer previously opted out",
            )

        except Exception:

            logger.error(
                "opt_out_suppression_persist_failed",
                exc_info=True,
            )

            raise HTTPException(
                status_code=503,
                detail="Could not persist opt-out state",
            )

        return {
            "conversation_id": conv_id,
            "messages": [],
        }

    # Start a normal conversation.
    started = start_conversation(shipment)

    state = started["state"]
    reply = started.get("reply")

    try:

        db.save_conversation(
            conv_id,
            shipment_awb,
            shipment["brand"],
            shipment["reason_code"],
            state.get("language"),
            state.get("status", "waiting_for_reply"),
            state,
            tms_api_key=req.tms_api_key,
            phone_hash=phone_hash,
            # See the opt-out branch above: this is an isolated evaluation
            # session, not an automatic polling-created conversation.
            enforce_awb_unique=False,
        )

        _append_agent_message(
            conv_id,
            reply,
        )

        db.add_event(
            str(uuid.uuid4()),
            conv_id,
            shipment_awb,
            "OPENING_SENT" if reply else "CONVERSATION_CREATED",
            detail=shipment["reason_code"],
            reason=_safe_reason(started.get("reason", "")),
        )

    except Exception:

        logger.error(
            "conversation_persist_failed",
            exc_info=True,
        )

        raise HTTPException(
            status_code=503,
            detail="Could not securely save the conversation",
        )

    logger.info(
        "eval_conversation_started conversation_id=%s status=%s",
        conv_id,
        state.get("status"),
    )

    # Exact judge response shape.
    return {
        "conversation_id": conv_id,
        "messages": [{"text": reply}] if reply else [],
    }


# ============================================================
# 10. JUDGE HOOK: CUSTOMER MESSAGE
# ============================================================

@app.post("/api/eval/conversations/{conv_id}/messages")
def eval_send_message(
    conv_id: str,
    req: EvalMessageRequest,
) -> dict[str, Any]:

    _require_eval_hooks()

    # One message at a time per conversation.
    with _operation_lock(f"conv:{conv_id}"):
        return _process_message(conv_id, req)


def _process_message(
    conv_id: str,
    req: EvalMessageRequest,
) -> dict[str, Any]:

    row = _load_conversation_or_404(conv_id)
    wants_stop = classify_safety(req.text) == "opt_out"

    # An opted-out chat stays silent, even while the TMS opt-out is pending.
    phone_hash = row.get("phone_hash")

    # Also covers older chats of a customer who opted out in another one.
    if row.get("status") == "opted_out" or (
        phone_hash and db.is_opted_out(phone_hash) and not wants_stop
    ):
        db.add_message(str(uuid.uuid4()), conv_id, "customer", req.text)
        return {"messages": []}

    # --------------------------------------------------------
    # A. RECOVER PENDING WRITES
    # --------------------------------------------------------

    # Always inspect pending writes, even when the conversation status
    # is already opted_out. Remote opt-out can still be pending.

    pending_writes = db.get_pending_writes(conv_id)

    if row.get("status") == "write_pending" or pending_writes:

        if not pending_writes:
            raise HTTPException(
                status_code=503,
                detail="Conversation has an unresolved write; staff recovery required",
            )

        recovered, recovery_replies = (
            _recover_pending_for_conversation(conv_id)
        )

        if not recovered and not wants_stop:
            raise HTTPException(
                status_code=503,
                detail="Previous shipment update is still pending",
            )

        if recovery_replies and not wants_stop:
            return {
                "messages": [
                    {"text": text}
                    for text in recovery_replies
                ]
            }

        row = _load_conversation_or_404(conv_id)

    # --------------------------------------------------------
    # B. DELIVER QUEUED OPT-OUT CONFIRMATION
    # --------------------------------------------------------

    # This is unconditional because a background worker may have completed
    # an opt-out after the earlier request ended.

    opt_out_reply = _deliver_pending_opt_out_confirmation(
        conv_id
    )

    if opt_out_reply:
        return {
            "messages": [
                {"text": opt_out_reply}
            ]
        }

    row = _load_conversation_or_404(conv_id)

    # --------------------------------------------------------
    # C. RESPECT TERMINAL STATES
    # --------------------------------------------------------

    if wants_stop and row.get("status") != "opted_out":
        # STOP must work in every state, even after resolution.
        row["state"]["status"] = "waiting_for_reply"

    elif row.get("status") in TERMINAL_STATUSES:
        # Stay silent, but keep the message for staff.
        db.add_message(str(uuid.uuid4()), conv_id, "customer", req.text)
        return {"messages": []}

    # --------------------------------------------------------
    # D. STORE CUSTOMER MESSAGE
    # --------------------------------------------------------

    msg_id = str(uuid.uuid4())

    db.add_message(
        msg_id,
        conv_id,
        "customer",
        req.text,
    )

    _record_event(
        row,
        "CUSTOMER_MESSAGE",
        detail=f"message_id={msg_id}",
        reason="customer message received",
    )

    # --------------------------------------------------------
    # E. CALL DETERMINISTIC AGENT
    # --------------------------------------------------------

    try:
        tms = get_tms_client(row["tms_api_key"])

    except Exception:
        logger.error(
            "tms_client_unavailable conversation_id=%s",
            conv_id,
            exc_info=True,
        )

        raise HTTPException(
            status_code=503,
            detail="TMS client unavailable",
        )

    result = handle_message(
        row["state"],
        req.text,
        tms_client=tms,
    )

    new_state = result["state"]
    reply = result.get("reply")
    tms_action = result.get("tms_action")
    reason = result.get("reason", "")

    # --------------------------------------------------------
    # F. NO TMS ACTION
    # --------------------------------------------------------

    if not tms_action:

        _save_state(row, new_state)

        _append_agent_message(
            conv_id,
            reply,
        )

        _record_event(
            row,
            "AGENT_REPLY" if reply else "AGENT_STATE_CHANGED",
            detail=new_state.get("status", ""),
            reason=reason,
        )

        return {
            "messages": [{"text": reply}] if reply else []
        }

    # --------------------------------------------------------
    # G. VALIDATE PROPOSED ACTION
    # --------------------------------------------------------

    action = tms_action.get("action")
    body = tms_action.get("body") or {}

    if not isinstance(action, str) or not isinstance(body, dict):

        logger.error(
            "invalid_agent_tms_action conversation_id=%s",
            conv_id,
        )

        raise HTTPException(
            status_code=500,
            detail="Agent returned an invalid action",
        )

    # --------------------------------------------------------
    # H. ATOMICALLY SAVE WRITE AND OPT-OUT
    # --------------------------------------------------------

    # The confirming customer-message ID becomes the stable idempotency key.

    op_id = msg_id

    try:

        db.save_pending_write(
            write_id=str(uuid.uuid4()),
            conv_id=conv_id,
            awb=row["awb"],
            action=action,
            body=body,
            op_id=op_id,
            state=new_state,
            language=new_state.get("language"),
            conversation_status=new_state.get(
                "status",
                "write_pending",
            ),
            opt_out_phone_hash=(
                row.get("phone_hash")
                if action == "opt-out"
                else None
            ),
        )

    except Exception:

        logger.error(
            "could_not_persist_pending_write conversation_id=%s",
            conv_id,
            exc_info=True,
        )

        raise HTTPException(
            status_code=503,
            detail="Could not safely persist the shipment update",
        )

    if action == "opt-out":

        _record_event(
            row,
            "OPT_OUT_RECORDED",
            detail="local opt-out and pending TMS write saved",
            reason="explicit customer opt-out",
        )

    else:

        _record_event(
            row,
            "ACTION_CONFIRMED",
            detail=action,
            reason=reason,
        )

    _record_event(
        row,
        "TMS_WRITE_PENDING",
        detail=action,
        reason="write and idempotency ticket persisted before TMS request",
    )

    # --------------------------------------------------------
    # I. EXECUTE TMS WRITE
    # --------------------------------------------------------

    if action == "opt-out":
        # STOP is honoured locally at once, so confirm it now.
        # The TMS update is retried in the background if it fails.
        confirmation = render_template(
            new_state.get("language") or "english",
            "opt_out",
        )
        _append_agent_message(conv_id, confirmation)

        try:
            _execute_persisted_write(conv_id, op_id)
        except Exception:
            logger.error(
                "opt_out_write_failed conversation_id=%s",
                conv_id,
                exc_info=True,
            )

        return {"messages": [{"text": confirmation}]}

    try:

        completed, success_reply = _execute_persisted_write(
            conv_id,
            op_id,
        )

    except Exception:

        logger.error(
            "tms_write_processing_failed conversation_id=%s",
            conv_id,
            exc_info=True,
        )

        raise HTTPException(
            status_code=503,
            detail="Shipment update is pending retry; no success was reported",
        )

    if not completed:

        # Local opt-out remains active, but the remote TMS write is pending.
        raise HTTPException(
            status_code=503,
            detail="Shipment update is pending retry; no success was reported",
        )

    # --------------------------------------------------------
    # J. RETURN FINAL RESPONSE
    # --------------------------------------------------------

    if action == "opt-out":

        # Confirmation is only delivered after TMS completion or permanent
        # rejection. Local suppression remains active in both cases.

        opt_out_reply = _deliver_pending_opt_out_confirmation(
            conv_id
        )

        return {
            "messages": [
                {"text": opt_out_reply}
            ] if opt_out_reply else []
        }

    return {
        "messages": [
            {"text": success_reply}
        ] if success_reply else []
    }


# ============================================================
# 11. OPTIONAL INTERNAL STATUS ENDPOINT
# ============================================================

@app.get("/internal/retry-status")
def retry_status() -> dict[str, int]:

    if not _enabled("ENABLE_INTERNAL_STATUS"):
        raise HTTPException(
            status_code=404,
            detail="Not found",
        )

    return {
        "pending_writes": len(db.get_pending_writes())
    }
# ============================================================
# 12. OPS CONSOLE & CUSTOMER CHAT ROUTER
# ============================================================

from app.ops_api import build_ops_router


def _process_customer_message(conv_id: str, text: str) -> dict[str, Any]:
    """Reuse the exact locked message handler used by the judge hook."""
    with _operation_lock(f"conv:{conv_id}"):
        return _process_message(conv_id, EvalMessageRequest(text=text))


app.include_router(
    build_ops_router(
        get_db=lambda: db,
        get_tms_client=get_tms_client,
        start_conversation_fn=start_conversation,
        process_customer_message_fn=_process_customer_message,
    )
)

from pathlib import Path
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

STATIC_DIR = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def home():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/ops")
def ops_page():
    return FileResponse(STATIC_DIR / "ops.html")


@app.get("/chat/{conv_id}")
def chat_page(conv_id: str):
    return FileResponse(STATIC_DIR / "chat.html")