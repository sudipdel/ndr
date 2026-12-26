"""Database tests for Dellivery NDR Rescue.

Uses isolated SQLite databases.
Tests persistence, encryption, transaction safety,
idempotency, opt-outs and one-time confirmations.
"""

from __future__ import annotations

import pytest

from cryptography.fernet import Fernet

from app.db import Database, DuplicateAWBError


def make_key() -> str:
    return Fernet.generate_key().decode("ascii")


@pytest.fixture
def db(tmp_path):
    """Create an isolated SQLite database for each test."""

    database = Database(
        database_url="",
        sqlite_path=str(tmp_path / "test.db"),
        encryption_key=make_key(),
    )

    yield database

    database.close()


def save_conversation(
    db,
    conv_id="conv-1",
    *,
    api_key="test-api-key-123",
    status="waiting_for_reply",
    extra_state=None,
):
    state = {
        "awb": "AWB100",
        "brand": "Dellivery",
        "language": "english",
        "status": status,
        "draft": {},
        "proposed_action": None,
    }

    if extra_state:
        state.update(extra_state)

    db.save_conversation(
        conv_id=conv_id,
        awb="AWB100",
        brand="Dellivery",
        reason_code="CUSTOMER_NOT_REACHABLE",
        language="english",
        status=status,
        state=state,
        tms_api_key=api_key,
        phone_hash="phone-hash-100",
    )

    return state


# ============================================================
# SCHEMA AND CONNECTION
# ============================================================

def test_database_ping_and_schema(db):

    assert db.ping() is True

    tables = {
        row["name"]
        for row in db._fetchall(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }

    assert {
        "conversations",
        "messages",
        "writes",
        "events",
        "opt_outs",
        "conversation_awb_claims",
    }.issubset(tables)

    assert "reason" in db._table_columns("events")

    assert "tms_api_key_enc" in db._table_columns(
        "conversations"
    )


def test_new_conversation_cannot_claim_an_existing_awb(db):
    save_conversation(db, conv_id="conv-awb-owner")

    with pytest.raises(DuplicateAWBError):
        save_conversation(db, conv_id="conv-awb-duplicate")

    rows = db._fetchall(
        "SELECT id FROM conversations WHERE awb = ?",
        ("AWB100",),
    )
    assert [row["id"] for row in rows] == ["conv-awb-owner"]


def test_legacy_duplicate_awbs_are_preserved_and_backfilled(tmp_path):
    path = str(tmp_path / "legacy-duplicates.sqlite3")
    key = make_key()
    first = Database(database_url="", sqlite_path=path, encryption_key=key)
    save_conversation(first, conv_id="legacy-first")
    first.save_conversation(
        conv_id="legacy-second",
        awb="AWB100",
        brand="Dellivery",
        reason_code="CUSTOMER_NOT_REACHABLE",
        language="english",
        status="waiting_for_reply",
        state={"status": "waiting_for_reply", "language": "english", "demo": True},
        tms_api_key="test-api-key-123",
        phone_hash="phone-hash-100",
        enforce_awb_unique=False,
    )
    first._execute(
        "UPDATE conversations SET created_at = ? WHERE id = ?",
        ("2026-01-01T00:00:00+00:00", "legacy-first"),
    )
    first._execute(
        "UPDATE conversations SET created_at = ? WHERE id = ?",
        ("2026-01-02T00:00:00+00:00", "legacy-second"),
    )
    first._execute("DELETE FROM conversation_awb_claims WHERE awb = ?", ("AWB100",))
    first.close()

    migrated = Database(database_url="", sqlite_path=path, encryption_key=key)
    try:
        # Migration does not delete or rewrite either historical conversation.
        rows = migrated._fetchall(
            "SELECT id FROM conversations WHERE awb = ? ORDER BY id",
            ("AWB100",),
        )
        assert {row["id"] for row in rows} == {"legacy-first", "legacy-second"}

        claim = migrated._fetchone(
            "SELECT conversation_id FROM conversation_awb_claims WHERE awb = ?",
            ("AWB100",),
        )
        assert claim["conversation_id"] == "legacy-first"
    finally:
        migrated.close()


# ============================================================
# ENCRYPTION
# ============================================================

def test_api_key_encrypted_at_rest(db):

    secret = "secret-tms-key-987654"

    save_conversation(
        db,
        api_key=secret,
    )

    raw = db._fetchone(
        """
        SELECT tms_api_key_enc
        FROM conversations
        WHERE id = ?
        """,
        ("conv-1",),
    )

    assert raw is not None
    assert raw["tms_api_key_enc"] != secret
    assert secret not in raw["tms_api_key_enc"]

    conversation = db.get_conversation("conv-1")

    assert conversation["tms_api_key"] == secret


def test_missing_encryption_key_rejects_api_key_storage(
    tmp_path,
    monkeypatch,
):

    monkeypatch.delenv(
        "TMS_API_KEY_ENCRYPTION_KEY",
        raising=False,
    )

    database = Database(
        database_url="",
        sqlite_path=str(tmp_path / "no_key.db"),
        encryption_key=None,
    )

    try:

        with pytest.raises(
            RuntimeError,
            match="TMS_API_KEY_ENCRYPTION_KEY",
        ):

            save_conversation(
                database,
                api_key="secret-key",
            )

    finally:
        database.close()


def test_invalid_fernet_key_is_rejected(tmp_path):

    with pytest.raises(
        ValueError,
        match="valid Fernet key",
    ):

        Database(
            database_url="",
            sqlite_path=str(tmp_path / "invalid.db"),
            encryption_key="invalid-encryption-key",
        )


def test_wrong_encryption_key_cannot_decrypt(tmp_path):

    key_one = make_key()
    key_two = make_key()

    first = Database(
        database_url="",
        sqlite_path=str(tmp_path / "encrypted.db"),
        encryption_key=key_one,
    )

    save_conversation(
        first,
        api_key="secret-key",
    )

    first.close()

    second = Database(
        database_url="",
        sqlite_path=str(tmp_path / "encrypted.db"),
        encryption_key=key_two,
    )

    try:

        with pytest.raises(RuntimeError, match="Could not decrypt"):

            second.get_conversation("conv-1")

    finally:
        second.close()


# ============================================================
# CONVERSATION PERSISTENCE
# ============================================================

def test_save_and_get_conversation(db):

    save_conversation(db)

    result = db.get_conversation("conv-1")

    assert result is not None
    assert result["awb"] == "AWB100"
    assert result["brand"] == "Dellivery"
    assert result["language"] == "english"
    assert result["status"] == "waiting_for_reply"

    assert isinstance(result["state"], dict)


def test_update_conversation_does_not_erase_credentials(db):

    save_conversation(db)

    updated_state = {
        "awb": "AWB100",
        "language": "hindi",
        "status": "waiting_for_details",
    }

    db.save_conversation(
        conv_id="conv-1",
        awb="AWB100",
        brand="Dellivery",
        reason_code="CUSTOMER_NOT_REACHABLE",
        language="hindi",
        status="waiting_for_details",
        state=updated_state,
    )

    result = db.get_conversation("conv-1")

    assert result["language"] == "hindi"
    assert result["tms_api_key"] == "test-api-key-123"


# ============================================================
# PENDING WRITE AND IDEMPOTENCY
# ============================================================

def test_save_pending_write(db):

    save_conversation(db)

    body = {
        "line1": "Flat 302, Shanti Apartments",
        "pincode": "400021",
    }

    write = db.save_pending_write(
        write_id="write-1",
        conv_id="conv-1",
        awb="AWB100",
        action="address",
        body=body,
        op_id="operation-123",
        state={
            "status": "write_pending",
            "language": "english",
        },
        language="english",
        conversation_status="write_pending",
    )

    assert write["status"] == "pending"
    assert write["op_id"] == "operation-123"
    assert write["body"] == body

    assert len(db.get_pending_writes("conv-1")) == 1


def test_duplicate_operation_id_is_idempotent(db):

    save_conversation(db)

    kwargs = {
        "conv_id": "conv-1",
        "awb": "AWB100",
        "action": "address",
        "body": {"pincode": "400021"},
        "op_id": "operation-123",
        "state": {"status": "write_pending"},
        "language": "english",
        "conversation_status": "write_pending",
    }

    first = db.save_pending_write(
        write_id="write-1",
        **kwargs,
    )

    second = db.save_pending_write(
        write_id="write-2",
        **kwargs,
    )

    assert first["id"] == second["id"]

    assert len(
        db.get_pending_writes("conv-1")
    ) == 1


def test_reusing_operation_id_with_different_body_fails(db):

    save_conversation(db)

    db.save_pending_write(
        write_id="write-1",
        conv_id="conv-1",
        awb="AWB100",
        action="address",
        body={"pincode": "400021"},
        op_id="operation-123",
        state={"status": "write_pending"},
        language="english",
        conversation_status="write_pending",
    )

    with pytest.raises(
        RuntimeError,
        match="different action/body",
    ):

        db.save_pending_write(
            write_id="write-2",
            conv_id="conv-1",
            awb="AWB100",
            action="address",
            body={"pincode": "110016"},
            op_id="operation-123",
            state={"status": "write_pending"},
            language="english",
            conversation_status="write_pending",
        )


def test_pending_write_and_conversation_state_are_atomic(db):

    save_conversation(db)

    db.save_pending_write(
        write_id="write-1",
        conv_id="conv-1",
        awb="AWB100",
        action="reattempt",
        body={"date": "2026-12-26", "slot": "morning"},
        op_id="operation-123",
        state={"status": "write_pending"},
        language="english",
        conversation_status="write_pending",
    )

    conversation = db.get_conversation("conv-1")

    assert conversation["status"] == "write_pending"

    assert len(db.get_pending_writes("conv-1")) == 1


def test_pending_write_rolls_back_for_missing_conversation(db):

    with pytest.raises(KeyError):

        db.save_pending_write(
            write_id="write-1",
            conv_id="missing",
            awb="AWB100",
            action="address",
            body={"pincode": "400021"},
            op_id="operation-123",
            state={"status": "write_pending"},
            language="english",
            conversation_status="write_pending",
        )

    assert db.get_write("operation-123") is None


# ============================================================
# ATTEMPTS AND COMPLETION
# ============================================================

def test_attempt_counter(db):

    save_conversation(db)

    db.save_pending_write(
        write_id="write-1",
        conv_id="conv-1",
        awb="AWB100",
        action="address",
        body={"pincode": "400021"},
        op_id="operation-123",
        state={"status": "write_pending"},
        language="english",
        conversation_status="write_pending",
    )

    assert db.increment_write_attempt("operation-123") == 1
    assert db.increment_write_attempt("operation-123") == 2

    assert db.get_write("operation-123")["attempts"] == 2


def test_finish_write_updates_both_records(db):

    save_conversation(db)

    db.save_pending_write(
        write_id="write-1",
        conv_id="conv-1",
        awb="AWB100",
        action="address",
        body={"pincode": "400021"},
        op_id="operation-123",
        state={"status": "write_pending"},
        language="english",
        conversation_status="write_pending",
    )

    db.finish_write(
        op_id="operation-123",
        conv_id="conv-1",
        write_status="done",
        state={"status": "resolved"},
        language="english",
        conversation_status="resolved",
        attempts=1,
    )

    assert db.get_write("operation-123")["status"] == "done"

    assert db.get_conversation("conv-1")["status"] == "resolved"

    assert db.get_pending_writes("conv-1") == []


# ============================================================
# MESSAGES AND EVENTS
# ============================================================

def test_messages_and_events(db):

    save_conversation(db)

    db.add_message(
        "message-1",
        "conv-1",
        "customer",
        "Hello",
    )

    db.add_message(
        "message-2",
        "conv-1",
        "agent",
        "How can I help?",
    )

    assert len(db.get_messages("conv-1")) == 2

    db.add_event(
        "event-1",
        "conv-1",
        "AWB100",
        "CUSTOMER_MESSAGE",
        detail="Message received",
        reason="Customer contacted support",
    )

    events = db.get_events("conv-1")

    assert len(events) == 1
    assert events[0]["reason"] == "Customer contacted support"


# ============================================================
# OPT-OUT
# ============================================================

def test_opt_out_storage_is_idempotent(db):

    save_conversation(db)

    assert db.is_opted_out("phone-hash-100") is False

    db.mark_opt_out("phone-hash-100")
    db.mark_opt_out("phone-hash-100")

    assert db.is_opted_out("phone-hash-100") is True


def test_pending_opt_out_is_saved_atomically(db):

    save_conversation(db)

    state = {
        "status": "opted_out",
        "language": "english",
        "opt_out_confirmation_pending": False,
    }

    db.save_pending_write(
        write_id="write-optout",
        conv_id="conv-1",
        awb="AWB100",
        action="opt-out",
        body={},
        op_id="optout-operation",
        state=state,
        language="english",
        conversation_status="opted_out",
        opt_out_phone_hash="phone-hash-100",
    )

    assert db.is_opted_out("phone-hash-100") is True

    assert db.get_conversation("conv-1")["status"] == "opted_out"

    assert len(db.get_pending_writes("conv-1")) == 1


def test_opt_out_confirmation_can_only_be_consumed_once(db):

    save_conversation(
        db,
        status="opted_out",
        extra_state={
            "opt_out_confirmation_pending": True,
        },
    )

    delivered = db.consume_opt_out_confirmation(
        conv_id="conv-1",
        message_id="confirmation-1",
        reply="You have been unsubscribed.",
    )

    assert delivered is True

    second_attempt = db.consume_opt_out_confirmation(
        conv_id="conv-1",
        message_id="confirmation-2",
        reply="You have been unsubscribed.",
    )

    assert second_attempt is False

    messages = db.get_messages("conv-1")

    confirmations = [
        m for m in messages
        if m["text"] == "You have been unsubscribed."
    ]

    assert len(confirmations) == 1

    conversation = db.get_conversation("conv-1")

    assert conversation["state"]["opt_out_confirmation_pending"] is False


def test_opt_out_confirmation_without_pending_flag_does_nothing(db):

    save_conversation(db)

    result = db.consume_opt_out_confirmation(
        conv_id="conv-1",
        message_id="confirmation-1",
        reply="You have been unsubscribed.",
    )

    assert result is False
    assert db.get_messages("conv-1") == []


# ============================================================
# RESTART PERSISTENCE
# ============================================================

def test_database_survives_restart(tmp_path):

    key = make_key()
    path = str(tmp_path / "persistent.db")

    first = Database(
        database_url="",
        sqlite_path=path,
        encryption_key=key,
    )

    save_conversation(
        first,
        api_key="persistent-secret",
    )

    first.mark_opt_out("phone-hash-100")

    first.close()

    second = Database(
        database_url="",
        sqlite_path=path,
        encryption_key=key,
    )

    try:

        conversation = second.get_conversation("conv-1")

        assert conversation["tms_api_key"] == "persistent-secret"
        assert second.is_opted_out("phone-hash-100") is True

    finally:
        second.close()

