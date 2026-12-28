"""Simulated voice call (IVR with keypad) for customers who don't answer in chat.

No telephony provider is connected. The call "rings" in the customer's chat page: the browser speaks
each prompt with its own text-to-speech voice and the customer answers on an on-screen keypad.
Keypresses go through the same paths as chat: the same date rules, the same `agent._execute`
(idempotent write-back, double-booking guard) and the same opt-out. Swapping in a real provider
(Exotel, Twilio) means replacing the page with the provider's webhook; this state machine stays.

Call flow
  ringing --answer--> menu --1--> day --n--> slot --n--> confirm --1--> write, goodbye
                           --2/3--> confirm (prepaid / RTO) --1--> write, goodbye
                           --4--> address prompt sent to chat, goodbye
                           --9--> hand-off to ops, goodbye
                           --8--> opt-out (as STOP), goodbye
  ringing --decline / no answer--> ended; the chat timers carry on (one reminder, then ops)

Answering a call does not count as a chat reply: if the call ends without an outcome, the
conversation still hands off to ops on the usual schedule.
"""
from __future__ import annotations

import logging
import uuid
from datetime import date, timedelta

from . import agent, brands, clock, dates, db
from .config import settings
from .templates import render

log = logging.getLogger("voice")

LIVE = ("ringing", "in_progress")
SPEECH_LANG = {"en": "en-IN", "hinglish": "en-IN", "hi": "hi-IN", "ta": "ta-IN"}
SLOT_KEYS = {"1": "morning", "2": "afternoon", "3": "evening"}
MAX_INVALID = 3


class CallError(Exception):
    """A call can't be placed or the key can't be applied; the message says why."""


# ---- helpers -----------------------------------------------------------------------------------

def _get(call_id: str) -> dict | None:
    return db.query_one("SELECT * FROM calls WHERE id=?", (call_id,))


def _update(call: dict, **fields) -> None:
    for k, v in fields.items():
        call[k] = db.dumps(v) if k == "ctx_json" else v
    db.execute(f"UPDATE calls SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?",
               (*[call[k] for k in fields], call["id"]))


def _ctx(call: dict) -> dict:
    return db.loads(call.get("ctx_json")) or {}


def _system(conv: dict, key: str) -> None:
    """A status line in the chat ('Missed call from Dellivery'). Not an agent message: the chat timers ignore it."""
    db.add_message(conv["id"], "out", "system", render(key, conv["language"]))


def _say(conv: dict, key: str, **extra) -> str:
    return agent._say(conv, key, **extra)


def _menu_options(conv: dict) -> list[tuple[str, str]]:
    """(digit, option) pairs offered on this call, filtered by brand rules and the order."""
    b = conv["brand"]
    opts = []
    if brands.allows(b, "reattempt"):
        opts.append(("1", "reschedule"))
    if brands.allows(b, "prepaid") and str(conv.get("payment_mode") or "").upper() == "COD":
        opts.append(("2", "prepaid"))
    if brands.allows(b, "rto") and conv.get("reason_code") == "CUSTOMER_REFUSED":
        opts.append(("3", "rto"))
    if brands.allows(b, "address_update"):
        opts.append(("4", "address"))
    opts += [("9", "team"), ("8", "stop")]
    return opts


def _bookable_days() -> list[date]:
    return [d for d in dates.valid_dates() if any(not dates.slot_passed(d, s) for s in dates.SLOTS)]


def _open_slots(d: date) -> list[str]:
    return [s for s in dates.SLOTS if not dates.slot_passed(d, s)]


def _prompt(conv: dict, call: dict) -> str:
    """The prompt for the call's current step, in the customer's language."""
    lang, step, ctx = conv["language"], call["step"], _ctx(call)
    if step == "menu":
        lines = [_say(conv, f"v_opt_{opt}") for _, opt in _menu_options(conv)] + [_say(conv, "v_opt_repeat")]
        return " ".join(lines)
    if step == "day":
        days = [date.fromisoformat(x) for x in ctx.get("days", [])]
        lines = [_say(conv, "v_day_head")] + [_say(conv, "v_day_opt", n=i + 1, when=dates.fmt(d, lang)) for i, d in enumerate(days)]
        return " ".join(lines + [_say(conv, "v_back")])
    if step == "slot":
        d = date.fromisoformat(ctx["day"])
        lines = [_say(conv, "v_slot_head", when=dates.fmt(d, lang))]
        lines += [_say(conv, "v_slot_opt", n=k, slot=dates.slot_name(s, lang)) for k, s in SLOT_KEYS.items() if s in _open_slots(d)]
        return " ".join(lines + [_say(conv, "v_back")])
    if step == "confirm":
        action = ctx["action"]
        if action == "reattempt":
            d = date.fromisoformat(ctx["day"])
            return _say(conv, "v_confirm_reattempt", when=dates.fmt(d, lang), slot=dates.slot_name(ctx["slot"], lang))
        return _say(conv, f"v_confirm_{action}")
    return ctx.get("final", "")


def view(call: dict | None, conv: dict | None = None) -> dict | None:
    """What the customer's page needs: status, the text to speak and show, the keys that mean something."""
    if not call:
        return None
    conv = conv or db.get_conversation(call["conversation_id"])
    ctx = _ctx(call)
    out = {"id": call["id"], "status": call["status"], "step": call["step"], "outcome": call["outcome"],
           "speech_lang": SPEECH_LANG.get(conv["language"], "en-IN"), "language": conv["language"]}
    if call["status"] == "in_progress":
        out["prompt"] = ((ctx.get("note") or "") + " " + _prompt(conv, call)).strip()
    elif call["status"] == "completed":
        out["prompt"] = ctx.get("final", "")
    return out


def _expire(call: dict) -> dict:
    """A call nobody answered within the ring time becomes a missed call."""
    if call["status"] == "ringing":
        placed = clock.parse_iso(call["created_at"])
        if placed and clock.now() - placed >= timedelta(seconds=settings.voice_ring_s):
            _update(call, status="missed", ended_at=clock.iso())
            conv = db.get_conversation(call["conversation_id"])
            db.add_event(call["awb"], "CALL_MISSED", {}, call["conversation_id"])
            if conv and conv["state"] != "opted_out":
                _system(conv, "v_sys_missed")
    return call


def live_call(conv_id: str) -> dict | None:
    call = db.query_one(f"SELECT * FROM calls WHERE conversation_id=? AND status IN ({','.join('?' * len(LIVE))}) "
                        "ORDER BY created_at DESC LIMIT 1", (conv_id, *LIVE))
    if call:
        _expire(call)
        if call["status"] in LIVE:
            return call
    return None


def latest_call(conv_id: str) -> dict | None:
    """The live call, or one that just finished (so the page can play its goodbye)."""
    call = live_call(conv_id)
    if call:
        return call
    last = db.query_one("SELECT * FROM calls WHERE conversation_id=? ORDER BY created_at DESC LIMIT 1", (conv_id,))
    if last and last["status"] == "completed" and last["ended_at"]:
        ended = clock.parse_iso(last["ended_at"])
        if ended and clock.now() - ended < timedelta(seconds=30):
            return last
    return None


# ---- placing a call ----------------------------------------------------------------------------

def _can_call(conv: dict) -> str | None:
    if conv["state"] not in agent.ACTIVE_STATES:
        return f"conversation is {conv['state']}"
    if conv["mode"] != "agent":
        return "a person has taken over this conversation"
    if agent.is_opted_out(conv["tms_key_ref"], conv["phone_hash"], conv["awb"]):
        return "customer opted out"
    if live_call(conv["id"]):
        return "a call is already in progress"
    return None


async def place_call(conv_id: str, by: str) -> dict:
    async with agent._lock(conv_id):
        conv = db.get_conversation(conv_id)
        if conv is None:
            raise KeyError(conv_id)
        why = _can_call(conv)
        if why:
            raise CallError(why)
        call = {"id": uuid.uuid4().hex[:12], "conversation_id": conv_id, "awb": conv["awb"], "status": "ringing", "step": None,
                "ctx_json": None, "placed_by": by, "outcome": None, "created_at": clock.iso(), "answered_at": None, "ended_at": None}
        db.execute("INSERT INTO calls(id, conversation_id, awb, status, step, ctx_json, placed_by, outcome, created_at, answered_at, ended_at) "
                   "VALUES (:id, :conversation_id, :awb, :status, :step, :ctx_json, :placed_by, :outcome, :created_at, :answered_at, :ended_at)", call)
        db.add_event(conv["awb"], "CALL_PLACED", {"by": by, "simulated": True}, conv_id)
        _system(conv, "v_sys_calling")
        return view(call, conv)


def _due_for_auto_call(conv: dict) -> bool:
    """One automatic call per conversation, between the reminder and the hand-off, in calling hours."""
    if not settings.voice_enabled or not conv["reminder_sent_at"] or conv["mode"] != "agent":
        return False
    sent = clock.parse_iso(conv["reminder_sent_at"])
    last_cust = clock.parse_iso(conv["last_customer_at"])
    if not sent or (last_cust and last_cust >= sent):
        return False
    if clock.now() - sent < timedelta(seconds=settings.voice_call_after_reminder_s):
        return False
    hour = clock.now_ist().hour
    if not (settings.voice_hours_start <= hour < settings.voice_hours_end):
        return False
    return db.query_one("SELECT 1 FROM calls WHERE conversation_id=? LIMIT 1", (conv["id"],)) is None


async def tick() -> dict:
    stats = {"calls_placed": 0, "calls_missed": 0}
    for call in db.query("SELECT * FROM calls WHERE status='ringing'"):
        if _expire(call)["status"] == "missed":
            stats["calls_missed"] += 1
    if not settings.voice_enabled:
        return stats
    for conv in db.query(f"SELECT * FROM conversations WHERE mode='agent' AND state IN ({','.join('?' * len(agent.ACTIVE_STATES))})",
                         agent.ACTIVE_STATES):
        if _due_for_auto_call(conv):
            try:
                await place_call(conv["id"], "auto")
                stats["calls_placed"] += 1
            except CallError:
                pass
    return stats


# ---- the customer's side -----------------------------------------------------------------------

def _load(call_id: str, conv_id: str) -> tuple[dict, dict]:
    call = _get(call_id)
    if not call or call["conversation_id"] != conv_id:
        raise CallError("call not found")
    return _expire(call), db.get_conversation(conv_id)


async def answer(conv_id: str, call_id: str) -> dict:
    async with agent._lock(conv_id):
        call, conv = _load(call_id, conv_id)
        if call["status"] != "ringing":
            raise CallError(f"call is {call['status']}")
        if conv["state"] not in agent.ACTIVE_STATES or conv["mode"] != "agent":
            _update(call, status="ended", outcome="no_longer_needed", ended_at=clock.iso())
            raise CallError("call is no longer needed")
        _update(call, status="in_progress", step="menu", answered_at=clock.iso(), ctx_json={"note": _say(conv, "v_intro")})
        db.add_event(conv["awb"], "CALL_ANSWERED", {}, conv_id)
        return view(call, conv)


async def decline(conv_id: str, call_id: str) -> dict:
    async with agent._lock(conv_id):
        call, conv = _load(call_id, conv_id)
        if call["status"] == "ringing":
            _update(call, status="declined", ended_at=clock.iso())
            db.add_event(conv["awb"], "CALL_DECLINED", {}, conv_id)
            _system(conv, "v_sys_declined")
        elif call["status"] == "in_progress":
            _update(call, status="ended", outcome="hung_up", ended_at=clock.iso())
            db.add_event(conv["awb"], "CALL_ENDED", {"outcome": "hung_up", "step": call["step"]}, conv_id)
            _system(conv, "v_sys_ended")
        return view(call, conv)


def _finish(conv: dict, call: dict, outcome: str, final: str) -> None:
    ctx = _ctx(call)
    ctx.update(final=final, note=None)
    _update(call, status="completed", step="done", outcome=outcome, ctx_json=ctx, ended_at=clock.iso())
    db.add_event(conv["awb"], "CALL_ENDED", {"outcome": outcome}, conv["id"])
    _system(conv, "v_sys_ended")


def _goto(call: dict, step: str, note: str | None = None, **ctx_updates) -> None:
    ctx = _ctx(call)
    ctx.update(ctx_updates)
    ctx["note"] = note
    _update(call, step=step, ctx_json=ctx)


def _invalid(conv: dict, call: dict) -> None:
    ctx = _ctx(call)
    ctx["invalid"] = ctx.get("invalid", 0) + 1
    if ctx["invalid"] >= MAX_INVALID:
        _update(call, ctx_json=ctx)
        _finish(conv, call, "too_many_invalid_keys", _say(conv, "v_team"))
        return
    ctx["note"] = _say(conv, "v_invalid")
    _update(call, ctx_json=ctx)


async def press(conv_id: str, call_id: str, digit: str) -> dict:
    digit = (digit or "").strip()[:1]
    async with agent._lock(conv_id):
        call, conv = _load(call_id, conv_id)
        if call["status"] != "in_progress":
            raise CallError(f"call is {call['status']}")
        if conv["state"] == "opted_out":
            _finish(conv, call, "opted_out", "")
            return view(call, conv)
        db.add_event(conv["awb"], "CALL_KEY", {"step": call["step"], "key": digit}, conv_id)
        await _apply(conv, call, digit)
        return view(call, conv)


async def _apply(conv: dict, call: dict, digit: str) -> None:
    step, ctx, lang = call["step"], _ctx(call), conv["language"]
    if step == "menu":
        option = dict(_menu_options(conv)).get(digit)
        if digit == "0":
            _goto(call, "menu")
        elif option == "reschedule":
            days = _bookable_days()
            _goto(call, "day", days=[d.isoformat() for d in days])
        elif option in ("prepaid", "rto"):
            _goto(call, "confirm", action=option)
        elif option == "address":
            draft = db.loads(conv.get("draft_json")) or {}
            draft.update(kind="address", expecting="address")
            agent._save(conv, state="collecting", pending_json=None, draft_json=draft)
            agent._send(conv, _say(conv, "q_address"), meta={"kind": "after_call"})
            _finish(conv, call, "address_to_chat", _say(conv, "v_address"))
        elif option == "team":
            agent._send(conv, agent._handoff(conv, "customer_asked_on_call"))
            _finish(conv, call, "handed_off", _say(conv, "v_team"))
        elif option == "stop":
            for r in await agent._opt_out(conv):
                agent._send(conv, r)
            _finish(conv, call, "opted_out", _say(conv, "v_stop"))
        else:
            _invalid(conv, call)
        return

    if step == "day":
        days = ctx.get("days", [])
        if digit == "0":
            _goto(call, "menu")
        elif digit.isdigit() and 1 <= int(digit) <= len(days):
            _goto(call, "slot", day=days[int(digit) - 1])
        else:
            _invalid(conv, call)
        return

    if step == "slot":
        d = date.fromisoformat(ctx["day"])
        slot = SLOT_KEYS.get(digit)
        if digit == "0":
            _goto(call, "day", days=[x.isoformat() for x in _bookable_days()])
        elif slot and slot in _open_slots(d):
            _goto(call, "confirm", action="reattempt", slot=slot)
        else:
            _invalid(conv, call)
        return

    if step == "confirm":
        action = ctx["action"]
        if digit == "2":
            if action == "reattempt":
                _goto(call, "day", days=[x.isoformat() for x in _bookable_days()])
            else:
                _goto(call, "menu")
            return
        if digit != "1":
            _invalid(conv, call)
            return
        if action == "reattempt":
            payload = {"date": ctx["day"], "slot": ctx["slot"], "note": f"Customer confirmed on a simulated call, keypad ({lang})"}
        elif action == "prepaid":
            payload = {"mode": "prepaid"}
        else:
            payload = {"reason": "Customer declined the order on a simulated call (keypad)"}
        pending = {"action": action, "payload": payload}
        db.add_event(conv["awb"], "CONFIRMED_ON_CALL", {"action": action, "payload": agent._redact_payload(action, payload)}, conv["id"])
        agent._save(conv, pending_json=pending)
        replies = await agent._execute(conv, pending, by="voice")
        for r in replies:
            if r and conv["state"] != "opted_out":
                agent._send(conv, r)  # the written confirmation (and any payment link) lands in the chat too
        if conv["state"] == "completed":
            final = _say(conv, f"v_done_{action}", when=dates.fmt(date.fromisoformat(ctx["day"]), lang) if action == "reattempt" else "",
                         slot=dates.slot_name(ctx.get("slot", ""), lang))
            if action == "reattempt" and str(conv.get("payment_mode") or "").upper() == "COD" and conv.get("cod_amount"):
                final += " " + _say(conv, "v_cod")
            _finish(conv, call, action, final)
        elif conv["state"] == "collecting":  # e.g. the slot passed while they were choosing
            _goto(call, "day", note=_say(conv, "v_slot_passed"), days=[x.isoformat() for x in _bookable_days()])
        else:
            _finish(conv, call, conv["state"], _say(conv, "v_failed"))
        return
