"""Ops Console and Customer Chat API routes for Dellivery NDR Rescue.

Security model:
- All /api/ops/* endpoints (except /login and /logout) require a valid
  HMAC-signed HttpOnly session cookie issued only after server-side
  verification against OPS_ALLOWED_EMAILS and OPS_PASSWORD.
- /api/chat/* endpoints are customer-facing (no Ops login) and expose
  only messages and safe order status—never TMS API keys or internal logs.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import statistics
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.db import Database
from app.worker import get_conversation_detail, poll_open_ndrs, send_reminder_if_due

COOKIE_NAME = "ndr_ops_session"
SESSION_TTL_SECONDS = 12 * 3600
TERMINAL_NO_TAKEOVER_STATUSES = {"opted_out", "resolved", "closed"}
STAFF_OWNED_STATUSES = {"human_takeover", "handed_to_staff"}


# ---- Request Models ----

class OpsLoginRequest(BaseModel):
    # Leave password unstripped so exact user input is checked.
    email: str = Field(min_length=3, max_length=200)
    password: str = Field(min_length=1, max_length=200)


class OpsReplyRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    text: str = Field(min_length=1, max_length=4000)


class OpsPollRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    tms_api_key: str = Field(min_length=8, max_length=512)
    limit: int = Field(default=10, ge=1, le=50)


class CustomerMessageRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    text: str = Field(min_length=1, max_length=4000)


# ---- Auth Helpers ----

def _allowed_emails() -> set[str]:
    raw = os.getenv("OPS_ALLOWED_EMAILS", "")
    return {
        item.strip().casefold()
        for item in raw.split(",")
        if item.strip()
    }


def _ops_password() -> str:
    return os.getenv("OPS_PASSWORD", "")


def _session_secret() -> bytes:
    secret = (
        os.getenv("OPS_SESSION_SECRET")
        or os.getenv("TMS_API_KEY_ENCRYPTION_KEY")
        or ""
    ).strip()
    if not secret:
        raise HTTPException(
            status_code=503,
            detail="Ops session secret is not configured",
        )
    return secret.encode("utf-8")


def _sign_token(email: str) -> str:
    payload = {
        "email": email,
        "exp": int(time.time()) + SESSION_TTL_SECONDS,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii")
    sig = hmac.new(_session_secret(), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def _verify_token(token: str | None) -> str | None:
    if not token or "." not in token:
        return None
    b64, sig = token.rsplit(".", 1)
    try:
        expected = hmac.new(_session_secret(), b64.encode("ascii"), hashlib.sha256).hexdigest()
    except HTTPException:
        return None
    if not hmac.compare_digest(sig.encode("utf-8"), expected.encode("utf-8")):
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8"))
    except (ValueError, json.JSONDecodeError):
        return None
    if int(payload.get("exp", 0)) < int(time.time()):
        return None
    email = str(payload.get("email") or "").strip().casefold()
    if not email or email not in _allowed_emails():
        return None
    return email


def require_ops_user(request: Request) -> str:
    token = request.cookies.get(COOKIE_NAME)
    email = _verify_token(token)
    if not email:
        raise HTTPException(status_code=401, detail="Ops login required")
    return email


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _is_secure_cookie() -> bool:
    return os.getenv("OPS_COOKIE_SECURE", "true").strip().casefold() in {"1", "true", "yes", "on"}


# ---- Router Factory ----

def build_ops_router(
    *,
    get_db: Callable[[], Database],
    get_tms_client: Callable[[str], Any],
    start_conversation_fn: Callable[[dict[str, Any]], dict[str, Any]],
    process_customer_message_fn: Callable[[str, str], dict[str, Any]],
) -> APIRouter:
    router = APIRouter()

    # ------------------------------------------------------------
    # Auth
    # ------------------------------------------------------------

    @router.post("/api/ops/login")
    def ops_login(req: OpsLoginRequest, response: Response) -> dict[str, Any]:
        allowed = _allowed_emails()
        configured_password = _ops_password()
        if not allowed or not configured_password:
            raise HTTPException(
                status_code=503,
                detail="OPS_ALLOWED_EMAILS and OPS_PASSWORD must be configured on the server",
            )

        email = req.email.strip().casefold()
        email_ok = email in allowed
        password_ok = hmac.compare_digest(
            req.password.encode("utf-8"),
            configured_password.encode("utf-8"),
        )
        if not (email_ok and password_ok):
            raise HTTPException(status_code=401, detail="Invalid email or password")

        token = _sign_token(email)
        response.set_cookie(
            key=COOKIE_NAME,
            value=token,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            secure=_is_secure_cookie(),
        )
        return {"ok": True, "email": email}

    @router.post("/api/ops/logout")
    def ops_logout(response: Response) -> dict[str, bool]:
        response.delete_cookie(
            key=COOKIE_NAME,
            httponly=True,
            samesite="lax",
            secure=_is_secure_cookie(),
        )
        return {"ok": True}

    @router.get("/api/ops/me")
    def ops_me(request: Request) -> dict[str, Any]:
        email = require_ops_user(request)
        return {"ok": True, "email": email}

    # ------------------------------------------------------------
    # Metrics
    # ------------------------------------------------------------

    @router.get("/api/ops/metrics")
    def ops_metrics(request: Request) -> dict[str, Any]:
        require_ops_user(request)
        db = get_db()
        rows = db._fetchall(
            "SELECT awb, status, created_at, updated_at FROM conversations"
        )
        contacted_awbs = {r["awb"] for r in rows}
        resolved_awbs = {
            r["awb"] for r in rows
            if r["status"] in {"resolved", "closed"}
        }
        handed_awbs = {
            r["awb"] for r in rows
            if r["status"] in STAFF_OWNED_STATUSES
        }
        opted_out_awbs = {
            r["awb"] for r in rows
            if r["status"] == "opted_out"
        }

        # A shipment is rescued only after the TMS confirms a qualifying
        # delivery-saving action. RTO, opt-out, manual resolution, and a
        # merely resolved conversation do not count as rescued shipments.
        rescued_rows = db._fetchall(
            "SELECT DISTINCT awb FROM writes "
            "WHERE status = 'done' "
            "AND action IN ('reattempt', 'address', 'payment-mode')"
        )
        rescued_awbs = {r["awb"] for r in rescued_rows} & contacted_awbs

        # Calculate one duration per shipment, even if legacy data contains
        # more than one conversation row for the same AWB.
        by_awb: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            by_awb.setdefault(row["awb"], []).append(row)

        durations_min: list[float] = []
        for shipment_rows in by_awb.values():
            starts = [
                parsed
                for parsed in (_parse_iso(r.get("created_at")) for r in shipment_rows)
                if parsed is not None
            ]
            completions = [
                parsed
                for parsed in (
                    _parse_iso(r.get("updated_at"))
                    for r in shipment_rows
                    if r["status"] in {"resolved", "closed"}
                )
                if parsed is not None
            ]
            if starts and completions:
                elapsed = min(completions) - min(starts)
                if elapsed.total_seconds() >= 0:
                    durations_min.append(elapsed.total_seconds() / 60.0)

        contacted = len(contacted_awbs)
        rescued_pct = (
            round((len(rescued_awbs) / contacted) * 100.0, 1)
            if contacted else 0.0
        )
        median_ttr = round(statistics.median(durations_min), 1) if durations_min else 0.0

        return {
            "contacted": contacted,
            "resolved": len(resolved_awbs),
            "rescued_pct": rescued_pct,
            "median_time_to_resolve_minutes": median_ttr,
            "handed_to_staff": len(handed_awbs),
            "opted_out": len(opted_out_awbs),
            "pending_writes": len(db.get_pending_writes()),
        }

    # ------------------------------------------------------------
    # Conversations list & detail
    # ------------------------------------------------------------

    @router.get("/api/ops/conversations")
    def ops_list_conversations(
        request: Request,
        status: str | None = None,
        brand: str | None = None,
        reason_code: str | None = None,
        language: str | None = None,
        q: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        require_ops_user(request)
        db = get_db()
        clauses: list[str] = []
        params: list[Any] = []

        if status and status.strip():
            clauses.append("status = ?")
            params.append(status.strip())
        if brand and brand.strip():
            clauses.append("brand = ?")
            params.append(brand.strip())
        if reason_code and reason_code.strip():
            clauses.append("reason_code = ?")
            params.append(reason_code.strip())
        if language and language.strip():
            clauses.append("language = ?")
            params.append(language.strip())
        if q and q.strip():
            # LOWER(...) keeps substring search case-insensitive on both SQLite and Postgres.
            clauses.append("LOWER(awb) LIKE ?")
            params.append(f"%{q.strip().lower()}%")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_limit = max(1, min(limit, 200))
        params.append(safe_limit)

        rows = db._fetchall(
            f"""
            SELECT id, awb, brand, reason_code, language, status, created_at, updated_at
            FROM conversations
            {where_sql}
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            tuple(params),
        )
        # Filter options for UI dropdowns
        brands = [r["brand"] for r in db._fetchall("SELECT DISTINCT brand FROM conversations WHERE brand IS NOT NULL ORDER BY brand")]
        reasons = [r["reason_code"] for r in db._fetchall("SELECT DISTINCT reason_code FROM conversations WHERE reason_code IS NOT NULL ORDER BY reason_code")]
        languages = [r["language"] for r in db._fetchall("SELECT DISTINCT language FROM conversations WHERE language IS NOT NULL ORDER BY language")]
        statuses = [r["status"] for r in db._fetchall("SELECT DISTINCT status FROM conversations WHERE status IS NOT NULL ORDER BY status")]

        return {
            "items": rows,
            "filters": {
                "brands": brands,
                "reason_codes": reasons,
                "languages": languages,
                "statuses": statuses,
            },
        }

    @router.get("/api/ops/conversations/{conv_id}")
    def ops_get_conversation(conv_id: str, request: Request) -> dict[str, Any]:
        require_ops_user(request)
        detail = get_conversation_detail(get_db(), conv_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return detail

    # ------------------------------------------------------------
    # Human Takeover, Release, Manual Reply, Reminder, Poll
    # ------------------------------------------------------------

    @router.post("/api/ops/conversations/{conv_id}/takeover")
    def ops_takeover(conv_id: str, request: Request) -> dict[str, Any]:
        email = require_ops_user(request)
        db = get_db()
        conv = db.get_conversation(conv_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        if conv["status"] in TERMINAL_NO_TAKEOVER_STATUSES:
            raise HTTPException(
                status_code=409,
                detail=f"Cannot take over a {conv['status']} conversation",
            )

        state = dict(conv["state"])
        state["status"] = "human_takeover"
        state["taken_over_by"] = email
        # Omitting tms_api_key preserves the existing encrypted key via COALESCE in db.py.
        db.save_conversation(
            conv_id=conv_id,
            awb=conv["awb"],
            brand=conv.get("brand"),
            reason_code=conv.get("reason_code"),
            language=state.get("language"),
            status="human_takeover",
            state=state,
            phone_hash=conv.get("phone_hash"),
        )
        db.add_event(
            str(uuid.uuid4()),
            conv_id,
            conv["awb"],
            "HUMAN_TAKEOVER",
            detail="bot paused",
            reason=f"staff took over ({email})",
        )
        return {"ok": True, "status": "human_takeover"}

    @router.post("/api/ops/conversations/{conv_id}/release")
    def ops_release(conv_id: str, request: Request) -> dict[str, Any]:
        email = require_ops_user(request)
        db = get_db()
        conv = db.get_conversation(conv_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        if conv["status"] not in STAFF_OWNED_STATUSES:
            raise HTTPException(
                status_code=409,
                detail="Only conversations handed to staff can be released",
            )

        state = dict(conv["state"])
        state["status"] = "waiting_for_reply"
        state.pop("taken_over_by", None)
        db.save_conversation(
            conv_id=conv_id,
            awb=conv["awb"],
            brand=conv.get("brand"),
            reason_code=conv.get("reason_code"),
            language=state.get("language"),
            status="waiting_for_reply",
            state=state,
            phone_hash=conv.get("phone_hash"),
        )
        db.add_event(
            str(uuid.uuid4()),
            conv_id,
            conv["awb"],
            "HUMAN_RELEASED",
            detail="bot resumed",
            reason=f"staff released ({email})",
        )
        return {"ok": True, "status": "waiting_for_reply"}
    @router.post("/api/ops/conversations/{conv_id}/pending")
    def ops_mark_pending(conv_id: str, request: Request) -> dict[str, Any]:
        email = require_ops_user(request)
        db = get_db()
        conv = db.get_conversation(conv_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        if conv["status"] == "opted_out":
            raise HTTPException(
                status_code=409,
                detail="Customer has opted out and cannot be changed",
            )

        state = dict(conv["state"])
        state["status"] = "handed_to_staff"
        state["taken_over_by"] = email
        db.save_conversation(
            conv_id=conv_id,
            awb=conv["awb"],
            brand=conv.get("brand"),
            reason_code=conv.get("reason_code"),
            language=state.get("language"),
            status="handed_to_staff",
            state=state,
            phone_hash=conv.get("phone_hash"),
        )
        db.add_event(
            str(uuid.uuid4()),
            conv_id,
            conv["awb"],
            "MARKED_PENDING",
            detail="issue pending staff follow-up",
            reason=f"staff marked pending ({email})",
        )
        return {"ok": True, "status": "handed_to_staff"}

    @router.post("/api/ops/conversations/{conv_id}/resolve")
    def ops_mark_resolved(conv_id: str, request: Request) -> dict[str, Any]:
        email = require_ops_user(request)
        db = get_db()
        conv = db.get_conversation(conv_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        if conv["status"] == "opted_out":
            raise HTTPException(
                status_code=409,
                detail="Customer has opted out and cannot be changed",
            )

        state = dict(conv["state"])
        state["status"] = "resolved"
        state["resolved_by"] = email
        db.save_conversation(
            conv_id=conv_id,
            awb=conv["awb"],
            brand=conv.get("brand"),
            reason_code=conv.get("reason_code"),
            language=state.get("language"),
            status="resolved",
            state=state,
            phone_hash=conv.get("phone_hash"),
        )
        db.add_event(
            str(uuid.uuid4()),
            conv_id,
            conv["awb"],
            "HUMAN_RESOLVED",
            detail="issue marked resolved",
            reason=f"staff resolved ({email})",
        )
        return {"ok": True, "status": "resolved"}

    @router.post("/api/ops/conversations/{conv_id}/reply")
    def ops_manual_reply(conv_id: str, req: OpsReplyRequest, request: Request) -> dict[str, Any]:
        email = require_ops_user(request)
        db = get_db()
        conv = db.get_conversation(conv_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")

        msg_id = str(uuid.uuid4())
        db.add_message(msg_id, conv_id, "staff", req.text)
        db.add_event(
            str(uuid.uuid4()),
            conv_id,
            conv["awb"],
            "STAFF_MESSAGE",
            detail="manual reply sent",
            reason=f"sent by {email}",
        )
        return {"ok": True, "id": msg_id}

    @router.post("/api/ops/conversations/{conv_id}/remind")
    def ops_send_reminder(conv_id: str, request: Request) -> dict[str, Any]:
        require_ops_user(request)
        db = get_db()
        if db.get_conversation(conv_id) is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return send_reminder_if_due(db, conv_id, force=True)

    @router.post("/api/ops/poll")
    def ops_poll_batch(req: OpsPollRequest, request: Request) -> dict[str, Any]:
        require_ops_user(request)
        try:
            tms = get_tms_client(req.tms_api_key)
            return poll_open_ndrs(
                get_db(),
                tms,
                start_conversation_fn=start_conversation_fn,
                tms_api_key=req.tms_api_key,
                limit=req.limit,
            )
        except HTTPException:
            raise
        except Exception as exc:
            status = getattr(exc, "status", None)
            if status in {401, 403}:
                raise HTTPException(
                    status_code=401,
                    detail="Invalid or unauthorized TMS API key",
                )
            raise HTTPException(
                status_code=502,
                detail="Could not poll open NDRs from TMS",
            )

    # ------------------------------------------------------------
    # Customer-facing Chat API (no Ops login)
    # ------------------------------------------------------------

    @router.get("/api/chat/{conv_id}")
    def customer_get_chat(conv_id: str) -> dict[str, Any]:
        db = get_db()
        conv = db._fetchone(
            "SELECT id, awb, brand, status, language FROM conversations WHERE id = ?",
            (conv_id,),
        )
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return {
            "id": conv["id"],
            "awb": conv["awb"],
            "brand": conv["brand"],
            "status": conv["status"],
            "language": conv["language"],
            "messages": db.get_messages(conv_id),
        }

    @router.post("/api/chat/{conv_id}/messages")
    def customer_send_message(conv_id: str, req: CustomerMessageRequest) -> dict[str, Any]:
        return process_customer_message_fn(conv_id, req.text)

    return router