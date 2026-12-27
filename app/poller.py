"""NDR intake: polling (primary; the TMS webhook drops events) + webhook (fast path)."""
from __future__ import annotations

import logging

from . import agent, clock, db
from .config import settings
from .tms import TMSError, client_for, key_ref

log = logging.getLogger("poller")

_cursor: dict[str, int] = {}  # kept for compatibility with older tests; scanning always restarts at page 1


def _seen(ref: str, ndr_id: str) -> bool:
    return bool(db.query_one("SELECT 1 FROM seen_ndrs WHERE tms_key_ref=? AND ndr_id=?", (ref, ndr_id)))


def _mark_seen(ref: str, ndr_id: str) -> None:
    db.execute("INSERT OR IGNORE INTO seen_ndrs(tms_key_ref, ndr_id, created_at) VALUES (?,?,?)", (ref, ndr_id, clock.iso()))


async def ingest(ndr: dict, api_key: str, source: str) -> str | None:
    """Start a conversation for an NDR once. Returns the conversation id if one was started.

    The NDR is marked seen only after its conversation exists, so a failure here is retried on the next poll.
    The shipment is read first so the TMS's own opt-out flag and status are honoured on this path too."""
    ref = key_ref(api_key)
    if _seen(ref, ndr["ndr_id"]):
        return None
    if db.query_one("SELECT 1 FROM conversations WHERE ndr_id=? AND tms_key_ref=?", (ndr["ndr_id"], ref)):
        _mark_seen(ref, ndr["ndr_id"])
        return None
    try:
        shipment = await client_for(api_key).get_shipment(ndr["awb"])
    except TMSError as e:
        if e.retryable:
            raise  # try again next cycle rather than contacting someone who may have opted out
        shipment = None
    conv, _ = await agent.start_conversation(ndr, api_key, source, shipment)
    _mark_seen(ref, ndr["ndr_id"])
    return conv["id"]


async def poll_once(api_key: str | None = None, max_new: int | None = None) -> dict:
    """One intake pass. Always scans from page 1: the open list shrinks as NDRs close, so items shift onto
    pages already read, and a forward-only cursor would skip them. Oldest NDRs come first, which are also the
    closest to being returned. Pages of already-seen NDRs cost one request each; the pass stops as soon as
    `max_new` conversations have started."""
    api_key = api_key or settings.tms_api_key
    if not api_key:
        return {"error": "no TMS_API_KEY configured"}
    max_new = settings.poll_max_new_per_cycle if max_new is None else max_new
    tms = client_for(api_key)
    page: int | None = 1
    started, scanned, pages = 0, 0, 0
    try:
        while page and started < max_new:
            data = await tms.list_ndr("open", page, 50)
            pages += 1
            for ndr in data.get("data", []):
                if started >= max_new:
                    break
                scanned += 1
                if await ingest(ndr, api_key, "poller"):
                    started += 1
            page = data.get("next_page")
    except TMSError as e:
        log.warning("poll failed: %s", e)
        return {"started": started, "scanned": scanned, "pages": pages, "error": e.code}
    return {"started": started, "scanned": scanned, "pages": pages}


async def handle_webhook(body: dict) -> dict:
    """Webhook events are hints: we re-read the NDR from the TMS instead of trusting the payload."""
    api_key = settings.tms_api_key
    if not api_key:
        return {"accepted": False, "reason": "no TMS key configured"}
    data = body.get("data") or body.get("ndr") or body
    awb = data.get("awb") if isinstance(data, dict) else None
    if not awb:
        return {"accepted": False, "reason": "no awb in event"}
    ndr = await client_for(api_key).get_ndr_by_awb(awb)
    if not ndr:
        return {"accepted": False, "reason": "unknown awb"}
    conv_id = await ingest(ndr, api_key, "webhook")
    return {"accepted": True, "conversation_id": conv_id}
