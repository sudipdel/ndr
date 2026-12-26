"""Unit tests for Step 9 workflows in app/worker.py."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

from cryptography.fernet import Fernet

from app import worker
from app.db import Database
from app.rules import hash_phone
from app.worker import (
    get_conversation_detail,
    poll_open_ndrs,
    process_due_reminders,
    send_reminder_if_due,
)


class FakePollingTMS:
    """Matches TMSClient.ndr_events(status='open') lazy generator contract."""

    def __init__(self, ndrs):
        self._ndrs = ndrs
        self.yielded = 0

    def ndr_events(self, status="open"):
        assert status == "open"
        for item in self._ndrs:
            self.yielded += 1
            yield item


def _fake_start(shipment):
    return {
        "state": {
            "awb": shipment["awb"],
            "brand": shipment["brand"],
            "reason_code": shipment["reason_code"],
            "language": shipment.get("preferred_language") or "english",
            "status": "waiting_for_reply",
            "proposed_action": None,
            "draft": {},
        },
        "reply": f"Hi! Delivery failed for {shipment['awb']}.",
        "reason": "opening sent",
    }


def _make_db(tmp_path):
    return Database(
        database_url="",
        sqlite_path=str(tmp_path / "worker_test.sqlite3"),
        encryption_key=Fernet.generate_key(),
    )


def test_single_reminder_and_no_reply_handoff(tmp_path):
    db = _make_db(tmp_path)
    try:
        db.save_conversation(
            conv_id="c-silent",
            awb="AWB-900",
            brand="Wakefit",
            reason_code="CUSTOMER_NOT_REACHABLE",
            language="hinglish",
            status="waiting_for_reply",
            state={"status": "waiting_for_reply", "language": "hinglish"},
            tms_api_key="sk_test_999999",
            phone_hash="ph-900",
        )

        t0 = datetime.now(timezone.utc)
        assert send_reminder_if_due(db, "c-silent", now=t0)["action"] == "not_due"

        t1 = t0 + timedelta(minutes=31)
        res1 = send_reminder_if_due(db, "c-silent", now=t1)
        assert res1["action"] == "reminder_sent"
        assert "reminder" in res1["text"].lower()

        res2 = send_reminder_if_due(db, "c-silent", force=True, now=t1 + timedelta(minutes=5))
        assert res2["action"] == "already_reminded"

        t2 = t1 + timedelta(minutes=65)
        res3 = send_reminder_if_due(db, "c-silent", now=t2)
        assert res3["action"] == "handed_to_staff"

        conv = db.get_conversation("c-silent")
        assert conv["status"] == "handed_to_staff"
        assert [e["event_type"] for e in db.get_events("c-silent")] == [
            "REMINDER_SENT",
            "NO_REPLY_HANDOFF",
        ]
    finally:
        db.close()


def test_reminder_does_not_default_to_english_when_language_missing(tmp_path):
    db = _make_db(tmp_path)
    try:
        db.save_conversation(
            conv_id="c-nolang",
            awb="AWB-905",
            brand="Wakefit",
            reason_code="CUSTOMER_NOT_REACHABLE",
            language=None,
            status="waiting_for_reply",
            state={"status": "waiting_for_reply", "language": None},
            tms_api_key="sk_test_999999",
        )
        res = send_reminder_if_due(db, "c-nolang", force=True)
        assert res["action"] == "skipped"
        assert res["reason"] == "unsupported_language"
        assert db.get_messages("c-nolang") == []
    finally:
        db.close()


def test_reminder_skipped_after_customer_replies(tmp_path):
    db = _make_db(tmp_path)
    try:
        db.save_conversation(
            conv_id="c-replied",
            awb="AWB-901",
            brand="Wakefit",
            reason_code="ADDRESS_ISSUE",
            language="english",
            status="waiting_for_reply",
            state={"status": "waiting_for_reply", "language": "english"},
            tms_api_key="sk_test_999999",
        )
        db.add_message("m-1", "c-replied", "customer", "Deliver tomorrow")
        res = send_reminder_if_due(db, "c-replied", force=True)
        assert res["action"] == "skipped"
        assert res["reason"] == "customer_already_replied"
    finally:
        db.close()


def test_poll_open_ndrs_is_lazy_bounded_and_deduplicates(tmp_path):
    db = _make_db(tmp_path)
    try:
        db.mark_opt_out(hash_phone("9876543210"))
        tms = FakePollingTMS([
            {"awb": "AWB-OPT", "brand": "B1", "reason_code": "COD_NOT_READY", "customer": {"phone": "9876543210"}},
            {"awb": "AWB-1", "brand": "B1", "reason_code": "CUSTOMER_NOT_REACHABLE", "customer": {"phone": "9111111111"}},
            {"awb": "AWB-2", "brand": "B1", "reason_code": "ADDRESS_ISSUE", "customer": {"phone": "9222222222"}},
            {"awb": "AWB-3", "brand": "B1", "reason_code": "ADDRESS_ISSUE", "customer": {"phone": "9333333333"}},
        ])

        first = poll_open_ndrs(
            db,
            tms,
            start_conversation_fn=_fake_start,
            tms_api_key="sk_batch_123456",
            limit=2,
        )
        assert first["started"] == 2
        assert first["scanned"] == 3
        assert tms.yielded == 3  # stopped lazily without reading AWB-3
        assert first["skipped_opt_out"] == 1
        assert first["skipped_existing"] == 0

        second = poll_open_ndrs(
            db,
            tms,
            start_conversation_fn=_fake_start,
            tms_api_key="sk_batch_123456",
            limit=2,
        )
        assert second["started"] == 1
        assert second["skipped_existing"] == 2
        assert second["skipped_opt_out"] == 1

        detail = get_conversation_detail(db, first["conversation_ids"][0])
        assert detail is not None
        assert "tms_api_key" not in detail
        assert "tms_api_key_enc" not in detail
        assert len(detail["messages"]) == 1
        assert len(detail["events"]) == 1
    finally:
        db.close()


def test_process_due_reminders_summary(tmp_path):
    db = _make_db(tmp_path)
    try:
        db.save_conversation(
            conv_id="c-due",
            awb="AWB-902",
            brand="Wakefit",
            reason_code="CUSTOMER_NOT_REACHABLE",
            language="english",
            status="waiting_for_reply",
            state={"status": "waiting_for_reply", "language": "english"},
            tms_api_key="sk_test_999999",
        )
        future = datetime.now(timezone.utc) + timedelta(minutes=45)
        summary = process_due_reminders(db, now=future)
        assert summary["checked"] == 1
        assert summary["reminders_sent"] == 1
        assert summary["handed_to_staff"] == 0
    finally:
        db.close()

def test_customer_reply_after_reminder_prevents_handoff(tmp_path):
    db = _make_db(tmp_path)
    try:
        db.save_conversation(
            conv_id="c-reply-after",
            awb="AWB-910",
            brand="Wakefit",
            reason_code="ADDRESS_ISSUE",
            language="english",
            status="waiting_for_reply",
            state={"language": "english"},
            tms_api_key="secret",
        )

        t0 = datetime.now(timezone.utc)
        reminder = send_reminder_if_due(
            db, "c-reply-after",
            force=True, now=t0
        )
        assert reminder["action"] == "reminder_sent"

        db.add_message(
            "m-reply",
            "c-reply-after",
            "customer",
            "Please deliver tomorrow."
        )

        result = send_reminder_if_due(
            db,
            "c-reply-after",
            now=t0 + timedelta(minutes=120)
        )

        assert result["action"] == "skipped"
        assert result["reason"] == "customer_already_replied"
        assert db.get_conversation("c-reply-after")["status"] == "waiting_for_reply"

        events = db.get_events("c-reply-after")
        assert len(events) == 1
        assert events[0]["event_type"] == "REMINDER_SENT"
    finally:
        db.close()


def test_opted_out_customer_never_receives_reminder(tmp_path):
    db = _make_db(tmp_path)
    try:
        phone_hash = hash_phone("9876543210")
        db.mark_opt_out(phone_hash)

        db.save_conversation(
            conv_id="c-optout",
            awb="AWB-911",
            brand="Wakefit",
            reason_code="CUSTOMER_NOT_REACHABLE",
            language="english",
            status="waiting_for_reply",
            state={"language": "english"},
            tms_api_key="secret",
            phone_hash=phone_hash,
        )

        result = send_reminder_if_due(
            db, "c-optout", force=True
        )

        assert result["action"] == "skipped"
        assert result["reason"] == "opted_out"
        assert db.get_messages("c-optout") == []
        assert db.get_events("c-optout") == []
    finally:
        db.close()


def test_handoff_is_idempotent(tmp_path):
    db = _make_db(tmp_path)
    try:
        db.save_conversation(
            conv_id="c-handoff",
            awb="AWB-912",
            brand="Wakefit",
            reason_code="CUSTOMER_NOT_REACHABLE",
            language="english",
            status="waiting_for_reply",
            state={
                "language": "english",
                "reminder_sent": True,
                "reminder_sent_at": (
                    datetime.now(timezone.utc) -
                    timedelta(minutes=90)
                ).isoformat(),
            },
            tms_api_key="secret",
        )

        now = datetime.now(timezone.utc)

        first = send_reminder_if_due(
            db, "c-handoff", now=now
        )
        second = send_reminder_if_due(
            db, "c-handoff", now=now
        )

        assert first["action"] == "handed_to_staff"
        assert second["action"] == "skipped"

        events = db.get_events("c-handoff")
        assert sum(
            e["event_type"] == "NO_REPLY_HANDOFF"
            for e in events
        ) == 1

        assert db.get_conversation("c-handoff")["status"] == "handed_to_staff"
    finally:
        db.close()


def test_polling_respects_max_scanned_limit(tmp_path):
    db = _make_db(tmp_path)
    try:
        ndrs = [
            {"awb": f"AWB-{i}", "customer": {}}
            for i in range(10)
        ]

        tms = FakePollingTMS(ndrs)

        result = poll_open_ndrs(
            db,
            tms,
            start_conversation_fn=_fake_start,
            tms_api_key="test-key",
            limit=10,
            max_scanned=3,
        )

        assert result["scanned"] == 3
        assert result["started"] == 3
        assert tms.yielded == 3
    finally:
        db.close()


def test_polling_skips_invalid_ndr_records(tmp_path):
    db = _make_db(tmp_path)
    try:
        tms = FakePollingTMS([
            None,
            "invalid-record",
            {},
            {"awb": "AWB-VALID", "customer": {}},
        ])

        result = poll_open_ndrs(
            db,
            tms,
            start_conversation_fn=_fake_start,
            tms_api_key="test-key",
            limit=5,
        )

        assert result["scanned"] == 4
        assert result["skipped_invalid"] == 3
        assert result["started"] == 1
    finally:
        db.close()


def test_concurrent_pollers_cannot_create_duplicate_awb_conversations(tmp_path):
    shared_path = str(tmp_path / "shared_worker_test.sqlite3")
    shared_key = Fernet.generate_key()
    db_one = Database(
        database_url="",
        sqlite_path=shared_path,
        encryption_key=shared_key,
    )
    db_two = Database(
        database_url="",
        sqlite_path=shared_path,
        encryption_key=shared_key,
    )
    rendezvous = Barrier(2)
    try:
        ndr = {
            "awb": "AWB-CONCURRENT",
            "brand": "Wakefit",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "customer": {},
        }

        def synchronized_start(shipment):
            # Ensure both pollers pass the optimistic read-before-create check.
            rendezvous.wait(timeout=5)
            return _fake_start(shipment)

        def run_poll(index):
            return poll_open_ndrs(
                db_one if index == 0 else db_two,
                FakePollingTMS([ndr]),
                start_conversation_fn=synchronized_start,
                tms_api_key="test-key",
                limit=1,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run_poll, range(2)))

        assert sum(result["started"] for result in results) == 1
        assert sum(result["skipped_existing"] for result in results) == 1
        assert sum(result["failed"] for result in results) == 0

        rows = db_one._fetchall(
            "SELECT id FROM conversations WHERE awb = ?",
            ("AWB-CONCURRENT",),
        )
        assert len(rows) == 1
    finally:
        db_one.close()
        db_two.close()


def test_concurrent_workers_claim_only_one_reminder(tmp_path, monkeypatch):
    shared_path = str(tmp_path / "shared_reminder_test.sqlite3")
    shared_key = Fernet.generate_key()
    db_one = Database(
        database_url="",
        sqlite_path=shared_path,
        encryption_key=shared_key,
    )
    db_two = Database(
        database_url="",
        sqlite_path=shared_path,
        encryption_key=shared_key,
    )
    rendezvous = Barrier(2)
    try:
        db_one.save_conversation(
            conv_id="c-concurrent-reminder",
            awb="AWB-REMINDER-RACE",
            brand="Wakefit",
            reason_code="CUSTOMER_NOT_REACHABLE",
            language="english",
            status="waiting_for_reply",
            state={"status": "waiting_for_reply", "language": "english"},
            tms_api_key="test-key",
        )

        original_claim = worker._claim_and_record_reminder

        def synchronized_claim(*args, **kwargs):
            # Force both workers to attempt the CAS from the same old state.
            rendezvous.wait(timeout=5)
            return original_claim(*args, **kwargs)

        monkeypatch.setattr(worker, "_claim_and_record_reminder", synchronized_claim)
        now = datetime.now(timezone.utc) + timedelta(minutes=45)

        def run_reminder(database):
            return send_reminder_if_due(
                database,
                "c-concurrent-reminder",
                now=now,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run_reminder, (db_one, db_two)))

        assert sorted(result["action"] for result in results) == [
            "reminder_sent",
            "skipped",
        ]
        assert len(db_one.get_messages("c-concurrent-reminder")) == 1
        events = db_one.get_events("c-concurrent-reminder")
        assert [event["event_type"] for event in events] == ["REMINDER_SENT"]
    finally:
        db_one.close()
        db_two.close()


def test_reminder_state_persists_after_sending(tmp_path):
    db = _make_db(tmp_path)
    try:
        db.save_conversation(
            conv_id="c-persist",
            awb="AWB-913",
            brand="Wakefit",
            reason_code="CUSTOMER_NOT_REACHABLE",
            language="english",
            status="waiting_for_reply",
            state={"language": "english"},
            tms_api_key="secret",
        )

        now = datetime.now(timezone.utc)

        result = send_reminder_if_due(
            db, "c-persist", force=True, now=now
        )

        assert result["action"] == "reminder_sent"

        conversation = db.get_conversation("c-persist")
        assert conversation["state"]["reminder_sent"] is True
        assert conversation["state"]["reminder_sent_at"] is not None

        # A second invocation must not send another reminder.
        result2 = send_reminder_if_due(
            db,
            "c-persist",
            force=True,
            now=now + timedelta(minutes=5),
        )

        assert result2["action"] == "already_reminded"
        assert len(db.get_messages("c-persist")) == 1
    finally:
        db.close()
