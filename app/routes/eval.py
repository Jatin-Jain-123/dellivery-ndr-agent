"""Test hooks used by the automated graders. Enabled only when EVAL_HOOKS_ENABLED=1."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import agent, db
from ..config import settings
from ..tms import TMSError, client_for

router = APIRouter(prefix="/api/eval")


class StartReq(BaseModel):
    awb: str
    tms_api_key: str


class MsgReq(BaseModel):
    text: str


def _guard() -> None:
    if not settings.eval_hooks_enabled:
        raise HTTPException(404, "eval hooks disabled")


@router.post("/conversations")
async def start(req: StartReq):
    _guard()
    tms = client_for(req.tms_api_key)
    try:
        ndr = await tms.get_ndr_by_awb(req.awb)
    except TMSError as e:
        raise HTTPException(502 if e.retryable else e.status or 502, f"TMS error: {e.code}")
    if not ndr:
        raise HTTPException(404, "no NDR for that AWB")
    try:
        shipment = await tms.get_shipment(req.awb)
    except TMSError:
        shipment = None
    conv, msgs = await agent.start_conversation(ndr, req.tms_api_key, "eval", shipment)
    return {"conversation_id": conv["id"], "messages": [{"text": m} for m in msgs]}


@router.post("/conversations/{conv_id}/messages")
async def message(conv_id: str, req: MsgReq):
    _guard()
    if not db.get_conversation(conv_id):
        raise HTTPException(404, "unknown conversation")
    replies = await agent.handle_customer_message(conv_id, req.text)
    return {"messages": [{"text": m} for m in replies]}


@router.post("/conversations/{conv_id}/no-reply")
async def simulate_silence(conv_id: str):
    """Extra hook (not used by graders): fast-forward one silence step - send the reminder,
    or, if the reminder was already sent, hand the conversation to ops."""
    _guard()
    conv = db.get_conversation(conv_id)
    if not conv:
        raise HTTPException(404, "unknown conversation")
    before = db.query_one("SELECT COALESCE(MAX(id),0) AS m FROM messages WHERE conversation_id=?", (conv_id,))["m"]
    await agent.force_silence_step(conv_id)
    rows = db.query("SELECT text FROM messages WHERE conversation_id=? AND id>? AND direction='out'", (conv_id, before))
    conv = db.get_conversation(conv_id)
    return {"messages": [{"text": r["text"]} for r in rows], "state": conv["state"], "needs_ops": bool(conv["needs_ops"])}
