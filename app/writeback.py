"""Idempotent write-back of conversation outcomes to the TMS.

Every write goes through a ledger row keyed by a deterministic Idempotency-Key:

    key = "ndr:{ndr_id}:{action}:{sha256(canonical payload)[:16]}"

1. The row is persisted *before* the first HTTP attempt.
2. The TMS client retries 5xx/timeouts with that same key, so a write whose response was
   lost is deduplicated by the TMS rather than applied twice.
3. If the ledger already shows the key succeeded (customer said "yes" twice, the eval
   harness re-sent a message, the process restarted), we return the stored response and make
   no TMS call at all.
4. If retries are exhausted we reconcile by reading the shipment: if the TMS already shows the
   desired state, the write is marked succeeded; otherwise it is parked as `retry_pending`
   and the background tick retries it with the same key.
"""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass

from . import clock, db
from .tms import TMSClient, TMSError

log = logging.getLogger("writeback")


BUSINESS_ERRORS = {"BAD_DATE", "SUNDAY", "BAD_SLOT", "BAD_PINCODE", "NOT_SERVICEABLE", "OPTED_OUT", "NOT_FOUND", "UNAUTHORIZED"}


@dataclass
class WriteResult:
    ok: bool
    response: dict | None = None
    error_code: str | None = None
    deferred: bool = False
    deduped: bool = False


def idem_key(ndr_id: str, action: str, payload: dict) -> str:
    canon = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return f"ndr:{ndr_id}:{action}:{hashlib.sha256(canon.encode()).hexdigest()[:16]}"


async def _call(tms: TMSClient, awb: str, action: str, payload: dict, key: str, on_event) -> dict:
    if action == "reattempt":
        return await tms.reattempt(awb, payload["date"], payload["slot"], payload.get("note", ""), key, on_event)
    if action == "address_update":
        return await tms.update_address(awb, payload["line1"], payload.get("landmark", ""), payload["city"], payload["pincode"], key, on_event)
    if action == "prepaid":
        return await tms.set_prepaid(awb, key, on_event)
    if action == "rto":
        return await tms.rto(awb, payload.get("reason", ""), key, on_event)
    if action == "opt_out":
        return await tms.opt_out(awb, key, on_event)
    raise ValueError(f"unknown action {action}")


def _matches(action: str, payload: dict, shipment: dict) -> bool:
    if action == "reattempt":
        na = shipment.get("next_attempt") or {}
        return na.get("date") == payload["date"] and na.get("slot") == payload["slot"]
    if action == "address_update":
        a = shipment.get("address") or {}
        return a.get("pincode") == payload["pincode"] and a.get("line1") == payload["line1"]
    if action == "prepaid":
        return str(shipment.get("payment_mode", "")).upper().startswith("PREPAID")
    if action == "rto":
        return shipment.get("status") == "RTO_CONFIRMED"
    if action == "opt_out":
        return bool(shipment.get("opted_out"))
    return False


def succeeded_for_ndr(ndr_id: str, action: str) -> list[dict]:
    return db.query("SELECT * FROM writebacks WHERE ndr_id=? AND action=? AND status='succeeded'", (ndr_id, action))


async def execute(*, conversation_id: str, ndr_id: str, awb: str, action: str, payload: dict, tms: TMSClient) -> WriteResult:
    key = idem_key(ndr_id, action, {k: v for k, v in payload.items() if k != "note"})
    row = db.query_one("SELECT * FROM writebacks WHERE idem_key=?", (key,))
    now = clock.iso()
    if row and row["status"] == "succeeded":
        db.add_event(awb, "WRITEBACK_DEDUPED", {"action": action, "idempotency_key": key}, conversation_id)
        return WriteResult(True, db.loads(row["response_json"]), deduped=True)
    if row is None:
        db.execute(
            "INSERT INTO writebacks(conversation_id, ndr_id, awb, action, payload_json, idem_key, status, attempts, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (conversation_id, ndr_id, awb, action, db.dumps(payload), key, "in_flight", 0, now, now),
        )
    db.add_event(awb, "WRITEBACK_STARTED", {"action": action, "payload": payload, "idempotency_key": key}, conversation_id)

    async def on_event(type_: str, detail: dict) -> None:
        db.add_event(awb, type_, {"action": action, **detail}, conversation_id)

    db.execute("UPDATE writebacks SET attempts=attempts+1, updated_at=? WHERE idem_key=?", (clock.iso(), key))
    try:
        resp = await _call(tms, awb, action, payload, key, on_event)
    except TMSError as e:
        if not e.retryable and e.code not in BUSINESS_ERRORS:
            # Unexpected rejection (e.g. a 409 "duplicate key" after a lost response): check
            # whether the change is already in the TMS before calling it a failure.
            try:
                shipment = await tms.get_shipment(awb)
                if _matches(action, payload, shipment):
                    _mark_ok(key, shipment)
                    db.add_event(awb, "WRITEBACK_RECONCILED", {"action": action, "note": f"{e.code}; TMS already shows the change"}, conversation_id)
                    return WriteResult(True, shipment)
            except TMSError:
                pass
        if not e.retryable:
            db.execute("UPDATE writebacks SET status='rejected', last_error=?, updated_at=? WHERE idem_key=?", (str(e), clock.iso(), key))
            db.add_event(awb, "WRITEBACK_REJECTED", {"action": action, "code": e.code, "message": e.message}, conversation_id)
            return WriteResult(False, error_code=e.code)
        # retries exhausted: did the write land anyway? (lost response)
        try:
            shipment = await tms.get_shipment(awb)
            if _matches(action, payload, shipment):
                _mark_ok(key, shipment)
                db.add_event(awb, "WRITEBACK_RECONCILED", {"action": action, "note": "TMS already shows the change"}, conversation_id)
                return WriteResult(True, shipment)
        except TMSError:
            pass
        db.execute("UPDATE writebacks SET status='retry_pending', last_error=?, updated_at=? WHERE idem_key=?", (str(e), clock.iso(), key))
        db.add_event(awb, "WRITEBACK_DEFERRED", {"action": action, "error": str(e)}, conversation_id)
        return WriteResult(False, error_code=e.code, deferred=True)
    _mark_ok(key, resp)
    db.add_event(awb, "WRITEBACK_SUCCEEDED", {"action": action, "tms_status": resp.get("status")}, conversation_id)
    return WriteResult(True, resp)


def _mark_ok(key: str, resp: dict) -> None:
    db.execute("UPDATE writebacks SET status='succeeded', response_json=?, last_error=NULL, updated_at=? WHERE idem_key=?",
               (db.dumps(resp), clock.iso(), key))


def unresolved_for_ndr(ndr_id: str, action: str) -> list[dict]:
    return db.query("SELECT * FROM writebacks WHERE ndr_id=? AND action=? AND status IN ('retry_pending','in_flight')", (ndr_id, action))


async def settle(row: dict, tms: TMSClient, conversation_id: str) -> str:
    """Decide a parked write by reading the shipment: 'landed' (its response was lost but the TMS shows it),
    'superseded' (the TMS does not show it, so it never applied and will not be retried), or 'unknown'."""
    payload = db.loads(row["payload_json"])
    try:
        shipment = await tms.get_shipment(row["awb"])
    except TMSError:
        return "unknown"
    if _matches(row["action"], payload, shipment):
        _mark_ok(row["idem_key"], shipment)
        db.add_event(row["awb"], "WRITEBACK_RECONCILED", {"action": row["action"], "note": "parked write had landed"}, conversation_id)
        return "landed"
    db.execute("UPDATE writebacks SET status='superseded', updated_at=? WHERE idem_key=?", (clock.iso(), row["idem_key"]))
    db.add_event(row["awb"], "WRITEBACK_SUPERSEDED", {"action": row["action"], "idempotency_key": row["idem_key"],
                                                      "note": "not in the TMS; replaced by the customer's newer choice"}, conversation_id)
    return "superseded"


def pending_retries(max_attempts: int = 30) -> list[dict]:
    return db.query("SELECT * FROM writebacks WHERE status IN ('retry_pending','in_flight') AND attempts < ?", (max_attempts,))
