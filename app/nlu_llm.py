"""Claude-based understanding of a customer message.

Only masked text reaches the model: phone numbers, names, URLs, emails and every digit run are
tokenised by `pii.Masker` first and restored locally afterwards. The model returns structured
fields (JSON schema enforced); it never writes the customer-facing reply.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import date, timedelta

from . import clock
from .config import MODEL_PRICES_USD_PER_MTOK, settings
from .nlu_rules import Interp
from .pii import Masker

log = logging.getLogger("nlu.llm")

INTENTS = [
    "reschedule", "wants_delivery", "address", "prepaid", "refuse", "yes", "no", "discount",
    "abusive", "off_topic", "opt_out", "thanks", "unclear",
]

SCHEMA = {
    "type": "object",
    "properties": {
        "language": {"type": "string", "enum": ["en", "hi", "hinglish", "ta", "other"]},
        "intents": {"type": "array", "items": {"type": "string", "enum": INTENTS}},
        "day_offset": {"type": ["integer", "null"]},
        "date": {"type": ["string", "null"]},
        "slot": {"type": ["string", "null"]},
        "address_line1": {"type": ["string", "null"]},
        "landmark": {"type": ["string", "null"]},
        "no_landmark": {"type": "boolean"},
        "pincode": {"type": ["string", "null"]},
        "city": {"type": ["string", "null"]},
    },
    "required": ["language", "intents", "day_offset", "date", "slot", "address_line1", "landmark", "no_landmark", "pincode", "city"],
    "additionalProperties": False,
}

SYSTEM = """You are the language-understanding step of a delivery-rescue chat for Dellivery, an Indian courier.
A cash-on-delivery shipment failed on its first attempt and an automated agent is chatting with the customer
on WhatsApp to fix it. You read ONE new customer message (plus a little context) and return structured JSON.
You never write replies; the agent uses vetted templates.

Customers write English, Hindi in Devanagari ("hi"), Hindi in Roman script ("hinglish") or Tamil ("ta"),
often mixed with English words.

Privacy: numbers, names, phones, links and known address text are replaced with tokens such as <N1>, <NAME1>,
<PHONE1>, <ADDR1>.
Copy tokens exactly into fields (e.g. address_line1 "Flat <N1>, Shanti Apartments"); never invent digits.

Fields
- language: language of the customer's message.
- intents (all that apply):
  reschedule: gives or changes a day and/or time for a new delivery attempt.
  wants_delivery: says they still want the order / want it delivered, with or without a time.
  address: gives or corrects address details (house/flat number, street, landmark, pincode).
  prepaid: wants to pay online / UPI / payment link instead of cash.
  refuse: does not want the order, never ordered it, wants it cancelled or returned.
  yes / no: answers the agent's yes/no confirmation question.
  discount: asks for a discount, refund, cashback, free delivery or any price concession.
  abusive: insults, swearing or harassment aimed at people. A complaint about the service that also asks
    for something ("worst service, deliver tomorrow") is NOT abusive: report the request instead.
  off_topic: unrelated to this delivery (cricket, weather, product recommendations...).
  opt_out: asks to stop receiving messages (e.g. "STOP", "don't message me").
  thanks: only thanks / acknowledgement.
  unclear: none of the above.
- day_offset: days from today for the requested delivery day: today/aaj/आज/இன்று=0, tomorrow/kal/कल/நாளை=1,
  day after tomorrow/parso/परसों/நாளை மறுநாள்=2. Use the calendar in the context for weekday names or dates
  ("Monday" = the next such day). If the customer rejects a day ("not tomorrow"), do not use it.
  Requests like "next week" -> 7. null if no day is given.
- date: YYYY-MM-DD only if an explicit calendar date was given, else null.
- slot: "morning", "afternoon" or "evening"; "invalid" for night or a time outside 9am-8pm; null if none.
  Map clock times: before 12 -> morning, 12-4pm -> afternoon, 4-8pm -> evening.
- address_line1: house/flat/plot number + building + street/area as the customer wrote it, WITHOUT the
  landmark, the city and the pincode. null if not given.
- landmark: just the landmark name ("SBI ATM" for "near SBI ATM" / "SBI ATM ke paas" / "SBI ATM அருகில்").
- no_landmark: true if the customer says there is no landmark.
- pincode: the token or digits the customer gave as the pincode (even if it looks invalid). null if none.
- city: only if the customer names a different city. null otherwise.
Return JSON only."""


def enabled() -> bool:
    return settings.llm_enabled and bool(os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN"))


_client = None


def _get_client():
    global _client
    if _client is None:
        import anthropic

        _client = anthropic.AsyncAnthropic(timeout=settings.llm_timeout_s, max_retries=2)
    return _client


def _calendar() -> str:
    today = clock.today_ist()
    days = [today + timedelta(days=i) for i in range(8)]
    return ", ".join(f"{d.isoformat()} {d.strftime('%A')}" + (" (today)" if i == 0 else "") for i, d in enumerate(days))


def cost_usd(model: str, usage) -> float:
    pin, pout = MODEL_PRICES_USD_PER_MTOK.get(model, MODEL_PRICES_USD_PER_MTOK["claude-opus-5-5"])
    inp = (getattr(usage, "input_tokens", 0) or 0) + (getattr(usage, "cache_creation_input_tokens", 0) or 0) * 1.25
    inp += (getattr(usage, "cache_read_input_tokens", 0) or 0) * 0.1
    out = getattr(usage, "output_tokens", 0) or 0
    return (inp * pin + out * pout) / 1_000_000


# Last failure of the LLM call, surfaced in the ops console (never contains customer text).
last_error: dict | None = None


async def interpret(text: str, *, reason_code: str, expecting: str | None, last_agent_message: str | None,
                    customer_name: str | None, redact: list[str] | None = None) -> tuple[Interp | None, float]:
    """Returns (Interp or None on failure, cost in USD)."""
    global last_error
    masker = Masker(names=[customer_name] if customer_name else [], phrases=redact or [])
    masked_msg = masker.mask(text)
    masked_prev = masker.mask(last_agent_message or "")
    context = {
        "calendar_ist": _calendar(),
        "failure_reason": reason_code,
        "agent_is_waiting_for": expecting or "anything",
        "agent_last_message": masked_prev[-600:],
    }
    user = f"Context:\n{json.dumps(context, ensure_ascii=False)}\n\nCustomer message:\n{masked_msg}"
    kwargs = dict(
        model=settings.llm_model,
        max_tokens=4000,
        system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
        output_config={"effort": settings.llm_effort, "format": {"type": "json_schema", "schema": SCHEMA}},
        messages=[{"role": "user", "content": user}],
    )
    client = _get_client()
    try:
        if settings.llm_model.startswith(("claude-opus-5", "claude-sonnet-5-5", "claude-fable")):
            resp = await client.beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
        else:
            resp = await client.messages.create(**kwargs)
    except Exception as e:  # network, auth, rate limit after SDK retries: fall back to rules
        status = getattr(e, "status_code", None)
        detail = ""
        body = getattr(e, "body", None)
        if isinstance(body, dict):
            err = body.get("error") if isinstance(body.get("error"), dict) else body
            detail = str(err.get("message") or err.get("type") or "")[:200]
        last_error = {"at": clock.iso(), "type": type(e).__name__, "status": status, "message": detail}
        log.warning("llm call failed: %s status=%s %s", type(e).__name__, status, detail)
        return None, 0.0
    last_error = None
    cost = cost_usd(settings.llm_model, resp.usage)
    if resp.stop_reason == "refusal":
        return None, cost
    raw = next((b.text for b in resp.content if getattr(b, "type", "") == "text"), None)
    try:
        data = masker.unmask(json.loads(raw or ""))
    except (json.JSONDecodeError, TypeError):
        return None, cost
    return _to_interp(data), cost


def _to_interp(d: dict) -> Interp:
    it = Interp(source="llm")
    lang = d.get("language")
    it.language = lang if lang in ("en", "hi", "hinglish", "ta") else None
    it.intents = {i for i in (d.get("intents") or []) if i in INTENTS}
    off = d.get("day_offset")
    it.day_offset = off if isinstance(off, int) and 0 <= off <= 30 else None
    ds = d.get("date")
    if isinstance(ds, str):
        try:
            date.fromisoformat(ds)
            it.date = ds
        except ValueError:
            pass
    slot = d.get("slot")
    it.slot = slot if slot in ("morning", "afternoon", "evening", "invalid") else None
    it.line1 = (d.get("address_line1") or "").strip() or None
    it.landmark = (d.get("landmark") or "").strip() or None
    it.no_landmark = bool(d.get("no_landmark"))
    pin = "".join(ch for ch in str(d.get("pincode") or "") if ch.isdigit())
    it.pincode = pin or None
    it.city = (d.get("city") or "").strip() or None
    return it
