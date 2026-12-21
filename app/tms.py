"""Client for the Dellivery TMS: rate limit, retries, pagination, idempotent writes."""
import threading
import time
from collections import deque

import httpx


class TMSError(Exception):
    def __init__(self, status, detail):
        super().__init__(f"TMS error {status}: {detail}")
        self.status = status


class RateLimiter:
    """Allow at most `limit` calls in any `window` seconds (one process only)."""

    def __init__(self, limit=30, window=60.0, clock=time.monotonic, sleep=time.sleep):
        self.limit, self.window, self.clock, self.sleep = limit, window, clock, sleep
        self.calls = deque()
        self.lock = threading.Lock()

    def acquire(self):
        with self.lock:
            while True:
                now = self.clock()
                while self.calls and now - self.calls[0] >= self.window:
                    self.calls.popleft()
                if len(self.calls) < self.limit:
                    self.calls.append(now)
                    return
                self.sleep(self.window - (now - self.calls[0]))


class TMSClient:
    def __init__(self, base_url, api_key, transport=None, limiter=None,
                 sleep=time.sleep, max_attempts=5):
        self.http = httpx.Client(base_url=base_url, transport=transport, timeout=15,
                                 headers={"Authorization": f"Bearer {api_key}"})
        self.limiter = limiter or RateLimiter()
        self.sleep = sleep
        self.max_attempts = max_attempts

    def _request(self, method, path, **kwargs):
        for attempt in range(self.max_attempts):
            self.limiter.acquire()  # retries count against the limit too
            wait = 2 ** attempt     # 1, 2, 4, 8 seconds
            try:
                r = self.http.request(method, path, **kwargs)
            except httpx.TransportError as e:  # timeout or lost response
                status, detail = None, str(e)
            else:
                if r.is_success:
                    return r.json()
                status, detail = r.status_code, r.text
                if status == 429:
                    wait = float(r.headers.get("Retry-After", wait))
                elif status < 500:
                    raise TMSError(status, detail)  # our mistake: do not retry
            if attempt < self.max_attempts - 1:
                self.sleep(wait)
        raise TMSError(status, detail)

    def ndr_events(self, status="open"):
        page = 1
        while page:
            body = self._request("GET", "/v1/ndr",
                                 params={"status": status, "page": page, "per_page": 50})
            # The docs do not name the list field: confirm it with a real call.
            key = next((k for k in ("data", "items", "events") if k in body), None)
            if key is None:
                raise TMSError(200, f"unknown list field, got {list(body)}")
            yield from body[key]
            page = body.get("next_page")

    def shipment(self, awb):
        return self._request("GET", f"/v1/shipments/{awb}")

    def pincode(self, pincode):
        return self._request("GET", f"/v1/pincodes/{pincode}")

    def write(self, awb, action, body, op_id):
        """action: reattempt | address | payment-mode | rto | opt-out.
        op_id: id of the stored customer message that confirmed this action.
        The same op_id always gives the same key, so a repeat is not applied twice."""
        return self._request("POST", f"/v1/shipments/{awb}/{action}", json=body,
                             headers={"Idempotency-Key": f"{awb}:{action}:{op_id}"})
