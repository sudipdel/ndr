"""
Dellivery TMS Client

Features:
1. Rate limiting: maximum 30 requests per 60 seconds.
2. Automatic retries with exponential backoff.
3. HTTP 429 Retry-After handling.
4. Safe pagination.
5. Idempotent shipment writes.
6. Safe handling of uncertain request outcomes.
7. Pincode validation.
8. Shipment and NDR retrieval.
"""

import threading
import time
from collections import deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx


# ============================================================
# 1. CUSTOM TMS ERROR
# ============================================================

class TMSError(Exception):
    """Raised when the Dellivery TMS request fails."""

    def __init__(self, status, detail):
        super().__init__(f"TMS error {status}: {detail}")
        self.status = status
        self.detail = detail


# ============================================================
# 2. RATE LIMITER
# ============================================================

class RateLimiter:
    """
    Allow at most 30 calls in any rolling 60-second window.

    The limiter is thread-safe and works within one process.
    One TMSClient should be maintained per API key.
    """

    def __init__(
        self,
        limit=30,
        window=60.0,
        clock=time.monotonic,
        sleep=time.sleep
    ):
        if limit < 1:
            raise ValueError("Rate limit must be at least 1")

        if window <= 0:
            raise ValueError("Window must be positive")

        self.limit = limit
        self.window = window
        self.clock = clock
        self.sleep = sleep

        self.calls = deque()
        self.lock = threading.Lock()

    def acquire(self):
        """Wait until another request is permitted."""

        while True:

            with self.lock:

                now = self.clock()

                # Remove calls outside the rolling time window.
                while (
                    self.calls
                    and now - self.calls[0] >= self.window
                ):
                    self.calls.popleft()

                # Allow the request if capacity is available.
                if len(self.calls) < self.limit:
                    self.calls.append(now)
                    return

                # Calculate how long until the oldest call expires.
                wait_time = max(
                    0,
                    self.window - (now - self.calls[0])
                )

            # Sleep outside the lock so other threads can proceed.
            self.sleep(wait_time)


# ============================================================
# 3. MAIN TMS CLIENT
# ============================================================

class TMSClient:
    """
    Reusable client for Dellivery's Transport Management System.

    Retry policy:
    - GET, HEAD and OPTIONS: safe to retry.
    - POST with Idempotency-Key: safe to retry.
    - POST without Idempotency-Key: not retried after an
      uncertain network or server failure.
    - HTTP 429: wait and retry.
    - HTTP 4xx (except 429): do not retry.
    - HTTP 5xx: retry only when the request is safe.
    """

    def __init__(
        self,
        base_url,
        api_key,
        transport=None,
        limiter=None,
        sleep=time.sleep,
        max_attempts=5
    ):

        if not api_key:
            raise ValueError("API key is required")

        if not isinstance(max_attempts, int) or max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")

        self.http = httpx.Client(
            base_url=base_url.rstrip("/"),
            transport=transport,
            timeout=15,
            headers={
                "Authorization": f"Bearer {api_key}"
            }
        )

        self.limiter = limiter if limiter is not None else RateLimiter()

        self.sleep = sleep
        self.max_attempts = max_attempts

    # --------------------------------------------------------
    # CLOSE HTTP CONNECTION
    # --------------------------------------------------------

    def close(self):
        """Close the underlying HTTP connection."""

        self.http.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    # --------------------------------------------------------
    # RETRY-AFTER PARSER
    # --------------------------------------------------------

    @staticmethod
    def _retry_after_seconds(value, fallback):
        """
        Interpret Retry-After as either seconds or an HTTP date.
        Fall back to exponential backoff if it is invalid.
        """

        if value is None:
            return fallback

        try:
            return max(0.0, float(value))

        except (ValueError, TypeError):

            try:
                retry_date = parsedate_to_datetime(value)

                if retry_date.tzinfo is None:
                    retry_date = retry_date.replace(
                        tzinfo=timezone.utc
                    )

                seconds = (
                    retry_date - datetime.now(timezone.utc)
                ).total_seconds()

                return max(0.0, seconds)

            except (ValueError, TypeError, OverflowError):
                return fallback

    # --------------------------------------------------------
    # CENTRAL REQUEST HANDLER
    # --------------------------------------------------------

    def _request(
        self,
        method,
        path,
        retry_safe=None,
        **kwargs
    ):
        """
        Execute a TMS request with rate limiting and retries.

        Idempotency-Key is checked automatically to determine
        whether a POST can safely be repeated.
        """

        method = method.upper()

        request_headers = kwargs.get("headers") or {}

        has_idempotency_key = any(
            str(key).lower() == "idempotency-key"
            for key in request_headers
        )

        # Determine whether repeating the request is safe.
        if retry_safe is None:

            retry_safe = (
                method in {"GET", "HEAD", "OPTIONS"}
                or has_idempotency_key
            )

        status = None
        detail = "Request failed"

        for attempt in range(self.max_attempts):

            # Every request and retry consumes rate-limit capacity.
            self.limiter.acquire()

            # Exponential backoff: 1, 2, 4, 8 seconds.
            wait_time = 2 ** attempt

            try:

                response = self.http.request(
                    method,
                    path,
                    **kwargs
                )

            except httpx.TransportError as error:

                status = None
                detail = str(error)

                # The server might have processed the request
                # even though the response was lost.
                if not retry_safe:

                    raise TMSError(
                        None,
                        "Request outcome is unknown. "
                        "Unsafe request was not retried: "
                        + detail
                    ) from error

            else:

                # Successful HTTP response.
                if response.is_success:

                    try:
                        return response.json()

                    except ValueError as error:

                        raise TMSError(
                            response.status_code,
                            "TMS returned an invalid JSON response"
                        ) from error

                status = response.status_code
                detail = response.text

                # Handle rate limiting.
                if status == 429:

                    wait_time = self._retry_after_seconds(
                        response.headers.get("Retry-After"),
                        wait_time
                    )

                # Retry temporary server errors only when safe.
                elif 500 <= status < 600:

                    if not retry_safe:

                        raise TMSError(
                            status,
                            "Server error with uncertain outcome. "
                            "Unsafe request was not retried: "
                            + detail
                        )

                # Other client errors should not be retried.
                else:

                    raise TMSError(status, detail)

            # Wait before the next attempt.
            if attempt < self.max_attempts - 1:
                self.sleep(wait_time)

        # All permitted attempts failed.
        raise TMSError(status, detail)

    # ========================================================
    # 4. NDR EVENTS AND PAGINATION
    # ========================================================

    def ndr_events(self, status="open"):
        """
        Retrieve NDR events page by page.

        Uses 50 records per page and follows next_page.
        Returns a generator to avoid loading everything at once.
        """

        page = 1
        seen_pages = set()

        while page:

            if page in seen_pages:
                raise TMSError(
                    200,
                    f"Pagination loop detected at page {page}"
                )

            seen_pages.add(page)

            body = self._request(
                "GET",
                "/v1/ndr",
                params={
                    "status": status,
                    "page": page,
                    "per_page": 50
                }
            )

            if not isinstance(body, dict):
                raise TMSError(
                    200,
                    "Unexpected NDR response format"
                )

            # Identify the list field.
            list_key = next(
                (
                    key for key in ("data", "items", "events")
                    if key in body
                ),
                None
            )

            if list_key is None:
                raise TMSError(
                    200,
                    f"Unknown NDR list field: {list(body.keys())}"
                )

            records = body[list_key]

            if not isinstance(records, list):
                raise TMSError(
                    200,
                    "NDR records field is not a list"
                )

            yield from records

            # Follow the next page supplied by the TMS.
            page = body.get("next_page")

    # ========================================================
    # 5. GET SINGLE SHIPMENT
    # ========================================================

    def shipment(self, awb):
        """Retrieve shipment status and timeline."""

        if not awb:
            raise ValueError("AWB is required")

        return self._request(
            "GET",
            f"/v1/shipments/{awb}"
        )

    # ========================================================
    # 6. PINCODE SERVICEABILITY
    # ========================================================

    def pincode(self, pincode):
        """
        Check whether an Indian pincode is valid and serviceable.

        Pincode format must contain exactly six digits.
        """

        pincode = str(pincode).strip()

        if len(pincode) != 6 or not pincode.isdigit():
            raise ValueError(
                "Pincode must contain exactly 6 digits"
            )

        return self._request(
            "GET",
            f"/v1/pincodes/{pincode}"
        )

    # ========================================================
    # 7. IDEMPOTENT SHIPMENT WRITE-BACK
    # ========================================================

    def write(self, awb, action, body, op_id):
        """
        Perform a shipment write.

        Supported actions:
        - reattempt
        - address
        - payment-mode
        - rto
        - opt-out

        op_id must be a stable identifier for the confirmed action.

        The same AWB, action and op_id always produce the same
        Idempotency-Key.
        """

        allowed_actions = {
            "reattempt",
            "address",
            "payment-mode",
            "rto",
            "opt-out"
        }

        if not awb:
            raise ValueError("AWB is required")

        if action not in allowed_actions:
            raise ValueError(
                f"Unsupported TMS action: {action}"
            )

        if not op_id:
            raise ValueError(
                "A stable operation ID is required"
            )

        if not isinstance(body, dict):
            raise ValueError(
                "Write body must be a dictionary"
            )

        idempotency_key = f"{awb}:{action}:{op_id}"

        return self._request(
            "POST",
            f"/v1/shipments/{awb}/{action}",
            json=body,
            headers={
                "Idempotency-Key": idempotency_key
            }
        )

    # ========================================================
    # 8. FETCH ONE NDR BY AWB
    # ========================================================

    def single_ndr(self, awb):
        """Fetch one NDR event for a given AWB."""

        if not awb:
            raise ValueError("AWB is required")

        body = self._request(
            "GET",
            "/v1/ndr",
            params={
                "awb": awb
            }
        )

        if not isinstance(body, dict):
            return body

        list_key = next(
            (
                key for key in ("data", "items", "events")
                if key in body
            ),
            None
        )

        if list_key is None:
            return body

        items = body[list_key]

        if isinstance(items, list):
            return items[0] if items else None

        if isinstance(items, dict):
            return items

        return None

    # ========================================================
    # 9. CREATE FRESH SANDBOX NDR
    # ========================================================

    def create_sandbox_ndr(
        self,
        reason_code,
        language="en",
        customer_name="Test User"
    ):
        """
        Create a fresh test NDR.

        This POST does not automatically retry after an uncertain
        network or server failure because it has no idempotency key.
        HTTP 429 responses can still be retried.
        """

        return self._request(
            "POST",
            "/v1/sandbox/ndr",
            json={
                "reason_code": reason_code,
                "language": language,
                "customer_name": customer_name
            }
        )

