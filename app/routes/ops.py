"""Ops console API: live list, conversation view, human takeover, actions, metrics, timeline."""
from __future__ import annotations

import hmac
import random

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel

from .. import agent, brands, db, nlu_llm, poller, voice
from ..config import settings
from ..tms import TMSError, client_for

REASONS = ["CUSTOMER_NOT_REACHABLE", "ADDRESS_ISSUE", "FUTURE_DELIVERY_REQUESTED", "CUSTOMER_REFUSED", "COD_NOT_READY"]


def auth(x_ops_token: str | None = Header(default=None)) -> None:
    """Fail closed: without OPS_TOKEN configured the ops API is locked, unless OPS_ALLOW_OPEN is set for local
    development. The token travels only in the X-Ops-Token header (never the URL, which ends up in access logs)."""
    if not settings.ops_token:
        if settings.ops_allow_open:
            return
        raise HTTPException(401, "ops console locked: set OPS_TOKEN on the server")
    if not x_ops_token or not hmac.compare_digest(x_ops_token.encode(), settings.ops_token.encode()):
        raise HTTPException(401, "ops token required")


router = APIRouter(prefix="/api/ops", dependencies=[Depends(auth)])


class SendReq(BaseModel):
    text: str
    agent: str = "ops"


class ActionReq(BaseModel):
    action: str
    payload: dict = {}
    agent: str = "ops"


class AgentReq(BaseModel):
    agent: str = "ops"


class DemoReq(BaseModel):
    reason_code: str | None = None
    language: str | None = None
    customer_name: str | None = None


LIST_COLS = ("id, token, awb, brand, reason_code, language, state, mode, outcome, needs_ops, handoff_reason, customer_name, "
             "phone_masked, city, created_at, last_customer_at, last_agent_at, resolved_at, source, reminder_sent_at")


@router.get("/conversations")
async def list_conversations(
    state: str | None = None, reason: str | None = None, brand: str | None = None, language: str | None = None,
    outcome: str | None = None, mode: str | None = None, needs_ops: bool | None = None, q: str | None = None,
    limit: int = 100, offset: int = 0,
):
    where, params = [], []
    for col, val in (("state", state), ("reason_code", reason), ("brand", brand), ("language", language), ("outcome", outcome), ("mode", mode)):
        if val:
            where.append(f"{col}=?")
            params.append(val)
    if needs_ops is not None:
        where.append("needs_ops=?")
        params.append(1 if needs_ops else 0)
    if q:
        where.append("(awb LIKE ? OR id LIKE ? OR customer_name LIKE ?)")
        params += [f"%{q}%"] * 3
    sql = f"SELECT {LIST_COLS} FROM conversations"
    if where:
        sql += " WHERE " + " AND ".join(where)
    total = db.query_one(f"SELECT COUNT(*) AS n FROM conversations{' WHERE ' + ' AND '.join(where) if where else ''}", tuple(params))["n"]
    sql += " ORDER BY COALESCE(last_customer_at, last_agent_at, created_at) DESC LIMIT ? OFFSET ?"
    rows = db.query(sql, (*params, min(limit, 500), offset))
    for r in rows:
        last = db.query_one("SELECT text, sender FROM messages WHERE conversation_id=? ORDER BY id DESC LIMIT 1", (r["id"],))
        r["last_message"] = (last["text"][:90] if last else "")
        r["last_sender"] = last["sender"] if last else None
    return {"total": total, "items": rows}


@router.get("/conversations/{conv_id}")
async def get_conversation(conv_id: str):
    conv = db.get_conversation(conv_id)
    if not conv:
        raise HTTPException(404)
    conv.pop("tms_key_ref", None)
    conv.pop("phone_hash", None)
    for k, name in (("address_json", "address"), ("items_json", "items"), ("pending_json", "pending"), ("draft_json", "draft"),
                    ("outcome_json", "outcome_detail")):
        conv[name] = db.loads(conv.pop(k))
    conv["messages"] = db.query("SELECT id, direction, sender, text, created_at, meta_json FROM messages WHERE conversation_id=? ORDER BY id", (conv_id,))
    conv["writebacks"] = db.query("SELECT action, payload_json, idem_key, status, attempts, last_error, updated_at FROM writebacks WHERE conversation_id=? ORDER BY id", (conv_id,))
    conv["brand_config"] = brands.get(conv["brand"])
    conv["calls"] = db.query("SELECT id, status, step, placed_by, outcome, created_at, answered_at, ended_at FROM calls "
                             "WHERE conversation_id=? ORDER BY created_at", (conv_id,))
    return conv


@router.get("/shipments/{awb}/timeline")
async def timeline(awb: str):
    events = db.query("SELECT type, detail_json, conversation_id, created_at FROM events WHERE awb=? ORDER BY id", (awb,))
    for e in events:
        e["detail"] = db.loads(e.pop("detail_json"))
    tms_view = None
    conv = db.query_one("SELECT tms_key_ref FROM conversations WHERE awb=? ORDER BY created_at DESC LIMIT 1", (awb,))
    if conv:
        key = db.query_one("SELECT api_key FROM tms_keys WHERE ref=?", (conv["tms_key_ref"],))
        if key:
            try:
                tms_view = await client_for(key["api_key"]).get_shipment(awb)
            except TMSError as e:
                tms_view = {"error": e.code}
    return {"awb": awb, "events": events, "tms": tms_view}


@router.post("/conversations/{conv_id}/takeover")
async def takeover(conv_id: str, req: AgentReq):
    await agent.takeover(conv_id, req.agent)
    return {"ok": True}


@router.post("/conversations/{conv_id}/release")
async def release(conv_id: str, req: AgentReq):
    await agent.release(conv_id, req.agent)
    return {"ok": True}


@router.post("/conversations/{conv_id}/messages")
async def send(conv_id: str, req: SendReq):
    try:
        return await agent.ops_send(conv_id, req.text.strip(), req.agent)
    except PermissionError as e:
        raise HTTPException(409, str(e))


@router.post("/conversations/{conv_id}/actions")
async def action(conv_id: str, req: ActionReq):
    try:
        return await agent.ops_action(conv_id, req.action, req.payload, req.agent)
    except (KeyError, ValueError) as e:
        raise HTTPException(400, str(e))


@router.post("/conversations/{conv_id}/call")
async def place_call(conv_id: str, req: AgentReq):
    """Ring the customer's chat page with a simulated keypad call (demo of the voice fallback)."""
    try:
        return {"call": await voice.place_call(conv_id, f"ops:{req.agent}")}
    except KeyError:
        raise HTTPException(404)
    except voice.CallError as e:
        raise HTTPException(409, str(e))


@router.get("/metrics")
async def metrics():
    return agent.metrics()


@router.post("/poll")
async def poll_now():
    return await poller.poll_once(max_new=10)


@router.post("/tick")
async def tick_now():
    return await agent.tick()


@router.post("/demo")
async def demo(req: DemoReq):
    """Create a fresh NDR in the TMS sandbox and start a conversation for it (for live demos)."""
    if not settings.tms_api_key:
        raise HTTPException(400, "TMS_API_KEY not configured")
    tms = client_for(settings.tms_api_key)
    reason = req.reason_code if req.reason_code in REASONS else random.choice(REASONS)
    lang = req.language if req.language in ("en", "hi", "hinglish", "ta") else "en"
    name = req.customer_name or random.choice(["Asha", "Ravi", "Meena", "Arjun", "Divya", "Karthik"])
    try:
        ndr = await tms.create_sandbox_ndr(reason, lang, name)
        shipment = await tms.get_shipment(ndr["awb"])
    except TMSError as e:
        raise HTTPException(502, f"TMS error: {e.code}")
    conv, _ = await agent.start_conversation(ndr, settings.tms_api_key, "demo", shipment)
    return {"conversation_id": conv["id"], "chat_url": f"/c/{conv['token']}"}


@router.get("/config")
async def config():
    return {
        "eval_hooks_enabled": settings.eval_hooks_enabled,
        "poll_enabled": settings.poll_enabled,
        "tms_key_configured": bool(settings.tms_api_key),
        "llm_enabled": nlu_llm.enabled(),
        "llm_model": settings.llm_model,
        "llm_last_error": nlu_llm.last_error,
        "opt_out_scope": settings.opt_out_scope,
        "reminder_after_s": settings.reminder_after_s,
        "handoff_after_reminder_s": settings.handoff_after_reminder_s,
        "voice_enabled": settings.voice_enabled,
        "voice_call_after_reminder_s": settings.voice_call_after_reminder_s,
        "brands": brands._load(),
    }
