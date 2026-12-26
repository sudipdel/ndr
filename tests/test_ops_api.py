"""Unit tests for app/ops_api.py (auth, metrics, filters, takeover, reminders, poll, chat)."""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.db import Database
from app.ops_api import build_ops_router
from app.tms import TMSError


class FakePollTMS:
    def ndr_events(self, status="open"):
        yield {
            "awb": "AWB-POLL-1",
            "brand": "Wakefit",
            "reason_code": "ADDRESS_ISSUE",
            "customer": {"phone": "9876543210", "preferred_language": "en"},
            "address": {"line1": "12 MG Road", "pincode": "560038"},
        }


class FailingPollTMS:
    def __init__(self, status: int, detail: str):
        self.status = status
        self.detail = detail

    def ndr_events(self, status="open"):
        raise TMSError(self.status, self.detail)


def _fake_start(shipment):
    return {
        "state": {
            "awb": shipment["awb"],
            "brand": shipment["brand"],
            "reason_code": shipment["reason_code"],
            "language": "english",
            "status": "waiting_for_reply",
        },
        "reply": f"Hi from {shipment['brand']}",
        "reason": "opening sent",
    }


def _make_app(test_db: Database, tms_factory=None) -> FastAPI:
    app = FastAPI()
    app.include_router(
        build_ops_router(
            get_db=lambda: test_db,
            get_tms_client=tms_factory or (lambda _k: FakePollTMS()),
            start_conversation_fn=_fake_start,
            process_customer_message_fn=lambda cid, text: {"messages": [{"text": f"echo:{text}"}]},
        )
    )
    return app


def _login(client: TestClient) -> None:
    resp = client.post(
        "/api/ops/login",
        json={"email": "ops@example.com", "password": "strong-test-pass"},
    )
    assert resp.status_code == 200


@pytest.fixture()
def ops_env(tmp_path, monkeypatch):
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("OPS_ALLOWED_EMAILS", "ops@example.com")
    monkeypatch.setenv("OPS_PASSWORD", "strong-test-pass")
    monkeypatch.setenv("OPS_SESSION_SECRET", key)
    monkeypatch.setenv("OPS_COOKIE_SECURE", "false")

    test_db = Database(
        database_url="",
        sqlite_path=str(tmp_path / "ops_test.sqlite3"),
        encryption_key=key,
    )

    test_db.save_conversation(
        conv_id="c-1",
        awb="AWB-101",
        brand="Wakefit",
        reason_code="CUSTOMER_NOT_REACHABLE",
        language="english",
        status="waiting_for_reply",
        state={"status": "waiting_for_reply", "language": "english"},
        tms_api_key="sk_secret_do_not_leak",
    )
    test_db.save_conversation(
        conv_id="c-2",
        awb="AWB-202",
        brand="Noise",
        reason_code="COD_NOT_READY",
        language="hindi",
        status="resolved",
        state={"status": "resolved", "language": "hindi"},
        tms_api_key="sk_secret_do_not_leak_2",
    )
    test_db.save_conversation(
        conv_id="c-3",
        awb="AWB-303",
        brand="Wakefit",
        reason_code="REFUSED",
        language="tamil",
        status="opted_out",
        state={"status": "opted_out", "language": "tamil"},
        tms_api_key="sk_secret_do_not_leak_3",
    )

    with TestClient(_make_app(test_db)) as client:
        yield client, test_db

    test_db.close()


def test_ops_routes_require_login(ops_env):
    client, _db = ops_env
    assert client.get("/api/ops/me").status_code == 401
    assert client.get("/api/ops/metrics").status_code == 401
    assert client.get("/api/ops/conversations").status_code == 401
    assert client.get("/api/ops/conversations/c-1").status_code == 401
    assert client.post("/api/ops/conversations/c-1/takeover").status_code == 401
    assert client.post("/api/ops/conversations/c-1/release").status_code == 401
    assert client.post("/api/ops/conversations/c-1/reply", json={"text": "hi"}).status_code == 401
    assert client.post("/api/ops/conversations/c-1/remind").status_code == 401
    assert client.post("/api/ops/poll", json={"tms_api_key": "sk_poll_123456", "limit": 5}).status_code == 401


def test_ops_login_fails_closed_when_env_missing(ops_env, monkeypatch):
    client, _db = ops_env
    monkeypatch.delenv("OPS_PASSWORD", raising=False)
    assert client.post("/api/ops/login", json={"email": "ops@example.com", "password": "x"}).status_code == 503

    monkeypatch.setenv("OPS_PASSWORD", "strong-test-pass")
    monkeypatch.delenv("OPS_ALLOWED_EMAILS", raising=False)
    assert client.post(
        "/api/ops/login",
        json={"email": "ops@example.com", "password": "strong-test-pass"},
    ).status_code == 503


def test_ops_login_edge_cases(ops_env):
    client, _db = ops_env

    # Wrong password
    assert client.post(
        "/api/ops/login",
        json={"email": "ops@example.com", "password": "wrong"},
    ).status_code == 401

    # Wrong email with valid password
    assert client.post(
        "/api/ops/login",
        json={"email": "attacker@example.com", "password": "strong-test-pass"},
    ).status_code == 401

    # Non-ASCII password must return 401, not 500 TypeError
    assert client.post(
        "/api/ops/login",
        json={"email": "ops@example.com", "password": "wrong-₹-pass"},
    ).status_code == 401

    # Tampered session cookie must be rejected
    client.cookies.set("ndr_ops_session", "forged.cookie.value")
    assert client.get("/api/ops/me").status_code == 401
    client.cookies.clear()

    # Case-insensitive email with surrounding spaces succeeds
    r = client.post(
        "/api/ops/login",
        json={"email": "  OPS@EXAMPLE.COM ", "password": "strong-test-pass"},
    )
    assert r.status_code == 200
    assert r.json()["email"] == "ops@example.com"


def test_ops_login_metrics_filters_and_no_key_leak(ops_env):
    client, _db = ops_env
    login = client.post(
        "/api/ops/login",
        json={"email": "ops@example.com", "password": "strong-test-pass"},
    )
    assert login.status_code == 200
    assert "ndr_ops_session" in login.cookies

    m = client.get("/api/ops/metrics").json()
    assert m["contacted"] == 3
    assert m["resolved"] == 1
    assert m["opted_out"] == 1
    # A resolved conversation alone does not prove a shipment was rescued.
    assert m["rescued_pct"] == 0.0

    # Individual filters & case-insensitive substring search
    lst = client.get("/api/ops/conversations?brand=Wakefit&q=awb-101").json()
    assert len(lst["items"]) == 1
    assert lst["items"][0]["awb"] == "AWB-101"
    assert "tms_api_key" not in str(lst)

    assert len(client.get("/api/ops/conversations?status=resolved").json()["items"]) == 1
    assert len(client.get("/api/ops/conversations?language=hindi").json()["items"]) == 1
    assert len(client.get("/api/ops/conversations?reason_code=COD_NOT_READY").json()["items"]) == 1

    # Injection-like search string returns empty list safely
    inj = client.get("/api/ops/conversations?q=' OR '1'='1")
    assert inj.status_code == 200
    assert inj.json()["items"] == []

    detail = client.get("/api/ops/conversations/c-1").json()
    assert "sk_secret_do_not_leak" not in str(detail)


def test_metrics_count_successful_rescue_writes_and_unique_awbs(ops_env):
    client, db = ops_env
    _login(client)

    # A successful re-attempt is a rescued shipment.
    db.save_pending_write(
        write_id="w-reattempt",
        conv_id="c-1",
        awb="AWB-101",
        action="reattempt",
        body={"date": "2026-12-27", "slot": "morning"},
        op_id="op-reattempt",
        state={"status": "resolved", "language": "english"},
        language="english",
        conversation_status="resolved",
    )
    db.update_write_status("op-reattempt", "done")

    # A completed RTO is a completed resolution, but not a rescued parcel.
    db.save_pending_write(
        write_id="w-rto",
        conv_id="c-2",
        awb="AWB-202",
        action="rto",
        body={},
        op_id="op-rto",
        state={"status": "resolved", "language": "hindi"},
        language="hindi",
        conversation_status="resolved",
    )
    db.update_write_status("op-rto", "done")

    # Simulate a legacy duplicate row. It must not inflate shipment totals.
    db._execute(
        """INSERT INTO conversations (
            id, awb, brand, reason_code, language, status, state_json,
            tms_api_key_enc, phone_hash, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            "c-1-legacy-duplicate", "AWB-101", "Wakefit",
            "CUSTOMER_NOT_REACHABLE", "english", "waiting_for_reply",
            '{"status":"waiting_for_reply","language":"english"}',
            None, None, "2026-12-26T00:00:00+00:00",
            "2026-12-26T00:00:00+00:00",
        ),
    )

    metrics = client.get("/api/ops/metrics").json()
    assert metrics["contacted"] == 3
    assert metrics["resolved"] == 2
    assert metrics["rescued_pct"] == 33.3


def test_ops_missing_conversation_returns_404(ops_env):
    client, _db = ops_env
    _login(client)

    assert client.get("/api/ops/conversations/missing").status_code == 404
    assert client.post("/api/ops/conversations/missing/takeover").status_code == 404
    assert client.post("/api/ops/conversations/missing/release").status_code == 404
    assert client.post("/api/ops/conversations/missing/reply", json={"text": "hi"}).status_code == 404
    assert client.post("/api/ops/conversations/missing/remind").status_code == 404
    assert client.get("/api/chat/missing").status_code == 404


def test_takeover_release_reply_and_reminder(ops_env):
    client, _db = ops_env
    _login(client)

    assert client.post("/api/ops/conversations/c-1/takeover").json()["status"] == "human_takeover"
    assert client.post("/api/ops/conversations/c-1/reply", json={"text": "  Calling you now  "}).status_code == 200
    assert client.post("/api/ops/conversations/c-1/release").json()["status"] == "waiting_for_reply"

    r1 = client.post("/api/ops/conversations/c-1/remind").json()
    assert r1["action"] == "reminder_sent"
    r2 = client.post("/api/ops/conversations/c-1/remind").json()
    assert r2["action"] == "already_reminded"


def test_takeover_and_release_guard_terminal_states(ops_env):
    client, _db = ops_env
    _login(client)

    # Resolved and opted-out conversations must not be taken over or released
    assert client.post("/api/ops/conversations/c-2/takeover").status_code == 409
    assert client.post("/api/ops/conversations/c-2/release").status_code == 409
    assert client.post("/api/ops/conversations/c-3/takeover").status_code == 409
    assert client.post("/api/ops/conversations/c-3/release").status_code == 409

    # Waiting conversation cannot be released before takeover
    assert client.post("/api/ops/conversations/c-1/release").status_code == 409


def test_blank_inputs_and_bad_poll_limit_rejected(ops_env):
    client, _db = ops_env
    _login(client)
    client.post("/api/ops/conversations/c-1/takeover")

    assert client.post("/api/ops/conversations/c-1/reply", json={"text": "   "}).status_code == 422
    assert client.post("/api/chat/c-1/messages", json={"text": "   "}).status_code == 422

    bad = client.post("/api/ops/poll", json={"tms_api_key": "sk_poll_secret_999", "limit": 0})
    assert bad.status_code == 422
    assert "sk_poll_secret_999" not in bad.text


def test_ops_poll_and_logout(ops_env):
    client, _db = ops_env
    _login(client)

    polled = client.post("/api/ops/poll", json={"tms_api_key": "sk_poll_123456", "limit": 5})
    assert polled.status_code == 200
    assert polled.json()["started"] == 1

    client.post("/api/ops/logout")
    assert client.get("/api/ops/me").status_code == 401


def test_ops_poll_maps_tms_errors_without_key_leak(ops_env):
    _client, test_db = ops_env

    def raise_401(_k):
        raise TMSError(401, "bad key")

    def raise_500(_k):
        raise TMSError(500, "boom")

    with TestClient(_make_app(test_db, raise_401)) as c401:
        _login(c401)
        r = c401.post("/api/ops/poll", json={"tms_api_key": "sk_invalid_key_123", "limit": 5})
        assert r.status_code == 401
        assert "sk_invalid_key_123" not in r.text

    with TestClient(_make_app(test_db, raise_500)) as c502:
        _login(c502)
        r = c502.post("/api/ops/poll", json={"tms_api_key": "sk_outage_key_123", "limit": 5})
        assert r.status_code == 502
        assert "sk_outage_key_123" not in r.text

def test_customer_chat_api_requires_no_ops_login_and_hides_keys(ops_env):
    client, _db = ops_env
    r = client.get("/api/chat/c-1")
    assert r.status_code == 200
    assert "sk_secret_do_not_leak" not in r.text
    assert "tms_api_key" not in r.text
    assert "tms_api_key_enc" not in r.text

    msg = client.post("/api/chat/c-1/messages", json={"text": "  tomorrow morning  "})
    assert msg.status_code == 200
    assert msg.json()["messages"][0]["text"] == "echo:tomorrow morning"