import asyncio

import httpx
import pytest

from app.tms import RateLimiter, TMSClient, TMSError
from evals.fake_tms import FakeTMS


def _client(handler, **kw) -> TMSClient:
    return TMSClient("k_test_" + str(id(handler)), "http://tms", transport=httpx.MockTransport(handler), rpm=0, backoff_base=0.0, **kw)


def test_retries_5xx_then_succeeds():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(500) if len(calls) < 3 else httpx.Response(200, json={"pincode": "400001", "valid": True, "serviceable": True})

    res = asyncio.run(_client(handler).check_pincode("400001"))
    assert res["serviceable"] and len(calls) == 3


def test_4xx_is_not_retried():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(422, json={"error": {"code": "SUNDAY", "message": "No deliveries on Sunday"}})

    with pytest.raises(TMSError) as e:
        asyncio.run(_client(handler).reattempt("A1", "2026-12-27", "morning", "", "key1"))
    assert e.value.code == "SUNDAY" and len(calls) == 1


def test_429_honours_retry_after_and_is_not_counted_as_failure():
    calls = []

    def handler(req):
        calls.append(1)
        if len(calls) <= 3:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"ok": True})

    assert asyncio.run(_client(handler, max_attempts=1).get_shipment("A1")) == {"ok": True}


def test_gives_up_after_max_attempts():
    def handler(req):
        return httpx.Response(503)

    with pytest.raises(TMSError) as e:
        asyncio.run(_client(handler, max_attempts=3).get_shipment("A1"))
    assert e.value.retryable


def test_lost_response_is_deduplicated_by_idempotency_key():
    fake = FakeTMS(lost_rate=1.0)  # every write is applied, then its response is lost
    ndr = fake.add_ndr()
    client = TMSClient("k_lost", "http://tms", transport=fake.transport, rpm=0, backoff_base=0.0)
    import app.clock as clock
    from datetime import datetime, timezone
    clock.freeze(datetime(2026, 12, 28, 4, 0, tzinfo=timezone.utc))
    try:
        res = asyncio.run(client.reattempt(ndr["awb"], "2026-12-29", "evening", "", "ndr:x:reattempt:abc"))
    finally:
        clock.freeze(None)
    assert res["next_attempt"] == {"date": "2026-12-29", "slot": "evening"}
    assert fake.count(ndr["awb"], "REATTEMPT_SCHEDULED") == 1  # applied once despite the retry
    assert sum(1 for m, p in fake.requests if p.endswith("/reattempt")) == 2


def test_pagination_follows_next_page():
    fake = FakeTMS()
    for _ in range(120):
        fake.add_ndr()
    client = TMSClient("k_pages", "http://tms", transport=fake.transport, rpm=0, backoff_base=0.0)

    async def collect():
        return [n async for n in client.iter_ndr("open", per_page=50)]

    items = asyncio.run(collect())
    assert len(items) == 120 and len({n["awb"] for n in items}) == 120
    assert sum(1 for m, p in fake.requests if p == "/v1/ndr") == 3


def test_rate_limiter_blocks_beyond_rpm():
    async def go():
        rl = RateLimiter(2)
        await rl.acquire()
        await rl.acquire()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(rl.acquire(), timeout=0.2)

    asyncio.run(go())
