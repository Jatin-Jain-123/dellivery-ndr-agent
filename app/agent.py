"""Conversation orchestrator: one state machine per NDR conversation.

States
  awaiting_reply        opening sent, nothing from the customer yet
  collecting            gathering slot / address details
  awaiting_confirmation a structured outcome is read back; waiting for yes/no
  completed             outcome written to the TMS
  closed                ended politely (abuse)
  handed_off            with the ops desk (no reply after reminder, write-back stuck, repeated confusion)
  opted_out             customer said STOP; nothing is ever sent again
Mode: 'agent' (bot replies) or 'human' (ops took over; bot is silent).
"""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
import uuid
from datetime import date, timedelta
from statistics import median

from . import brands, clock, dates, db, nlu, writeback
from .config import settings
from .lang import initial_language
from .nlu_rules import Interp
from .pii import mask_phone, phone_hash
from .templates import render
from .tms import TMSClient, TMSError, client_for, key_ref

log = logging.getLogger("agent")

ACTIVE_STATES = ("awaiting_reply", "collecting", "awaiting_confirmation")
RESCUE_OUTCOMES = ("reattempt", "address_update", "prepaid")
PIN_RE = re.compile(r"[1-9]\d{5}")

_locks: dict[str, asyncio.Lock] = {}


def _lock(conv_id: str) -> asyncio.Lock:
    if conv_id not in _locks:
        _locks[conv_id] = asyncio.Lock()
    return _locks[conv_id]


# ---- helpers -----------------------------------------------------------------------------------

def _tms_for(conv: dict) -> TMSClient:
    row = db.query_one("SELECT api_key FROM tms_keys WHERE ref=?", (conv["tms_key_ref"],))
    if not row:
        raise RuntimeError("no TMS key for conversation")
    return client_for(row["api_key"])


def _remember_key(api_key: str) -> str:
    ref = key_ref(api_key)
    db.execute("INSERT OR IGNORE INTO tms_keys(ref, api_key) VALUES (?,?)", (ref, api_key))
    return ref


def _item_name(items: list | None) -> str:
    if not items:
        return "order"
    names = [i.get("name", "item") for i in items]
    return names[0] if len(names) == 1 else f"{names[0]} +{len(names) - 1}"


def _first_name(name: str | None) -> str:
    return (name or "").split()[0] if name else ""


def _params(conv: dict, **extra) -> dict:
    p = {
        "name": _first_name(conv.get("customer_name")),
        "brand": conv.get("brand") or "your",
        "item": _item_name(db.loads(conv.get("items_json"))),
        "amount": _fmt_amount(conv.get("cod_amount")),
        "options": dates.options_text(conv["language"]),
        "ops": settings.ops_contact,
    }
    p.update(extra)
    return p


def _fmt_amount(v) -> str:
    try:
        f = float(v)
        return str(int(f)) if f.is_integer() else f"{f:.2f}"
    except (TypeError, ValueError):
        return ""


def _say(conv: dict, key: str, **extra) -> str:
    return render(key, conv["language"], **_params(conv, **extra))


def _question(conv: dict) -> str:
    """The question for the current step, used by redirects and reminders."""
    draft = db.loads(conv.get("draft_json")) or {}
    pending = db.loads(conv.get("pending_json"))
    if conv["state"] == "awaiting_confirmation" and pending:
        return _say(conv, "reconfirm")
    kind = draft.get("kind")
    if kind == "address" or (not kind and conv["reason_code"] == "ADDRESS_ISSUE"):
        return _say(conv, "q_address")
    if kind == "reattempt":
        return _say(conv, "q_reattempt")
    if conv["reason_code"] == "CUSTOMER_REFUSED":
        return _say(conv, "q_refused")
    if conv["reason_code"] == "COD_NOT_READY" and brands.allows(conv["brand"], "prepaid"):
        return _say(conv, "q_cod")
    return _say(conv, "q_reattempt")


def _send(conv: dict, text: str, sender: str = "agent", meta: dict | None = None) -> str:
    db.add_message(conv["id"], "out", sender, text, meta)
    db.add_event(conv["awb"], "MESSAGE_SENT", {"sender": sender, **(meta or {})}, conv["id"])
    db.update_conversation(conv["id"], last_agent_at=clock.iso())
    conv["last_agent_at"] = clock.iso()
    return text


def _save(conv: dict, **fields) -> None:
    for k, v in fields.items():
        if k in ("draft_json", "pending_json", "outcome_json"):
            v = db.dumps(v)
        conv[k] = v
    db.update_conversation(conv["id"], **{k: conv[k] for k in fields})


def _last_agent_text(conv_id: str) -> str | None:
    row = db.query_one("SELECT text FROM messages WHERE conversation_id=? AND direction='out' ORDER BY id DESC LIMIT 1", (conv_id,))
    return row["text"] if row else None


# ---- opt-out registry ----------------------------------------------------------------------------

def is_opted_out(tms_key_ref: str, phash: str, awb: str) -> bool:
    """Opt-outs never cross TMS tenants. Within a tenant the scope is a setting: by phone number
    (real customers) or by shipment (sandbox, where every test NDR shares one phone number)."""
    if settings.opt_out_scope == "shipment":
        return bool(db.query_one("SELECT 1 FROM opt_outs WHERE tms_key_ref=? AND awb=?", (tms_key_ref, awb)))
    return bool(db.query_one("SELECT 1 FROM opt_outs WHERE tms_key_ref=? AND phone_hash=?", (tms_key_ref, phash)))


# ---- conversation start ------------------------------------------------------------------------

async def start_conversation(ndr: dict, api_key: str, source: str, shipment: dict | None = None) -> tuple[dict, list[str]]:
    ref = _remember_key(api_key)
    customer = ndr.get("customer") or {}
    address = ndr.get("address") or {}
    conv_id = "c_" + uuid.uuid4().hex[:12]
    phash = phone_hash(customer.get("phone"))
    lang = brands.language_for(ndr.get("brand"), initial_language(customer.get("preferred_language"), address.get("city")))
    now = clock.iso()
    conv = {
        "id": conv_id, "token": secrets.token_urlsafe(12), "ndr_id": ndr["ndr_id"], "awb": ndr["awb"],
        "brand": ndr.get("brand"), "reason_code": ndr.get("reason_code"), "courier_remark": ndr.get("courier_remark"),
        "attempt_no": ndr.get("attempt_no"), "attempted_at": ndr.get("attempted_at"),
        "payment_mode": (shipment or {}).get("payment_mode") or ndr.get("payment_mode"), "cod_amount": ndr.get("cod_amount"),
        "customer_name": customer.get("name"), "phone_masked": mask_phone(customer.get("phone")), "phone_hash": phash,
        "city": address.get("city"), "address_json": db.dumps(address), "items_json": db.dumps(ndr.get("items")),
        "tms_key_ref": ref, "language": lang, "state": "awaiting_reply", "mode": "agent", "source": source,
        "created_at": now, "draft_json": db.dumps({}), "unclear_count": 0, "needs_ops": 0,
    }
    cols = ", ".join(conv)
    db.execute(f"INSERT INTO conversations({cols}) VALUES ({', '.join('?' for _ in conv)})", tuple(conv.values()))
    db.add_event(conv["awb"], "NDR_RECEIVED", {"ndr_id": ndr["ndr_id"], "reason": ndr.get("reason_code"), "remark": ndr.get("courier_remark"),
                                               "attempt_no": ndr.get("attempt_no"), "source": source}, conv_id)

    if is_opted_out(ref, phash, conv["awb"]) or (shipment or {}).get("opted_out"):
        _save(conv, state="opted_out", outcome="opted_out")
        db.add_event(conv["awb"], "CONTACT_SKIPPED", {"reason": "customer opted out earlier"}, conv_id)
        return conv, []
    status = (shipment or {}).get("status")
    if status in ("RTO_CONFIRMED", "DELIVERED"):
        _save(conv, state="closed", outcome="skipped_" + status.lower())
        db.add_event(conv["awb"], "CONTACT_SKIPPED", {"reason": f"shipment already {status}"}, conv_id)
        return conv, []

    text = _opening(conv)
    db.add_event(conv["awb"], "CONVERSATION_STARTED", {"language": lang, "channel": "web-chat"}, conv_id)
    _send(conv, text, meta={"kind": "opening"})
    return conv, [text]


def _opening(conv: dict) -> str:
    cfg = brands.get(conv["brand"])
    from .templates import T

    greet_key = "greet_formal" if cfg.get("tone") == "formal" and conv["language"] in T["greet_formal"] else "greet"
    greet = render(greet_key, conv["language"], **_params(conv))
    reason = conv["reason_code"] or "CUSTOMER_NOT_REACHABLE"
    remark = (conv.get("courier_remark") or "").lower()
    key = f"open_{reason}"
    if reason == "CUSTOMER_REFUSED" and "not ordered" in remark:
        key = "open_CUSTOMER_REFUSED_not_ordered"
    if reason == "COD_NOT_READY" and not brands.allows(conv["brand"], "prepaid"):
        key = "open_COD_NOT_READY_noprepaid"
    hint = "hint_default"
    if "pincode" in remark:
        hint = "hint_pincode"
    elif "house" in remark:
        hint = "hint_house"
    elif "landmark" in remark or "locate" in remark:
        hint = "hint_landmark"
    try:
        body = _say(conv, key, greet=greet, hint=render(hint, conv["language"]))
    except KeyError:
        body = _say(conv, "open_CUSTOMER_NOT_REACHABLE", greet=greet)
    expecting = {"ADDRESS_ISSUE": "address", "CUSTOMER_REFUSED": "want", "COD_NOT_READY": "cod"}.get(reason, "schedule")
    _save(conv, draft_json={"expecting": expecting})
    return f"{body}\n{_say(conv, 'footer_stop')}"


# ---- inbound messages --------------------------------------------------------------------------

async def handle_customer_message(conv_id: str, text: str) -> list[str]:
    async with _lock(conv_id):
        conv = db.get_conversation(conv_id)
        if conv is None:
            raise KeyError(conv_id)
        text = (text or "").strip()
        db.add_message(conv_id, "in", "customer", text)
        db.update_conversation(conv_id, last_customer_at=clock.iso())
        conv["last_customer_at"] = clock.iso()
        db.add_event(conv["awb"], "MESSAGE_RECEIVED", {"chars": len(text)}, conv_id)
        if not text:
            return []
        if conv["state"] == "opted_out":
            db.add_event(conv["awb"], "IGNORED_AFTER_OPT_OUT", {}, conv_id)
            return []
        try:
            if nlu.is_opt_out(text):
                # STOP is honoured in every state and mode, before anything else, without a model call.
                replies = await _opt_out(conv)
            elif conv["mode"] == "human":
                _save(conv, needs_ops=1)
                return []
            else:
                replies = await _respond(conv, text)
        except Exception:
            log.exception("agent failure on %s", conv_id)
            db.add_event(conv["awb"], "AGENT_ERROR", {}, conv_id)
            _save(conv, state="handed_off", needs_ops=1, handoff_reason="agent_error")
            replies = [_say(conv, "handoff")]
        out = []
        for r in replies:
            if r:
                _send(conv, r)
                out.append(r)
        return out


async def _respond(conv: dict, text: str) -> list[str]:
    draft = db.loads(conv.get("draft_json")) or {}
    expecting = "confirm" if conv["state"] == "awaiting_confirmation" else draft.get("expecting")
    u = await nlu.understand(text, expecting=expecting, reason_code=conv["reason_code"],
                             last_agent_message=_last_agent_text(conv["id"]), customer_name=conv.get("customer_name"),
                             redact=_address_strings(conv))
    it = u.interp
    if u.used_llm:
        db.execute("UPDATE conversations SET llm_calls=llm_calls+1, llm_cost_usd=llm_cost_usd+? WHERE id=?", (u.llm_cost_usd, conv["id"]))
    db.add_event(conv["awb"], "UNDERSTOOD", {"intents": sorted(it.intents), "source": it.source, "language": it.language,
                                             "fields": _safe_fields(it)}, conv["id"])
    if it.language and it.language != conv["language"]:
        _save(conv, language=brands.language_for(conv["brand"], it.language))

    # 1. STOP always wins.
    if "opt_out" in it.intents:
        return await _opt_out(conv)
    # 2. Abuse: end politely, no write-back.
    if "abusive" in it.intents:
        _save(conv, state="closed", outcome="closed_abusive", pending_json=None)
        db.add_event(conv["awb"], "CONVERSATION_CLOSED", {"reason": "abusive"}, conv["id"])
        return [_say(conv, "abuse_close")]

    state = conv["state"]
    actionable = it.has_schedule or it.has_address or bool(it.intents & {"prepaid", "refuse", "wants_delivery"})
    if state == "completed":
        if actionable:
            _save(conv, needs_ops=1, handoff_reason="change_after_completion")
            db.add_event(conv["awb"], "HANDED_TO_OPS", {"reason": "customer asked for a change after write-back"}, conv["id"])
            return [_say(conv, "already_done")]
        if "discount" in it.intents:
            return [_no_promise(conv)]
        return [_say(conv, "thanks_reply")]
    if state in ("closed", "handed_off"):
        if not actionable and state == "closed":
            _save(conv, needs_ops=1)
            return []
        _save(conv, state="collecting", needs_ops=0 if state == "handed_off" else conv["needs_ops"])
        db.add_event(conv["awb"], "CONVERSATION_RESUMED", {}, conv["id"])

    out: list[str] = []
    if "discount" in it.intents:
        out.append(_no_promise(conv))
        if not actionable:
            return out

    pending = db.loads(conv.get("pending_json"))
    if conv["state"] == "awaiting_confirmation" and pending:
        new_info = it.has_schedule or it.has_address or ("prepaid" in it.intents and pending["action"] != "prepaid") \
            or ("refuse" in it.intents and pending["action"] != "rto")
        if "yes" in it.intents and not new_info:
            return out + await _execute(conv, pending)
        if "wants_delivery" in it.intents and pending["action"] == "rto" and not new_info:
            _save(conv, state="collecting", pending_json=None, draft_json={"kind": "reattempt", "expecting": "schedule"})
            return out + [_say(conv, "ask_day_slot")]
        if "no" in it.intents and not new_info:
            _save(conv, state="collecting", pending_json=None,
                  draft_json={**draft, "expecting": "address" if pending["action"] == "address_update" else "schedule"})
            return out + [_say(conv, "ask_change")]
        if not new_info:
            return out + [_say(conv, "redirect", question=_say(conv, "reconfirm"))] if it.intents & {"off_topic", "unclear"} \
                else out + [_say(conv, "reconfirm")]
        # new details: fall through and rebuild the pending action from the updated draft
        _save(conv, state="collecting", pending_json=None)

    if "refuse" in it.intents and not (it.has_schedule or it.has_address or "prepaid" in it.intents):
        return out + _propose(conv, "rto", {"reason": "Customer declined delivery via chat"}, "confirm_rto")
    if "prepaid" in it.intents and not it.has_address:
        if not brands.allows(conv["brand"], "prepaid") or str(conv.get("payment_mode") or "COD").upper() != "COD":
            _save(conv, draft_json={**draft, "kind": "reattempt", "expecting": "schedule"})
            return out + [_say(conv, "prepaid_unavailable")]
        return out + _propose(conv, "prepaid", {"mode": "prepaid"}, "confirm_prepaid")
    if it.has_address or (draft.get("kind") == "address" and draft.get("expecting") in ("pincode", "landmark", "line1") and (it.pincode or it.landmark or it.line1)):
        return out + await _address_flow(conv, it)
    if it.has_schedule or "wants_delivery" in it.intents:
        return out + _schedule_flow(conv, it)
    if "yes" in it.intents:
        exp = draft.get("expecting")
        if exp in ("want", "schedule") or conv["reason_code"] in ("CUSTOMER_NOT_REACHABLE", "FUTURE_DELIVERY_REQUESTED"):
            return out + _schedule_flow(conv, it)
        if exp == "address":
            return out + [_say(conv, "ask_address_full")]
        if exp == "landmark":  # "yes there is one" -> ask for it again
            return out + [_say(conv, "ask_landmark")]
    if "no" in it.intents:
        if draft.get("expecting") == "want" or conv["reason_code"] == "CUSTOMER_REFUSED":
            return out + _propose(conv, "rto", {"reason": "Customer declined delivery via chat"}, "confirm_rto")
        if draft.get("expecting") == "landmark":
            it.no_landmark = True
            return out + await _address_flow(conv, it)
    if "thanks" in it.intents and not out:
        return [_say(conv, "thanks_reply") + " " + _question(conv)]
    if out:
        return out
    # off-topic or unclear: steer back, hand off after repeated confusion
    n = (conv.get("unclear_count") or 0) + 1
    _save(conv, unclear_count=n)
    if n >= 3:
        return [_handoff(conv, "unclear_after_3_tries")]
    return [_say(conv, "redirect", question=_question(conv))]


def _address_strings(conv: dict) -> list[str]:
    """Address fragments known for this conversation; masked before any text goes to the LLM."""
    vals: list[str] = []
    sources = [db.loads(conv.get("address_json")) or {}, db.loads(conv.get("draft_json")) or {},
               (db.loads(conv.get("pending_json")) or {}).get("payload") or {}]
    for src in sources:
        for k in ("line1", "landmark"):
            v = (src.get(k) or "").strip() if isinstance(src, dict) else ""
            if len(v) >= 3:
                vals.append(v)
    return vals


def _safe_fields(it: Interp) -> dict:
    """Timeline-safe summary of what we understood (no raw address text)."""
    d = {}
    for k in ("day_offset", "date", "weekday", "slot"):
        v = getattr(it, k)
        if v is not None:
            d[k] = v
    if it.pincode:
        d["pincode"] = it.pincode
    if it.line1:
        d["line1"] = "provided"
    if it.landmark:
        d["landmark"] = "provided"
    return d


def _no_promise(conv: dict) -> str:
    key = "actions_with_prepaid" if (brands.allows(conv["brand"], "prepaid") and str(conv.get("payment_mode") or "COD").upper() == "COD") else "actions_basic"
    db.add_event(conv["awb"], "PROMISE_DECLINED", {"note": "customer asked for discount/refund"}, conv["id"])
    return _say(conv, "no_promise", actions=render(key, conv["language"], brand=conv.get("brand") or ""))


def _propose(conv: dict, action: str, payload: dict, template: str, **extra) -> list[str]:
    if not brands.allows(conv["brand"], action):
        return [_handoff(conv, f"action_not_allowed:{action}")]
    _save(conv, state="awaiting_confirmation", pending_json={"action": action, "payload": payload})
    db.add_event(conv["awb"], "CONFIRMATION_REQUESTED", {"action": action, "payload": _redact_payload(action, payload)}, conv["id"])
    return [_say(conv, template, **extra)]


def _redact_payload(action: str, payload: dict) -> dict:
    if action == "address_update":
        return {"pincode": payload.get("pincode"), "line1": "provided", "landmark": "provided" if payload.get("landmark") else ""}
    return payload


def _handoff(conv: dict, reason: str) -> str:
    _save(conv, state="handed_off", needs_ops=1, handoff_reason=reason)
    db.add_event(conv["awb"], "HANDED_TO_OPS", {"reason": reason}, conv["id"])
    return _say(conv, "handoff")


# ---- schedule ----------------------------------------------------------------------------------

def _schedule_flow(conv: dict, it: Interp) -> list[str]:
    draft = db.loads(conv.get("draft_json")) or {}
    if draft.get("kind") != "reattempt":
        draft = {"kind": "reattempt"}
    d: date | None = dates.resolve(it.day_offset, it.date, it.weekday) if (it.day_offset is not None or it.date or it.weekday is not None) else None
    replies: list[str] = []
    if it.slot and it.slot != "invalid":
        draft["slot"] = it.slot
    if d is not None:
        err = dates.check(d)
        if err:
            draft.pop("day", None)
            draft["expecting"] = "day"
            _save(conv, state="collecting", draft_json=draft)
            db.add_event(conv["awb"], "SLOT_REJECTED", {"date": d.isoformat(), "reason": err}, conv["id"])
            return [_say(conv, f"bad_day_{err}")]
        draft["day"] = d.isoformat()
    if it.slot == "invalid":
        draft["expecting"] = "slot"
        _save(conv, state="collecting", draft_json=draft)
        return [_say(conv, "bad_slot")]
    day = date.fromisoformat(draft["day"]) if draft.get("day") else None
    slot = draft.get("slot")
    if day and slot and dates.slot_passed(day, slot):
        draft.pop("slot", None)
        draft["expecting"] = "schedule"
        _save(conv, state="collecting", draft_json=draft)
        db.add_event(conv["awb"], "SLOT_REJECTED", {"date": day.isoformat(), "slot": slot, "reason": "SLOT_PASSED"}, conv["id"])
        return [_say(conv, "slot_passed", slot=dates.slot_name(slot, conv["language"]))]
    if day and slot:
        _save(conv, draft_json=draft)
        payload = {"date": day.isoformat(), "slot": slot, "note": f"Customer confirmed via chat ({conv['language']})"}
        return replies + _propose(conv, "reattempt", payload, "confirm_reattempt",
                                  when=dates.fmt(day, conv["language"]), slot=dates.slot_name(slot, conv["language"]))
    if day:
        draft["expecting"] = "slot"
        _save(conv, state="collecting", draft_json=draft)
        return [_say(conv, "ask_slot", when=dates.fmt(day, conv["language"]))]
    if slot:
        draft["expecting"] = "day"
        _save(conv, state="collecting", draft_json=draft)
        return [_say(conv, "ask_day", slot=dates.slot_name(slot, conv["language"]))]
    draft["expecting"] = "schedule"
    _save(conv, state="collecting", draft_json=draft)
    return [_say(conv, "ask_day_slot")]


# ---- address -----------------------------------------------------------------------------------

async def _address_flow(conv: dict, it: Interp) -> list[str]:
    draft = db.loads(conv.get("draft_json")) or {}
    if draft.get("kind") != "address":
        draft = {"kind": "address", "pin_failures": 0}
    for f in ("line1", "landmark", "city"):
        v = getattr(it, f)
        if v:
            draft[f] = v
    if it.no_landmark:
        draft["no_landmark"] = True
    if it.pin_correction and not draft.get("line1"):
        on_file = db.loads(conv.get("address_json")) or {}
        if on_file.get("line1"):
            draft["line1"] = on_file["line1"]
            if on_file.get("landmark") and not draft.get("landmark"):
                draft["landmark"] = on_file["landmark"]
    if it.pincode:
        draft["pincode"] = it.pincode
        draft.pop("pincode_ok", None)

    pin = draft.get("pincode")
    if pin and not draft.get("pincode_ok"):
        verdict = await _check_pincode(conv, pin)
        if verdict != "ok":
            draft.pop("pincode", None)
            draft["pin_failures"] = draft.get("pin_failures", 0) + 1
            draft["expecting"] = "pincode"
            _save(conv, state="collecting", draft_json=draft)
            if draft["pin_failures"] >= 3:
                return [_handoff(conv, "pincode_not_serviceable")]
            return [_say(conv, "bad_pincode" if verdict == "invalid" else "unserviceable_pincode", pincode=pin)]
        draft["pincode_ok"] = True

    if not draft.get("line1"):
        draft["expecting"] = "line1" if (draft.get("pincode") or draft.get("landmark")) else "address"
        _save(conv, state="collecting", draft_json=draft)
        return [_say(conv, "ask_line1" if draft["expecting"] == "line1" else "ask_address_full")]
    if not draft.get("pincode"):
        draft["expecting"] = "pincode"
        _save(conv, state="collecting", draft_json=draft)
        return [_say(conv, "ask_pincode")]
    if not draft.get("landmark") and not draft.get("no_landmark") and not draft.get("landmark_asked"):
        draft["landmark_asked"] = True
        draft["expecting"] = "landmark"
        _save(conv, state="collecting", draft_json=draft)
        return [_say(conv, "ask_landmark")]

    city = draft.get("city") or conv.get("city") or ""
    payload = {"line1": draft["line1"], "landmark": draft.get("landmark") or "", "city": city, "pincode": draft["pincode"]}
    _save(conv, draft_json=draft)
    lang = conv["language"]
    fmt_key = "addr_fmt" if payload["landmark"] else "addr_fmt_nolm"
    address_text = render(fmt_key, lang, **payload)
    return _propose(conv, "address_update", payload, "confirm_address", address=address_text)


async def _check_pincode(conv: dict, pin: str) -> str:
    """'ok' | 'invalid' | 'unserviceable'. Format is checked locally; serviceability via the TMS."""
    if not PIN_RE.fullmatch(pin):
        db.add_event(conv["awb"], "PINCODE_REJECTED", {"pincode": pin, "reason": "format"}, conv["id"])
        return "invalid"
    try:
        res = await _tms_for(conv).check_pincode(pin)
    except TMSError as e:
        db.add_event(conv["awb"], "PINCODE_CHECK_SKIPPED", {"pincode": pin, "error": e.code}, conv["id"])
        return "ok"  # the TMS will still validate on write; don't block the customer on a flaky read
    if not res.get("valid", True):
        db.add_event(conv["awb"], "PINCODE_REJECTED", {"pincode": pin, "reason": "invalid"}, conv["id"])
        return "invalid"
    if not res.get("serviceable", True):
        db.add_event(conv["awb"], "PINCODE_REJECTED", {"pincode": pin, "reason": "not_serviceable"}, conv["id"])
        return "unserviceable"
    db.add_event(conv["awb"], "PINCODE_VERIFIED", {"pincode": pin}, conv["id"])
    return "ok"


# ---- write-back --------------------------------------------------------------------------------

async def _execute(conv: dict, pending: dict, by: str = "agent") -> list[str]:
    action, payload = pending["action"], pending["payload"]
    lang = conv["language"]
    if action == "reattempt":
        d = date.fromisoformat(payload["date"])
        err = dates.check(d) or ("SLOT_PASSED" if dates.slot_passed(d, payload["slot"]) else None)
        if err == "SLOT_PASSED":
            _save(conv, state="collecting", pending_json=None, draft_json={"kind": "reattempt", "day": payload["date"], "expecting": "slot"})
            return [_say(conv, "slot_passed", slot=dates.slot_name(payload["slot"], lang))]
        if err:  # e.g. the date rolled past midnight while we waited
            draft = {"kind": "reattempt", "slot": payload["slot"], "expecting": "day"}
            _save(conv, state="collecting", pending_json=None, draft_json=draft)
            return [_say(conv, f"bad_day_{err}")]
        key = writeback.idem_key(conv["ndr_id"], action, {k: v for k, v in payload.items() if k != "note"})
        # A different re-attempt may be parked (TMS was down). It may already have landed with its response lost,
        # so it is never simply dropped: read the shipment to settle it before booking anything else.
        for w in writeback.unresolved_for_ndr(conv["ndr_id"], "reattempt"):
            if w["idem_key"] == key:
                continue
            # an in-flight write from another conversation may still be on the wire: don't race it
            other_live = w["status"] == "in_flight" and w["conversation_id"] != conv["id"]
            verdict = "unknown" if other_live else await writeback.settle(w, _tms_for(conv), conv["id"])
            if verdict == "unknown":
                _save(conv, pending_json=None)
                return [_handoff(conv, "earlier_reattempt_unresolved")]
        prior = [w for w in writeback.succeeded_for_ndr(conv["ndr_id"], "reattempt") if w["idem_key"] != key]
        if prior:  # never double-book: a different re-attempt already exists for this NDR
            _save(conv, pending_json=None)
            return [_handoff(conv, "reattempt_already_booked")]
    res = await writeback.execute(conversation_id=conv["id"], ndr_id=conv["ndr_id"], awb=conv["awb"], action=action,
                                  payload=payload, tms=_tms_for(conv))
    if res.ok:
        return [_complete(conv, action, payload, res.response or {}, by)]
    if res.error_code in ("NOT_SERVICEABLE", "BAD_PINCODE"):
        draft = db.loads(conv.get("draft_json")) or {}
        draft.pop("pincode", None)
        draft.pop("pincode_ok", None)
        draft["expecting"] = "pincode"
        _save(conv, state="collecting", pending_json=None, draft_json=draft)
        return [_say(conv, "unserviceable_pincode", pincode=payload.get("pincode", ""))]
    if res.error_code in ("BAD_DATE", "SUNDAY"):
        _save(conv, state="collecting", pending_json=None, draft_json={"kind": "reattempt", "slot": payload.get("slot"), "expecting": "day"})
        return [_say(conv, "bad_day_TOO_FAR")]
    if res.error_code == "OPTED_OUT":
        _save(conv, state="opted_out", outcome="opted_out", pending_json=None)
        return []
    if res.deferred:
        _save(conv, state="handed_off", needs_ops=1, handoff_reason="writeback_pending")
        db.add_event(conv["awb"], "HANDED_TO_OPS", {"reason": "TMS unavailable; write-back queued for retry"}, conv["id"])
        return [_say(conv, "writeback_failed")]
    return [_handoff(conv, f"writeback_rejected:{res.error_code}")]


def _complete(conv: dict, action: str, payload: dict, resp: dict, by: str) -> str:
    """Record the outcome and return the customer message. An opted-out conversation stays opted out:
    the outcome is recorded, but callers must not send the returned text (check conv['state'])."""
    state = "opted_out" if conv["state"] == "opted_out" else "completed"
    _save(conv, state=state, outcome=action, outcome_json=payload, pending_json=None, resolved_at=clock.iso(), needs_ops=0)
    db.add_event(conv["awb"], "OUTCOME_RECORDED", {"outcome": action, "by": by}, conv["id"])
    lang = conv["language"]
    if action == "reattempt":
        d = date.fromisoformat(payload["date"])
        msg = _say(conv, "done_reattempt", when=dates.fmt(d, lang), slot=dates.slot_name(payload["slot"], lang))
        if str(resp.get("payment_mode") or conv.get("payment_mode") or "").upper() == "COD" and conv.get("cod_amount"):
            msg += " " + _say(conv, "cod_line")
        return msg
    if action == "address_update":
        return _say(conv, "done_address")
    if action == "prepaid":
        link = resp.get("payment_link") or ""
        _save(conv, payment_mode=resp.get("payment_mode") or "PREPAID_PENDING")
        return _say(conv, "done_prepaid", link=link)
    if action == "rto":
        return _say(conv, "done_rto")
    return _say(conv, "thanks_reply")


async def _opt_out(conv: dict) -> list[str]:
    db.execute("INSERT OR IGNORE INTO opt_outs(tms_key_ref, phone_hash, awb, created_at) VALUES (?,?,?,?)",
               (conv["tms_key_ref"], conv["phone_hash"], conv["awb"], clock.iso()))
    _save(conv, state="opted_out", outcome="opted_out", pending_json=None, resolved_at=clock.iso())
    db.add_event(conv["awb"], "OPTED_OUT", {}, conv["id"])
    res = await writeback.execute(conversation_id=conv["id"], ndr_id=conv["ndr_id"], awb=conv["awb"], action="opt_out",
                                  payload={}, tms=_tms_for(conv))
    if not res.ok:
        _save(conv, needs_ops=1, handoff_reason="opt_out_writeback_pending")
    return [_say(conv, "optout_confirm")]


# ---- background tick: reminders, hand-offs, write-back retries ----------------------------------

def _send_reminder(conv: dict) -> None:
    """Exactly one reminder per conversation."""
    if conv.get("reminder_sent_at"):
        return
    _send(conv, _say(conv, "reminder", question=_question(conv)), meta={"kind": "reminder"})
    _save(conv, reminder_sent_at=clock.iso())
    db.add_event(conv["awb"], "REMINDER_SENT", {}, conv["id"])


def _handoff_no_reply(conv: dict) -> None:
    _save(conv, state="handed_off", needs_ops=1, handoff_reason="no_reply")
    db.add_event(conv["awb"], "HANDED_TO_OPS", {"reason": "no reply after one reminder"}, conv["id"])


async def force_silence_step(conv_id: str) -> None:
    """Simulate the customer staying silent for one timer period (eval/demo helper)."""
    async with _lock(conv_id):
        conv = db.get_conversation(conv_id)
        if conv["state"] not in ACTIVE_STATES or conv["mode"] != "agent":
            return
        if not conv["reminder_sent_at"]:
            _send_reminder(conv)
        else:
            _handoff_no_reply(conv)


async def tick() -> dict:
    stats = {"reminders": 0, "handoffs": 0, "retried": 0}
    now = clock.now()
    for conv in db.query(f"SELECT * FROM conversations WHERE mode='agent' AND state IN ({','.join('?' * len(ACTIVE_STATES))})", ACTIVE_STATES):
        last_agent = clock.parse_iso(conv["last_agent_at"])
        last_cust = clock.parse_iso(conv["last_customer_at"])
        if last_agent is None or (last_cust and last_cust >= last_agent):
            continue
        if not conv["reminder_sent_at"]:
            if now - last_agent >= timedelta(seconds=settings.reminder_after_s):
                async with _lock(conv["id"]):
                    _send_reminder(conv)
                stats["reminders"] += 1
        else:
            sent = clock.parse_iso(conv["reminder_sent_at"])
            if sent and now - sent >= timedelta(seconds=settings.handoff_after_reminder_s) and (not last_cust or last_cust < sent):
                async with _lock(conv["id"]):
                    _handoff_no_reply(conv)
                stats["handoffs"] += 1
    stale = clock.iso(now - timedelta(minutes=5))
    for candidate in writeback.pending_retries():
        if candidate["status"] == "in_flight" and candidate["updated_at"] > stale:
            continue
        async with _lock(candidate["conversation_id"]):
            # re-read both inside the lock: a customer message may have settled or superseded this write meanwhile
            wb = db.query_one("SELECT * FROM writebacks WHERE id=?", (candidate["id"],))
            conv = db.get_conversation(candidate["conversation_id"])
            if not wb or not conv or wb["status"] not in ("retry_pending", "in_flight"):
                continue
            res = await writeback.execute(conversation_id=conv["id"], ndr_id=wb["ndr_id"], awb=wb["awb"], action=wb["action"],
                                          payload=db.loads(wb["payload_json"]), tms=_tms_for(conv))
            stats["retried"] += 1
            if res.ok and wb["action"] != "opt_out" and conv["state"] != "completed":
                msg = _complete(conv, wb["action"], db.loads(wb["payload_json"]), res.response or {}, "retry")
                if conv["mode"] == "agent" and conv["state"] == "completed":
                    _send(conv, msg)
    from . import voice  # imported here: voice builds on this module

    stats.update(await voice.tick())
    return stats


# ---- ops desk ----------------------------------------------------------------------------------

async def takeover(conv_id: str, agent_name: str = "ops") -> None:
    async with _lock(conv_id):
        conv = db.get_conversation(conv_id)
        _save(conv, mode="human")
        db.add_event(conv["awb"], "OPS_TAKEOVER", {"by": agent_name}, conv_id)
        if conv["state"] != "opted_out":
            _send(conv, _say(conv, "takeover_notice"), sender="system")


async def release(conv_id: str, agent_name: str = "ops") -> None:
    async with _lock(conv_id):
        conv = db.get_conversation(conv_id)
        _save(conv, mode="agent", needs_ops=0)
        db.add_event(conv["awb"], "OPS_RELEASED", {"by": agent_name}, conv_id)


async def ops_send(conv_id: str, text: str, agent_name: str = "ops") -> dict:
    from .safety import promise_violations

    async with _lock(conv_id):
        conv = db.get_conversation(conv_id)
        if conv["state"] == "opted_out":
            raise PermissionError("customer opted out; messaging is blocked")
        if conv["mode"] != "human":
            _save(conv, mode="human")
            db.add_event(conv["awb"], "OPS_TAKEOVER", {"by": agent_name, "implicit": True}, conv_id)
        warnings = promise_violations(text)
        _send(conv, text, sender="ops", meta={"by": agent_name, "warnings": warnings} if warnings else {"by": agent_name})
        db.add_event(conv["awb"], "OPS_MESSAGE", {"by": agent_name, "promise_warnings": warnings}, conv_id)
        return {"warnings": warnings}


async def ops_action(conv_id: str, action: str, payload: dict, agent_name: str = "ops") -> dict:
    async with _lock(conv_id):
        conv = db.get_conversation(conv_id)
        if action == "reattempt":
            d = date.fromisoformat(payload["date"])
            err = dates.check(d)
            if err:
                raise ValueError(f"date not bookable: {err}")
            payload = {"date": payload["date"], "slot": payload["slot"], "note": f"Scheduled by ops ({agent_name})"}
        elif action == "address_update":
            payload = {"line1": payload["line1"], "landmark": payload.get("landmark", ""), "city": payload.get("city") or conv["city"], "pincode": payload["pincode"]}
        elif action == "rto":
            payload = {"reason": payload.get("reason") or f"Marked by ops ({agent_name})"}
        elif action == "prepaid":
            payload = {"mode": "prepaid"}
        else:
            raise ValueError("unknown action")
        db.add_event(conv["awb"], "OPS_ACTION", {"by": agent_name, "action": action}, conv_id)
        res = await writeback.execute(conversation_id=conv_id, ndr_id=conv["ndr_id"], awb=conv["awb"], action=action, payload=payload, tms=_tms_for(conv))
        if res.ok:
            msg = _complete(conv, action, payload, res.response or {}, f"ops:{agent_name}")
            if conv["state"] == "completed":  # never message a customer who opted out
                _send(conv, msg, sender="ops", meta={"by": agent_name})
            return {"ok": True, "response": res.response}
        return {"ok": False, "error": res.error_code, "deferred": res.deferred}


# ---- metrics -----------------------------------------------------------------------------------

def metrics() -> dict:
    convs = db.query("SELECT * FROM conversations")
    contacted = [c for c in convs if c["last_agent_at"]]
    answered_call = {r["conversation_id"] for r in db.query("SELECT DISTINCT conversation_id FROM calls WHERE answered_at IS NOT NULL")}
    replied = [c for c in contacted if c["last_customer_at"] or c["id"] in answered_call]  # in chat, or by answering a call
    resolved = [c for c in convs if c["outcome"] in (*RESCUE_OUTCOMES, "rto")]
    rescued = [c for c in convs if c["outcome"] in RESCUE_OUTCOMES]
    ttr, ttr_attempt = [], []
    for c in resolved:
        a, b = clock.parse_iso(c["created_at"]), clock.parse_iso(c["resolved_at"])
        if a and b:
            ttr.append((b - a).total_seconds() / 60)
        f = clock.parse_iso(c.get("attempted_at"))
        if f and b and b >= f:
            ttr_attempt.append((b - f).total_seconds() / 60)
    cost_usd = sum(c["llm_cost_usd"] or 0 for c in convs)
    cost_inr = cost_usd * settings.usd_inr
    by = lambda field: _group(convs, field)
    return {
        "total": len(convs),
        "contacted": len(contacted),
        "replied": len(replied),
        "reply_rate": _pct(len(replied), len(contacted)),
        "resolved": len(resolved),
        "rescued": len(rescued),
        "rescued_pct": _pct(len(rescued), len(contacted)),
        "rto_confirmed": sum(1 for c in convs if c["outcome"] == "rto"),
        "opted_out": sum(1 for c in convs if c["state"] == "opted_out"),
        "closed_abusive": sum(1 for c in convs if c["outcome"] == "closed_abusive"),
        "needs_ops": sum(1 for c in convs if c["needs_ops"]),
        "human_mode": sum(1 for c in convs if c["mode"] == "human"),
        "median_minutes_to_resolve": round(median(ttr), 1) if ttr else None,  # first message -> TMS write
        "median_minutes_from_failed_attempt": round(median(ttr_attempt), 1) if ttr_attempt else None,  # courier NDR -> TMS write
        "outcomes": _count(convs, "outcome"),
        "states": _count(convs, "state"),
        "by_reason": by("reason_code"),
        "by_language": by("language"),
        "by_brand": by("brand"),
        "voice": _voice_metrics(),
        "llm_calls": sum(c["llm_calls"] or 0 for c in convs),
        "llm_cost_inr": round(cost_inr, 2),
        "cost_per_rescued_inr": round(cost_inr / len(rescued), 2) if rescued else None,
    }


def _voice_metrics() -> dict:
    calls = db.query("SELECT status, outcome, answered_at FROM calls")
    return {
        "placed": len(calls),
        "answered": sum(1 for c in calls if c["answered_at"]),
        "missed": sum(1 for c in calls if c["status"] == "missed"),
        "rescued": sum(1 for c in calls if c["outcome"] in RESCUE_OUTCOMES),
        "rto": sum(1 for c in calls if c["outcome"] == "rto"),
    }


def _pct(a: int, b: int) -> float | None:
    return round(100.0 * a / b, 1) if b else None


def _count(rows: list[dict], field: str) -> dict:
    out: dict = {}
    for r in rows:
        k = r[field] or "none"
        out[k] = out.get(k, 0) + 1
    return out


def _group(rows: list[dict], field: str) -> dict:
    out: dict = {}
    for r in rows:
        g = out.setdefault(r[field] or "unknown", {"contacted": 0, "rescued": 0, "rto": 0})
        if r["last_agent_at"]:
            g["contacted"] += 1
        if r["outcome"] in RESCUE_OUTCOMES:
            g["rescued"] += 1
        if r["outcome"] == "rto":
            g["rto"] += 1
    return out
