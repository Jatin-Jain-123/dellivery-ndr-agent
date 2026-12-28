"""Customer-facing WhatsApp-style web chat. A conversation is addressed by an unguessable token."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import agent, db, voice

router = APIRouter(prefix="/api/chat")


class MsgReq(BaseModel):
    text: str


class CallReq(BaseModel):
    call_id: str
    digit: str = ""


def _conv(token: str) -> dict:
    conv = db.query_one("SELECT * FROM conversations WHERE token=?", (token,))
    if not conv:
        raise HTTPException(404, "chat not found")
    return conv


@router.get("/{token}")
async def get_chat(token: str, after: int = 0):
    conv = _conv(token)
    msgs = db.query(
        "SELECT id, direction, sender, text, created_at FROM messages WHERE conversation_id=? AND id>? ORDER BY id",
        (conv["id"], after),
    )
    return {
        "brand": conv["brand"],
        "awb": conv["awb"],
        "state": conv["state"],
        "mode": conv["mode"],
        "language": conv["language"],
        "messages": msgs,
        "call": voice.view(voice.latest_call(conv["id"])),
    }


@router.post("/{token}/messages")
async def post_message(token: str, req: MsgReq):
    conv = _conv(token)
    text = req.text.strip()[:1000]
    if not text:
        raise HTTPException(400, "empty message")
    replies = await agent.handle_customer_message(conv["id"], text)
    return {"messages": [{"text": r} for r in replies]}


# ---- simulated voice call: the customer's side ------------------------------------------------------

async def _call_op(fn, token: str, req: CallReq, *args):
    conv = _conv(token)
    try:
        return {"call": await fn(conv["id"], req.call_id, *args)}
    except voice.CallError as e:
        raise HTTPException(409, str(e))


@router.post("/{token}/call/answer")
async def call_answer(token: str, req: CallReq):
    return await _call_op(voice.answer, token, req)


@router.post("/{token}/call/hangup")
async def call_hangup(token: str, req: CallReq):
    return await _call_op(voice.decline, token, req)


@router.post("/{token}/call/key")
async def call_key(token: str, req: CallReq):
    if req.digit not in tuple("0123456789*#"):
        raise HTTPException(400, "not a keypad key")
    return await _call_op(voice.press, token, req, req.digit)
