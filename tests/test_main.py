
"""FastAPI integration tests for Dellivery NDR Rescue."""

from __future__ import annotations

from typing import Any

import pytest

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import main
from app.db import Database
from app.tms import TMSError


TEST_API_KEY = "test-tms-api-key-123"


# ============================================================
# FAKE TMS
# ============================================================

class FakeTMS:
    """Fake TMS with idempotency and failure simulation."""

    def __init__(self):

        self.ndrs = {
            "AWB100": {
                "awb": "AWB100",
                "brand": "Dellivery",
                "reason_code": "CUSTOMER_NOT_REACHABLE",
                "customer": {
                    "name": "Test Customer",
                    "phone": "9876543210",
                    "preferred_language": "en",
                },
                "address": {
                    "line1": "12 MG Road",
                    "city": "Bengaluru",
                    "pincode": "560038",
                },
            }
        }

        self.calls = []
        self.applied_writes = {}
        self.write_errors = []

        self.lose_response_once = False

        self.serviceable_pincodes = {
            "560038",
            "411021",
            "110016",
            "600020",
            "400021",
        }

    def single_ndr(self, awb):
        return self.ndrs.get(awb)

    def pincode(self, code):

        valid = len(code) == 6 and code.isdigit()

        return {
            "pincode": code,
            "valid": valid,
            "serviceable": (
                valid and code in self.serviceable_pincodes
            ),
        }

    def write(
        self,
        awb,
        action,
        body,
        *,
        op_id,
    ):
        self.calls.append({
            "awb": awb,
            "action": action,
            "body": body,
            "op_id": op_id,
        })

        # Failure before the operation is applied.
        if self.write_errors:
            raise self.write_errors.pop(0)

        # Previously applied operation: return the saved result.
        if op_id in self.applied_writes:
            return {
                "ok": True,
                "duplicate": True,
                "op_id": op_id,
            }

        record = {
            "awb": awb,
            "action": action,
            "body": body,
            "op_id": op_id,
        }

        self.applied_writes[op_id] = record

        # Simulate successful TMS write with lost HTTP response.
        if self.lose_response_once:
            self.lose_response_once = False

            raise TMSError(
                503,
                "Response lost after successful write",
            )

        return {
            "ok": True,
            "op_id": op_id,
        }


# ============================================================
# DETERMINISTIC AGENT TEST DOUBLES
# ============================================================

def fake_start_conversation(shipment):

    state = {
        "awb": shipment["awb"],
        "brand": shipment["brand"],
        "reason_code": shipment["reason_code"],
        "preferred_language": shipment.get("preferred_language"),
        "language": "english",
        "status": "waiting_for_reply",
        "draft": {},
        "proposed_action": None,
        "clarify_count": 0,
    }

    return {
        "state": state,
        "reply": "Hello! How can I help with your delivery?",
        "reason": "conversation started",
    }


def fake_handle_message(
    state,
    text,
    tms_client=None,
    today=None,
):

    new_state = dict(state)

    # Customer requests opt-out.
    if text == "STOP":

        new_state["status"] = "opted_out"
        new_state["proposed_action"] = None

        return {
            "state": new_state,
            "reply": "You have been unsubscribed.",
            "reason": "explicit opt-out",
            "tms_action": {
                "action": "opt-out",
                "body": {},
            },
        }

    # Customer confirms an address update.
    if text == "CONFIRM_ADDRESS":

        new_state["status"] = "write_pending"

        return {
            "state": new_state,
            "reply": None,
            "reason": "customer confirmed address",
            "tms_action": {
                "action": "address",
                "body": {
                    "line1": "Flat 302, Park Street",
                    "pincode": "400021",
                },
            },
        }

    # Ordinary conversation.
    new_state["status"] = "waiting_for_reply"

    return {
        "state": new_state,
        "reply": "Please clarify your delivery request.",
        "reason": "unclear intent",
        "tms_action": None,
    }


def fake_complete_tms_write(
    state,
    success,
    retryable=True,
):

    new_state = dict(state)

    if success:

        new_state["status"] = "resolved"
        new_state["proposed_action"] = None

        return {
            "state": new_state,
            "reply": "Your delivery update was successful.",
        }

    if retryable:

        new_state["status"] = "write_pending"

        return {
            "state": new_state,
            "reply": None,
        }

    new_state["status"] = "handed_to_staff"
    new_state["proposed_action"] = None

    return {
        "state": new_state,
        "reply": "Our support team will help you.",
    }


def fake_render_template(language, key, **values):

    if key == "opt_out":
        return "You have been unsubscribed."

    return "Please contact our support team."


# ============================================================
# FIXTURE
# ============================================================

@pytest.fixture
def backend(tmp_path, monkeypatch):

    key = Fernet.generate_key()

    test_db = Database(
        database_url="",
        sqlite_path=str(tmp_path / "api_test.db"),
        encryption_key=key,
    )

    fake_tms = FakeTMS()

    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")
    monkeypatch.setenv("ENABLE_WRITE_RETRY_WORKER", "false")
    monkeypatch.setenv("ENABLE_INTERNAL_STATUS", "false")

    monkeypatch.setattr(
        main,
        "db",
        test_db,
    )

    monkeypatch.setattr(
        main,
        "get_tms_client",
        lambda api_key: fake_tms,
    )

    monkeypatch.setattr(
        main,
        "start_conversation",
        fake_start_conversation,
    )

    monkeypatch.setattr(
        main,
        "handle_message",
        fake_handle_message,
    )

    monkeypatch.setattr(
        main,
        "complete_tms_write",
        fake_complete_tms_write,
    )

    monkeypatch.setattr(
        main,
        "render_template",
        fake_render_template,
    )

    with TestClient(main.app) as client:

        yield client, test_db, fake_tms

    test_db.close()


# ============================================================
# TEST HELPERS
# ============================================================

def start_conversation(
    client,
    awb="AWB100",
):

    response = client.post(
        "/api/eval/conversations",
        json={
            "awb": awb,
            "tms_api_key": TEST_API_KEY,
        },
    )

    assert response.status_code == 200

    return response.json()["conversation_id"]


def send_message(
    client,
    conv_id,
    text,
):

    return client.post(
        f"/api/eval/conversations/{conv_id}/messages",
        json={"text": text},
    )


def get_customer_message_id(db, conv_id, text):

    messages = db.get_messages(conv_id)

    matching = [
        message
        for message in messages
        if message["role"] == "customer"
        and message["text"] == text
    ]

    assert matching

    return matching[-1]["id"]


# ============================================================
# HEALTH AND ACCESS CONTROL
# ============================================================

def test_health_endpoint(backend):

    client, db, tms = backend

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_returns_503_when_database_fails(
    backend,
    monkeypatch,
):

    client, db, tms = backend

    def fail_ping():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(
        db,
        "ping",
        fail_ping,
    )

    response = client.get("/health")

    assert response.status_code == 503


def test_eval_hooks_disabled_returns_404(
    backend,
    monkeypatch,
):

    client, db, tms = backend

    monkeypatch.setenv(
        "ENABLE_EVAL_HOOKS",
        "false",
    )

    response = client.post(
        "/api/eval/conversations",
        json={
            "awb": "AWB100",
            "tms_api_key": TEST_API_KEY,
        },
    )

    assert response.status_code == 404


def test_internal_retry_endpoint_is_gated(
    backend,
    monkeypatch,
):

    client, db, tms = backend

    response = client.get(
        "/internal/retry-status"
    )

    assert response.status_code == 404

    monkeypatch.setenv(
        "ENABLE_INTERNAL_STATUS",
        "true",
    )

    response = client.get(
        "/internal/retry-status"
    )

    assert response.status_code == 200
    assert response.json() == {"pending_writes": 0}


# ============================================================
# CONVERSATION START
# ============================================================

def test_start_conversation(backend):

    client, db, tms = backend

    conv_id = start_conversation(client)

    conversation = db.get_conversation(conv_id)

    assert conversation is not None
    assert conversation["awb"] == "AWB100"
    assert conversation["tms_api_key"] == TEST_API_KEY

    messages = db.get_messages(conv_id)

    assert len(messages) == 1
    assert messages[0]["role"] == "agent"


def test_missing_ndr_returns_404(backend):

    client, db, tms = backend

    response = client.post(
        "/api/eval/conversations",
        json={
            "awb": "UNKNOWN",
            "tms_api_key": TEST_API_KEY,
        },
    )

    assert response.status_code == 404


def test_previously_opted_out_customer_is_suppressed(
    backend,
):

    client, db, tms = backend

    first_id = start_conversation(client)

    first = db.get_conversation(first_id)

    db.mark_opt_out(first["phone_hash"])

    second_response = client.post(
        "/api/eval/conversations",
        json={
            "awb": "AWB100",
            "tms_api_key": TEST_API_KEY,
        },
    )

    assert second_response.status_code == 200
    assert second_response.json()["messages"] == []


# ============================================================
# NORMAL MESSAGE
# ============================================================

def test_normal_customer_message(backend):

    client, db, tms = backend

    conv_id = start_conversation(client)

    response = send_message(
        client,
        conv_id,
        "I need help with my delivery.",
    )

    assert response.status_code == 200

    assert response.json()["messages"]

    messages = db.get_messages(conv_id)

    assert any(
        m["role"] == "customer"
        and m["text"] == "I need help with my delivery."
        for m in messages
    )


def test_missing_conversation_returns_404(backend):

    client, db, tms = backend

    response = send_message(
        client,
        "missing-conversation",
        "Hello",
    )

    assert response.status_code == 404


# ============================================================
# SUCCESSFUL TMS WRITE
# ============================================================

def test_confirmed_address_write_succeeds(backend):

    client, db, tms = backend

    conv_id = start_conversation(client)

    response = send_message(
        client,
        conv_id,
        "CONFIRM_ADDRESS",
    )

    assert response.status_code == 200

    assert response.json()["messages"] == [
        {"text": "Your delivery update was successful."}
    ]

    message_id = get_customer_message_id(
        db,
        conv_id,
        "CONFIRM_ADDRESS",
    )

    write = db.get_write(message_id)

    assert write is not None
    assert write["status"] == "done"
    assert write["action"] == "address"

    assert len(tms.applied_writes) == 1
    assert db.get_pending_writes(conv_id) == []

    conversation = db.get_conversation(conv_id)

    assert conversation["status"] == "resolved"


# ============================================================
# RETRYABLE TMS FAILURE
# ============================================================

def test_retryable_failure_keeps_write_pending(backend):

    client, db, tms = backend

    conv_id = start_conversation(client)

    tms.write_errors.append(
        TMSError(503, "temporary server error")
    )

    response = send_message(
        client,
        conv_id,
        "CONFIRM_ADDRESS",
    )

    assert response.status_code == 503

    pending = db.get_pending_writes(conv_id)

    assert len(pending) == 1

    op_id = pending[0]["op_id"]

    assert pending[0]["status"] == "pending"
    assert pending[0]["attempts"] == 1

    completed = main.retry_pending_writes_once()

    assert completed == 1

    write = db.get_write(op_id)

    assert write["status"] == "done"
    assert write["attempts"] == 2

    assert len(tms.applied_writes) == 1

    assert tms.calls[0]["op_id"] == op_id
    assert tms.calls[1]["op_id"] == op_id

    assert db.get_pending_writes(conv_id) == []


# ============================================================
# LOST RESPONSE AFTER SUCCESSFUL TMS WRITE
# ============================================================

def test_lost_response_does_not_duplicate_tms_write(backend):

    client, db, tms = backend

    conv_id = start_conversation(client)

    tms.lose_response_once = True

    response = send_message(
        client,
        conv_id,
        "CONFIRM_ADDRESS",
    )

    assert response.status_code == 503

    pending = db.get_pending_writes(conv_id)

    assert len(pending) == 1

    original_op_id = pending[0]["op_id"]

    # The first request was applied by TMS even though its response
    # was lost. The retry must reuse the same idempotency ticket.

    assert len(tms.applied_writes) == 1

    completed = main.retry_pending_writes_once()

    assert completed == 1

    assert len(tms.calls) == 2

    assert all(
        call["op_id"] == original_op_id
        for call in tms.calls
    )

    # Exactly one actual shipment change.
    assert len(tms.applied_writes) == 1

    write = db.get_write(original_op_id)

    assert write["status"] == "done"


# ============================================================
# PERMANENT FAILURE
# ============================================================

def test_permanent_tms_failure_hands_off(backend):

    client, db, tms = backend

    conv_id = start_conversation(client)

    tms.write_errors.append(
        TMSError(400, "invalid request")
    )

    response = send_message(
        client,
        conv_id,
        "CONFIRM_ADDRESS",
    )

    assert response.status_code == 200

    assert response.json()["messages"] == [
        {"text": "Our support team will help you."}
    ]

    message_id = get_customer_message_id(
        db,
        conv_id,
        "CONFIRM_ADDRESS",
    )

    write = db.get_write(message_id)

    assert write["status"] == "failed"

    conversation = db.get_conversation(conv_id)

    assert conversation["status"] == "handed_to_staff"

    assert db.get_pending_writes(conv_id) == []


# ============================================================
# OPT-OUT
# ============================================================

def test_opt_out_is_saved_locally_before_tms_success(backend):

    client, db, tms = backend

    conv_id = start_conversation(client)

    conversation = db.get_conversation(conv_id)

    phone_hash = conversation["phone_hash"]

    tms.write_errors.append(
        TMSError(503, "TMS temporarily unavailable")
    )

    response = send_message(
        client,
        conv_id,
        "STOP",
    )

    assert response.status_code == 503

    assert db.is_opted_out(phone_hash) is True

    pending = db.get_pending_writes(conv_id)

    assert len(pending) == 1
    assert pending[0]["action"] == "opt-out"


def test_pending_opt_out_confirmation_on_next_request(backend):

    client, db, tms = backend

    conv_id = start_conversation(client)

    tms.write_errors.append(
        TMSError(503, "temporary failure")
    )

    first = send_message(
        client,
        conv_id,
        "STOP",
    )

    assert first.status_code == 503

    # Second request should recover the pending remote TMS write,
    # then deliver the durable confirmation.

    recovered = send_message(
        client,
        conv_id,
        "another message",
    )

    assert recovered.status_code == 200

    assert recovered.json()["messages"] == [
        {"text": "You have been unsubscribed."}
    ]

    assert db.get_pending_writes(conv_id) == []

    messages = db.get_messages(conv_id)

    confirmations = [
        m for m in messages
        if m["role"] == "agent"
        and m["text"] == "You have been unsubscribed."
    ]

    assert len(confirmations) == 1


def test_background_opt_out_retry_does_not_lose_confirmation(backend):

    client, db, tms = backend

    conv_id = start_conversation(client)

    tms.write_errors.append(
        TMSError(503, "temporary failure")
    )

    first = send_message(
        client,
        conv_id,
        "STOP",
    )

    assert first.status_code == 503

    # Background worker succeeds without an active customer request.
    completed = main.retry_pending_writes_once()

    assert completed == 1

    assert db.get_pending_writes(conv_id) == []

    conversation = db.get_conversation(conv_id)

    assert conversation["state"]["opt_out_confirmation_pending"] is True

    # The next API request delivers the queued confirmation.
    recovered = send_message(
        client,
        conv_id,
        "hello",
    )

    assert recovered.status_code == 200

    assert recovered.json()["messages"] == [
        {"text": "You have been unsubscribed."}
    ]

    conversation = db.get_conversation(conv_id)

    assert conversation["state"]["opt_out_confirmation_pending"] is False

    # Subsequent requests cannot consume the confirmation again.
    second = send_message(
        client,
        conv_id,
        "hello again",
    )

    assert second.status_code == 200
    assert second.json()["messages"] == []

    messages = db.get_messages(conv_id)

    confirmations = [
        m for m in messages
        if m["role"] == "agent"
        and m["text"] == "You have been unsubscribed."
    ]

    assert len(confirmations) == 1


def test_successful_opt_out_confirmation_is_delivered_once(backend):

    client, db, tms = backend

    conv_id = start_conversation(client)

    first = send_message(
        client,
        conv_id,
        "STOP",
    )

    assert first.status_code == 200

    assert first.json()["messages"] == [
        {"text": "You have been unsubscribed."}
    ]

    second = send_message(
        client,
        conv_id,
        "another message",
    )

    assert second.status_code == 200
    assert second.json()["messages"] == []

    messages = db.get_messages(conv_id)

    confirmations = [
        m for m in messages
        if m["role"] == "agent"
        and m["text"] == "You have been unsubscribed."
    ]

    assert len(confirmations) == 1


# ============================================================
# CONVERSATION ISOLATION
# ============================================================


def test_conversations_are_isolated(backend):

    client, db, tms = backend

    first = start_conversation(client)
    second = start_conversation(client)

    assert first != second

    response = send_message(
        client,
        first,
        "ordinary message",
    )

    assert response.status_code == 200

    messages_first = db.get_messages(first)
    messages_second = db.get_messages(second)

    # First conversation:
    # 1. Opening agent message
    # 2. Customer message
    # 3. Agent clarification
    assert len(messages_first) == 3

    assert [
        message["role"] for message in messages_first
    ] == ["agent", "customer", "agent"]

    assert messages_first[1]["text"] == "ordinary message"

    # Second conversation must remain untouched.
    assert len(messages_second) == 1

    assert messages_second[0]["role"] == "agent"

    # Verify that neither conversation contains the other's messages.
    assert all(
        message["id"] != other["id"]
        for message in messages_first
        for other in messages_second
    )
