import httpx
import pytest

from app.tms import RateLimiter, TMSClient, TMSError


def client(handler):
    return TMSClient("http://tms", "k", transport=httpx.MockTransport(handler),
                     sleep=lambda s: None)


def test_lost_response_is_retried_with_same_key():
    keys = []

    def handler(request):
        keys.append(request.headers["Idempotency-Key"])
        if len(keys) == 1:
            raise httpx.ReadTimeout("lost", request=request)
        return httpx.Response(200, json={"ok": True})

    client(handler).write("A1", "reattempt", {}, op_id="m7")
    assert len(keys) == 2 and keys[0] == keys[1]


def test_bad_request_is_not_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(400, json={"error": "bad pincode"})

    with pytest.raises(TMSError):
        client(handler).write("A1", "address", {}, op_id="m1")
    assert len(calls) == 1


def test_pagination():
    def handler(request):
        page = int(request.url.params["page"])
        return httpx.Response(200, json={"data": [page], "next_page": 2 if page == 1 else None})

    assert list(client(handler).ndr_events()) == [1, 2]


def test_rate_limiter_waits():
    now, waits = [0.0], []

    def sleep(s):
        waits.append(s)
        now[0] += s

    limiter = RateLimiter(limit=2, window=60, clock=lambda: now[0], sleep=sleep)
    for _ in range(3):
        limiter.acquire()
    assert waits == [60]
