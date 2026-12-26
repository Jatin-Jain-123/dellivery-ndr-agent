"""Client for the Dellivery TMS sandbox.

Guarantees
- Rate limiting: a sliding-window limiter per API key (shared by every client object that
  uses that key) keeps us under the 30 req/min the TMS allows. 429s are honoured via
  Retry-After and also pause every other caller on the same key.
- Retries: 5xx, 429, timeouts and connection errors are retried with exponential backoff
  and full jitter. 4xx business errors (422 BAD_DATE, 409 OPTED_OUT, 404) are not retried.
- Idempotency: every write carries an Idempotency-Key. The caller derives it
  deterministically from (ndr, action, payload) and persists it *before* the first attempt,
  so a retry after a lost response, a crash or a duplicate customer "yes" reuses the same
  key and the TMS dedupes it. No double reschedules.
- Pagination: `iter_ndr` follows next_page until it is null.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import time
from collections import deque
from typing import Any, AsyncIterator, Awaitable, Callable

import httpx

from .config import settings

log = logging.getLogger("tms")

EventCb = Callable[[str, dict], Awaitable[None] | None]


class TMSError(Exception):
    def __init__(self, status: int, code: str, message: str, retryable: bool = False):
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.retryable = retryable


class RateLimiter:
    """Sliding window: at most `rpm` request starts in any 60s window."""

    def __init__(self, rpm: int):
        self.rpm = rpm
        self.window: deque[float] = deque()
        self.blocked_until = 0.0
        self.lock = asyncio.Lock()

    async def acquire(self) -> None:
        if self.rpm <= 0:
            return
        async with self.lock:
            while True:
                now = time.monotonic()
                if now < self.blocked_until:
                    await asyncio.sleep(self.blocked_until - now)
                    continue
                while self.window and now - self.window[0] >= 60.0:
                    self.window.popleft()
                if len(self.window) < self.rpm:
                    self.window.append(now)
                    return
                await asyncio.sleep(60.0 - (now - self.window[0]) + 0.01)

    def block_for(self, seconds: float) -> None:
        self.blocked_until = max(self.blocked_until, time.monotonic() + seconds)


_limiters: dict[tuple[str, int], RateLimiter] = {}


def limiter_for(api_key: str, rpm: int) -> RateLimiter:
    k = (hashlib.sha256(api_key.encode()).hexdigest(), rpm)
    if k not in _limiters:
        _limiters[k] = RateLimiter(rpm)
    return _limiters[k]


def key_ref(api_key: str) -> str:
    return hashlib.sha256(api_key.encode()).hexdigest()[:16]


class TMSClient:
    def __init__(
        self,
        api_key: str,
        base_url: str | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        rpm: int | None = None,
        max_attempts: int | None = None,
        backoff_base: float | None = None,
        backoff_cap: float | None = None,
        timeout: float | None = None,
    ):
        self.api_key = api_key
        self.base_url = (base_url or settings.tms_base_url).rstrip("/")
        self.rpm = settings.tms_rpm if rpm is None else rpm
        self.max_attempts = max_attempts or settings.tms_max_attempts
        self.backoff_base = settings.tms_backoff_base_s if backoff_base is None else backoff_base
        self.backoff_cap = settings.tms_backoff_cap_s if backoff_cap is None else backoff_cap
        self.limiter = limiter_for(api_key, self.rpm)
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            transport=transport,
            timeout=timeout or settings.tms_timeout_s,
            headers={"Authorization": f"Bearer {api_key}", "User-Agent": "ndr-rescue-agent/1.0"},
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    # ---- core ------------------------------------------------------------
    def _sleep_for(self, attempt: int) -> float:
        cap = min(self.backoff_cap, self.backoff_base * (2 ** (attempt - 1)))
        return random.uniform(cap / 2, cap) if cap > 0 else 0.0

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json: Any = None,
        idem_key: str | None = None,
        on_event: EventCb | None = None,
    ) -> Any:
        headers = {"Idempotency-Key": idem_key} if idem_key else {}
        attempt = 0
        rate_limited = 0
        last_err: TMSError | None = None
        while True:
            attempt += 1
            await self.limiter.acquire()
            try:
                resp = await self._http.request(method, path, params=params, json=json, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last_err = TMSError(0, "NETWORK", type(e).__name__, retryable=True)
            else:
                if resp.status_code == 429:
                    ra = _retry_after(resp)
                    self.limiter.block_for(ra)
                    rate_limited += 1
                    last_err = TMSError(429, "RATE_LIMITED", f"retry after {ra}s", retryable=True)
                    await _emit(on_event, "TMS_RATE_LIMITED", {"path": path, "retry_after_s": ra})
                    if rate_limited <= 20:
                        attempt -= 1  # 429s are pacing, not failures
                        continue
                elif resp.status_code >= 500:
                    last_err = TMSError(resp.status_code, "SERVER_ERROR", resp.text[:200], retryable=True)
                elif resp.status_code >= 400:
                    code, msg = _err_body(resp)
                    raise TMSError(resp.status_code, code, msg, retryable=False)
                else:
                    if attempt > 1:
                        await _emit(on_event, "TMS_RECOVERED", {"path": path, "attempts": attempt})
                    return resp.json() if resp.content else {}
            assert last_err is not None
            log.warning("tms %s %s attempt %d failed: %s", method, path, attempt, last_err)
            await _emit(on_event, "TMS_RETRY", {"path": path, "attempt": attempt, "error": str(last_err)})
            if attempt >= self.max_attempts:
                raise last_err
            await asyncio.sleep(self._sleep_for(attempt))

    # ---- reads -----------------------------------------------------------
    async def list_ndr(self, status: str | None = "open", page: int = 1, per_page: int = 50) -> dict:
        params: dict[str, Any] = {"page": page, "per_page": per_page}
        if status:
            params["status"] = status
        return await self.request("GET", "/v1/ndr", params=params)

    async def iter_ndr(self, status: str | None = "open", per_page: int = 50, max_pages: int | None = None) -> AsyncIterator[dict]:
        page: int | None = 1
        n = 0
        while page:
            data = await self.list_ndr(status, page, per_page)
            for item in data.get("data", []):
                yield item
            page = data.get("next_page")
            n += 1
            if max_pages and n >= max_pages:
                break

    async def get_ndr_by_awb(self, awb: str) -> dict | None:
        data = await self.request("GET", "/v1/ndr", params={"awb": awb})
        items = data.get("data") or []
        return items[0] if items else None

    async def get_shipment(self, awb: str) -> dict:
        return await self.request("GET", f"/v1/shipments/{awb}")

    async def check_pincode(self, pincode: str) -> dict:
        return await self.request("GET", f"/v1/pincodes/{pincode}")

    # ---- writes (always idempotent) ---------------------------------------
    async def reattempt(self, awb: str, date: str, slot: str, note: str, idem_key: str, on_event: EventCb | None = None) -> dict:
        return await self.request("POST", f"/v1/shipments/{awb}/reattempt", json={"date": date, "slot": slot, "note": note}, idem_key=idem_key, on_event=on_event)

    async def update_address(self, awb: str, line1: str, landmark: str, city: str, pincode: str, idem_key: str, on_event: EventCb | None = None) -> dict:
        body = {"line1": line1, "landmark": landmark, "city": city, "pincode": pincode}
        return await self.request("POST", f"/v1/shipments/{awb}/address", json=body, idem_key=idem_key, on_event=on_event)

    async def set_prepaid(self, awb: str, idem_key: str, on_event: EventCb | None = None) -> dict:
        return await self.request("POST", f"/v1/shipments/{awb}/payment-mode", json={"mode": "prepaid"}, idem_key=idem_key, on_event=on_event)

    async def rto(self, awb: str, reason: str, idem_key: str, on_event: EventCb | None = None) -> dict:
        return await self.request("POST", f"/v1/shipments/{awb}/rto", json={"reason": reason}, idem_key=idem_key, on_event=on_event)

    async def opt_out(self, awb: str, idem_key: str, on_event: EventCb | None = None) -> dict:
        return await self.request("POST", f"/v1/shipments/{awb}/opt-out", json={}, idem_key=idem_key, on_event=on_event)

    async def register_webhook(self, url: str) -> dict:
        return await self.request("POST", "/v1/webhooks", json={"url": url}, idem_key=f"webhook:{url}")

    async def create_sandbox_ndr(self, reason_code: str, language: str, customer_name: str) -> dict:
        return await self.request("POST", "/v1/sandbox/ndr", json={"reason_code": reason_code, "language": language, "customer_name": customer_name})


def _retry_after(resp: httpx.Response) -> float:
    try:
        return max(0.5, float(resp.headers.get("Retry-After", "2")))
    except ValueError:
        return 2.0


def _err_body(resp: httpx.Response) -> tuple[str, str]:
    try:
        e = resp.json().get("error", {})
        return e.get("code", f"HTTP_{resp.status_code}"), e.get("message", "")
    except Exception:
        return f"HTTP_{resp.status_code}", resp.text[:200]


async def _emit(cb: EventCb | None, type_: str, detail: dict) -> None:
    if cb is None:
        return
    r = cb(type_, detail)
    if asyncio.iscoroutine(r):
        await r


# ---- client registry ------------------------------------------------------
_clients: dict[str, TMSClient] = {}
_transport_override: httpx.AsyncBaseTransport | None = None
_client_kwargs: dict = {}


def configure_for_tests(transport: httpx.AsyncBaseTransport | None, **kwargs) -> None:
    """Route every TMS client through `transport` (FakeTMS) - used by tests and evals."""
    global _transport_override, _client_kwargs
    _transport_override = transport
    _client_kwargs = kwargs
    _clients.clear()


def client_for(api_key: str) -> TMSClient:
    if api_key not in _clients:
        _clients[api_key] = TMSClient(api_key, transport=_transport_override, **_client_kwargs)
    return _clients[api_key]
