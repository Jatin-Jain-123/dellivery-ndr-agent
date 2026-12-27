"""Coverage for the audit fixes beyond the exact phrasings in test_audit_regressions.py:
the same patterns in all four languages, plus opt-out scope, ops auth, log redaction and LLM privacy."""
import logging
from datetime import datetime, timezone

import pytest

from app import clock, db, nlu, nlu_llm
from app.config import settings
from app.nlu_rules import interpret, is_opt_out
from app.pii import Masker
from tests.test_flows import KEY, say, start

MON = "2026-12-28"  # clock is frozen at Monday 09:30 IST


# ---- negated days and corrections -----------------------------------------------------------------
@pytest.mark.parametrize("text,offset,weekday,slot", [
    ("kal nahi, parso shaam ko aana", 2, None, "evening"),
    ("कल नहीं, परसों शाम को आइए", 2, None, "evening"),
    ("நாளை வேண்டாம், நாளை மறுநாள் மாலை வாருங்கள்", 2, None, "evening"),
    ("tomorrow I'm busy, come Wednesday morning", None, 2, "morning"),
    ("kal main bahar hoon, budhvaar subah aana", None, 2, "morning"),
    ("can't do tomorrow. day after tomorrow afternoon works", 2, None, "afternoon"),
    ("Tomorrow evening... actually make it Wednesday evening", None, 2, "evening"),
    ("kal aaya tha koi nahi tha, aaj shaam aa jao", 0, None, "evening"),
])
def test_negated_and_corrected_days(text, offset, weekday, slot):
    it = interpret(text, "schedule")
    assert (it.day_offset, it.weekday, it.slot) == (offset, weekday, slot)


@pytest.mark.parametrize("text", ["raat 9 baje", "aaj raat 10 baje aana", "10 pm please", "रात 10 बजे", "இரவு 9 மணிக்கு வாருங்கள்", "late night is fine"])
def test_night_times_are_invalid(text):
    assert interpret(text, "schedule").slot == "invalid"


@pytest.mark.parametrize("text,slot", [("shaam 6 baje", "evening"), ("subah 10 baje", "morning"), ("3 baje", "afternoon"), ("11 am", "morning")])
def test_daytime_hours(text, slot):
    assert interpret(text, "schedule").slot == slot


def test_sun_lo_is_not_sunday():
    assert interpret("sun lo bhai, kal shaam aana", "schedule").weekday is None


# ---- "I never ordered this" --------------------------------------------------------------------------
@pytest.mark.parametrize("text", [
    "I didn't place this order", "never ordered anything like this", "I have not ordered it", "not my order",
    "maine kuch nahi mangaya", "mera koi order nahi hai", "humara order nahi hai bhai",
    "मैंने कोई ऑर्डर नहीं किया", "मेरा ऑर्डर नहीं है", "नहीं मंगाया मैंने",
    "நான் ஆர்டர் பண்ணல", "என் ஆர்டர் இல்லை", "நான் ஒன்றும் ஆர்டர் செய்யவில்லை",
    "return", "wapas", "वापस", "திருப்பி",
])
def test_not_ordered_is_refusal(text):
    assert "refuse" in interpret(text, "want").intents


@pytest.mark.parametrize("text", ["I did not get my order yet", "my order has not arrived", "order nahi aaya abhi tak"])
def test_missing_order_is_not_a_refusal(text):
    assert "refuse" not in interpret(text, "want").intents


def test_refused_customer_says_yes_then_schedules(client, fake):
    awb, cid = start(client, fake, "CUSTOMER_REFUSED")
    out = say(client, cid, "yes")
    assert out and fake.count(awb, "RTO_CONFIRMED") == 0
    assert db.get_conversation(cid)["state"] == "collecting"


def test_refused_customer_says_return_then_rto(client, fake):
    awb, cid = start(client, fake, "CUSTOMER_REFUSED", language="hinglish")
    say(client, cid, "wapas")
    say(client, cid, "haan")
    assert fake.ships[awb]["status"] == "RTO_CONFIRMED"


# ---- complaints vs abuse -------------------------------------------------------------------------------
@pytest.mark.parametrize("text", [
    "bakwaas service, kal shaam bhej do", "बेकार सर्विस, कल सुबह भेजो", "மோசமான சேவை, நாளை மாலை வாருங்கள்",
    "pathetic courier. deliver day after tomorrow morning",
])
def test_complaint_with_request_is_not_abuse(text):
    it = interpret(text, "schedule")
    assert "abusive" not in it.intents and it.has_schedule


@pytest.mark.parametrize("text", [
    "worst service ever", "You people are useless idiots, stop wasting my time", "madarchod", "तुम लोग हरामी हो",
    "போடா முட்டாள்", "idiots, come tomorrow",
])
def test_abuse(text):
    it = interpret(text, "schedule")
    assert "abusive" in it.intents and "opt_out" not in it.intents


# ---- STOP ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", [
    "STOP", "STOP!!! you idiots", "Stop. Don't message me again", "stop calling me", "no more messages please",
    "aur message mat bhejo", "message mat karo", "मैसेज मत भेजो", "और मैसेज नहीं", "இனி மெசேஜ் அனுப்பாதீர்கள்", "செய்தி அனுப்ப வேண்டாம்",
])
def test_opt_out_variants(text):
    assert is_opt_out(text)


@pytest.mark.parametrize("text", ["stop wasting my time", "திருப்பி அனுப்பாதீர்கள், நாளை வாருங்கள்", "don't stop the delivery", "kal shaam aana"])
def test_not_opt_out(text):
    assert not is_opt_out(text)


def test_stop_during_takeover_by_hindi_text(client, fake):
    awb, cid = start(client, fake)
    client.post(f"/api/ops/conversations/{cid}/takeover", json={"agent": "x"})
    say(client, cid, "मैसेज मत भेजो")
    assert fake.ships[awb]["opted_out"] is True and db.get_conversation(cid)["state"] == "opted_out"


def test_deferred_retry_after_stop_sends_nothing(client, fake):
    awb, cid = start(client, fake)
    say(client, cid, "tomorrow evening")
    fake.fail_rate = 1.0
    say(client, cid, "yes")  # parked
    fake.fail_rate = 0.0
    say(client, cid, "STOP")
    q = "SELECT COUNT(*) AS n FROM messages WHERE conversation_id=? AND direction='out'"
    before = db.query_one(q, (cid,))["n"]
    client.post("/api/ops/tick")
    assert db.query_one(q, (cid,))["n"] == before and db.get_conversation(cid)["state"] == "opted_out"


# ---- confirmations, digits, addresses ---------------------------------------------------------------------
@pytest.mark.parametrize("text,intent", [("👍", "yes"), ("👍🏽", "yes"), ("👌 ok", "yes"), ("✅", "yes"), ("👎", "no")])
def test_emoji_answers(text, intent):
    assert intent in interpret(text, "confirm").intents


@pytest.mark.parametrize("text,pin", [("pincode ६०००२०", "600020"), ("பின்கோடு ௬௦௦௦௨௦", "600020"), ("pin 2260১0", None)])
def test_unicode_digits(text, pin):
    it = interpret(text, "pincode")
    if pin:
        assert it.pincode == pin


@pytest.mark.parametrize("text,line1", [
    ("Flat 12, Lake View Apartments, near temple, 560001. Please come day after tomorrow morning", "Flat 12, Lake View Apartments"),
    ("Ghar no 45, Gandhi Nagar, mandir ke paas, 302001. Kal shaam aa jana", "Ghar no 45, Gandhi Nagar"),
    ("House 7, Lake Road, 600020, come tomorrow evening", "House 7, Lake Road"),
    ("पिनकोड २२६०१० है, मकान 45, गांधी नगर, मंदिर के पास", "मकान 45, गांधी नगर"),
    ("pincode 302001 hai, ghar no 12, Shastri Nagar", "ghar no 12, Shastri Nagar"),
])
def test_schedule_clause_not_in_line1(text, line1):
    assert interpret(text, "address").line1 == line1


@pytest.mark.parametrize("text,pin", [
    ("pin galat hai, sahi pin 110016 hai", "110016"), ("पिनकोड गलत है, सही पिनकोड २२६०१० है", "226010"),
    ("The pin code is incorrect, it should be 560038", "560038"),
])
def test_pincode_only_correction(text, pin):
    it = interpret(text, "address")
    assert it.pincode == pin and it.pin_correction and it.line1 is None


def test_pincode_only_correction_keeps_address_on_file(client, fake):
    awb, cid = start(client, fake, "ADDRESS_ISSUE")
    on_file = fake.ships[awb]["address"]["line1"]
    say(client, cid, "pincode is wrong, it should be 400050")
    assert db.loads(db.get_conversation(cid)["draft_json"])["line1"] == on_file


@pytest.mark.parametrize("text", ["yes", "haan", "ஆம்", "हाँ", "ok thanks"])
def test_yes_is_not_a_landmark(text):
    assert interpret(text, "landmark").landmark is None


# ---- dates ---------------------------------------------------------------------------------------------------
def test_sunday_request_mentions_sunday(client, fake):
    _, cid = start(client, fake)
    out = say(client, cid, "Sunday morning")
    assert "Sunday" in out[0]


def test_same_day_slot_that_has_passed(client, fake):
    clock.freeze(datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc))  # Mon 15:30 IST
    awb, cid = start(client, fake)
    out = say(client, cid, "today morning")
    assert "passed" in out[0] and db.get_conversation(cid)["state"] != "awaiting_confirmation"
    say(client, cid, "evening")
    say(client, cid, "yes")
    assert fake.ships[awb]["next_attempt"] == {"date": MON, "slot": "evening"}


# ---- opt-out scope -------------------------------------------------------------------------------------------
def _second_start(client, fake, phone):
    ndr = fake.add_ndr("CUSTOMER_NOT_REACHABLE", phone=phone)
    return client.post("/api/eval/conversations", json={"awb": ndr["awb"], "tms_api_key": KEY}).json()


def test_phone_scope_blocks_same_customer_in_same_tenant(client, fake):
    settings.opt_out_scope = "phone"
    _, cid = start(client, fake, phone="9000000002")
    say(client, cid, "STOP")
    assert _second_start(client, fake, "9000000002")["messages"] == []


def test_shipment_scope_blocks_only_that_shipment(client, fake):
    settings.opt_out_scope = "shipment"
    awb, cid = start(client, fake, phone="9000000003")
    say(client, cid, "STOP")
    assert say(client, cid, "hello") == []
    assert _second_start(client, fake, "9000000003")["messages"]


def test_tms_opt_out_flag_is_always_honoured(client, fake):
    settings.opt_out_scope = "shipment"
    ndr = fake.add_ndr("CUSTOMER_NOT_REACHABLE")
    fake.ships[ndr["awb"]]["opted_out"] = True
    r = client.post("/api/eval/conversations", json={"awb": ndr["awb"], "tms_api_key": KEY}).json()
    assert r["messages"] == []


# ---- ops auth --------------------------------------------------------------------------------------------------
def test_ops_api_fails_closed_without_token(client, fake):
    settings.ops_allow_open = False
    settings.ops_token = ""
    assert client.get("/api/ops/conversations").status_code == 401
    awb, cid = start(client, fake)  # the graders' hooks need no ops token
    assert say(client, cid, "tomorrow evening")


def test_ops_api_requires_matching_header(client, fake):
    settings.ops_allow_open = False
    settings.ops_token = "s3cret"
    assert client.get("/api/ops/metrics").status_code == 401
    assert client.get("/api/ops/metrics", headers={"X-Ops-Token": "wrong"}).status_code == 401
    assert client.get("/api/ops/metrics?token=s3cret").status_code == 401  # never via the URL
    assert client.get("/api/ops/metrics", headers={"X-Ops-Token": "s3cret"}).status_code == 200


# ---- logs ----------------------------------------------------------------------------------------------------------
def test_tracebacks_are_masked():
    from app.main import PIIFilter

    try:
        raise ValueError("customer 9876543210 at pincode 560038")
    except ValueError:
        rec = logging.LogRecord("x", logging.ERROR, __file__, 1, "failed for %s", ("9123456789",), exc_info=True)
        import sys

        rec.exc_info = sys.exc_info()
    PIIFilter().filter(rec)
    assert "9876543210" not in rec.msg and "560038" not in rec.msg and "9123456789" not in rec.msg and rec.exc_info is None


def test_access_log_paths_are_redacted():
    from app.main import redact_path

    assert redact_path("/c/AbCdEf123") == "/c/[TOKEN]"
    assert redact_path("/api/chat/AbCdEf123/messages?after=4") == "/api/chat/[TOKEN]/messages?after=4"
    assert "s3cret" not in redact_path("/api/ops/metrics?token=s3cret")


# ---- what reaches the LLM ------------------------------------------------------------------------------------------
def test_masker_hides_known_address_text():
    m = Masker(names=["Kavya Sharma"], phrases=["Shanti Apartments, Sector 21", "SBI ATM"])
    out = m.mask("Confirm: Flat 302, Shanti Apartments, Sector 21, near SBI ATM, 560038. Kavya")
    assert "Shanti" not in out and "SBI" not in out and "302" not in out and "Kavya" not in out
    assert m.unmask(out).startswith("Confirm: Flat 302, Shanti Apartments")


@pytest.mark.parametrize("text,expecting", [
    ("Flat 302, Shanti Apartments, near SBI ATM", "address"),
    ("Shanti Apartments", "line1"),
    ("near the Hanuman temple", "landmark"),
    ("मंदिर के पास वाली गली", None),
])
def test_address_messages_never_reach_the_llm(monkeypatch, text, expecting):
    import asyncio

    async def boom(*a, **k):
        raise AssertionError("address text was sent to the LLM")

    monkeypatch.setattr(nlu_llm, "enabled", lambda: True)
    monkeypatch.setattr(nlu_llm, "interpret", boom)
    u = asyncio.run(nlu.understand(text, expecting=expecting, reason_code="ADDRESS_ISSUE", last_agent_message=None, customer_name=None))
    assert not u.used_llm


def test_llm_merge_keeps_request_with_complaint():
    from app.nlu_rules import Interp

    rules = interpret("worst courier ever, come day after at 6", "schedule")
    llm = Interp(intents={"abusive", "reschedule"}, day_offset=2, slot="evening", source="llm")
    out = nlu.merge(rules, llm)
    assert "abusive" not in out.intents and out.day_offset == 2
