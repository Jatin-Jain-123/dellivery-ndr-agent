"""NDR intake: polling (primary; the TMS webhook drops events) + webhook (fast path)."""
from __future__ import annotations

import logging

from . import agent, clock, db
from .config import settings
from .tms import TMSError, client_for, key_ref

log = logging.getLogger("poller")

_cursor: dict[str, int] = {}  # key_ref -> first page worth re-reading


def _seen(ref: str, ndr_id: str) -> bool:
    return bool(db.query_one("SELECT 1 FROM seen_ndrs WHERE tms_key_ref=? AND ndr_id=?", (ref, ndr_id)))


def _mark_seen(ref: str, ndr_id: str) -> None:
    db.execute("INSERT OR IGNORE INTO seen_ndrs(tms_key_ref, ndr_id, created_at) VALUES (?,?,?)", (ref, ndr_id, clock.iso()))


async def ingest(ndr: dict, api_key: str, source: str) -> str | None:
    """Start a conversation for an NDR once. Returns the conversation id if one was started."""
    ref = key_ref(api_key)
    if _seen(ref, ndr["ndr_id"]) or db.query_one("SELECT 1 FROM conversations WHERE ndr_id=?", (ndr["ndr_id"],)):
        _mark_seen(ref, ndr["ndr_id"])
        return None
    _mark_seen(ref, ndr["ndr_id"])
    conv, _ = await agent.start_conversation(ndr, api_key, source)
    return conv["id"]


async def poll_once(api_key: str | None = None, max_new: int | None = None) -> dict:
    api_key = api_key or settings.tms_api_key
    if not api_key:
        return {"error": "no TMS_API_KEY configured"}
    max_new = settings.poll_max_new_per_cycle if max_new is None else max_new
    tms = client_for(api_key)
    ref = key_ref(api_key)
    page: int | None = _cursor.get(ref, 1)
    started, scanned = 0, 0
    try:
        while page and started < max_new:
            data = await tms.list_ndr("open", page, 50)
            for ndr in data.get("data", []):
                scanned += 1
                if started >= max_new:
                    break
                if await ingest(ndr, api_key, "poller"):
                    started += 1
            else:
                if data.get("next_page"):
                    _cursor[ref] = data["next_page"]
            page = data.get("next_page") if started < max_new else None
    except TMSError as e:
        log.warning("poll failed: %s", e)
        return {"started": started, "scanned": scanned, "error": e.code}
    return {"started": started, "scanned": scanned}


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
