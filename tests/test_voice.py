"""Simulated voice call: a keypad IVR that rings the customer's chat page.

It must reuse the chat's guarantees: the same date rules, one idempotent write, the same opt-out,
and no change to the graders' silence sequence (reminder, then hand-off)."""
from datetime import datetime, timedelta, timezone

import pytest

from app import clock, db
from app.config import settings
from tests.conftest import MONDAY
from tests.test_flows import start


def token(cid):
    return db.get_conversation(cid)["token"]


def ring(client, cid):
    r = client.post(f"/api/ops/conversations/{cid}/call", json={"agent": "tester"})
    assert r.status_code == 200, r.text
    return r.json()["call"]


def chat_call(client, cid):
    return client.get(f"/api/chat/{token(cid)}").json()["call"]


def answer(client, cid, call_id):
    r = client.post(f"/api/chat/{token(cid)}/call/answer", json={"call_id": call_id})
    assert r.status_code == 200, r.text
    return r.json()["call"]


def key(client, cid, call_id, digit, status=200):
    r = client.post(f"/api/chat/{token(cid)}/call/key", json={"call_id": call_id, "digit": digit})
    assert r.status_code == status, r.text
    return r.json().get("call") if status == 200 else None


def chat_texts(cid, sender=None):
    rows = db.query("SELECT sender, text FROM messages WHERE conversation_id=? ORDER BY id", (cid,))
    return [m["text"] for m in rows if sender is None or m["sender"] == sender]


@pytest.fixture(autouse=True)
def _voice_on():
    settings.voice_enabled = True
    yield
    settings.voice_enabled = True


def test_reschedule_by_keypad_writes_once(client, fake):
    awb, cid = start(client, fake)
    call = ring(client, cid)
    assert call["status"] == "ringing" and chat_call(client, cid)["id"] == call["id"]
    c = answer(client, cid, call["id"])
    assert "keypad" in c["prompt"] and "Press 1" in c["prompt"] and "Press 8" in c["prompt"]
    assert "Press 3" not in c["prompt"]  # returning the order is only offered when the customer refused it
    c = key(client, cid, call["id"], "1")
    assert c["step"] == "day" and "Tuesday" in c["prompt"]
    c = key(client, cid, call["id"], "2")  # Mon 09:30: 1 = today, 2 = tomorrow
    assert c["step"] == "slot" and "evening" in c["prompt"]
    c = key(client, cid, call["id"], "3")
    assert c["step"] == "confirm" and "Tuesday, 29 Dec" in c["prompt"]
    c = key(client, cid, call["id"], "1")
    assert c["status"] == "completed" and c["outcome"] == "reattempt"
    assert "₹499" in c["prompt"]  # COD: keep cash ready
    assert fake.ships[awb]["next_attempt"] == {"date": "2026-12-29", "slot": "evening"}
    assert fake.count(awb, "REATTEMPT_SCHEDULED") == 1
    conv = db.get_conversation(cid)
    assert conv["state"] == "completed" and conv["outcome"] == "reattempt"
    assert any("evening" in t for t in chat_texts(cid, "agent")[1:])  # written confirmation lands in the chat too
    key(client, cid, call["id"], "1", status=409)  # the call is over: no second write
    assert fake.count(awb, "REATTEMPT_SCHEDULED") == 1


def test_back_and_change_before_confirming(client, fake):
    awb, cid = start(client, fake)
    call = ring(client, cid)
    answer(client, cid, call["id"])
    for d in ("1", "2", "1"):  # Tuesday morning ...
        key(client, cid, call["id"], d)
    c = key(client, cid, call["id"], "2")  # ... no, change it
    assert c["step"] == "day"
    for d in ("3", "2"):
        c = key(client, cid, call["id"], d)
    assert "Wednesday, 30 Dec" in c["prompt"] and "afternoon" in c["prompt"]
    key(client, cid, call["id"], "1")
    assert fake.ships[awb]["next_attempt"] == {"date": "2026-12-30", "slot": "afternoon"}
    assert fake.count(awb, "REATTEMPT_SCHEDULED") == 1


def test_prepaid_by_keypad_sends_link_to_chat(client, fake):
    awb, cid = start(client, fake, "COD_NOT_READY")
    call = ring(client, cid)
    answer(client, cid, call["id"])
    c = key(client, cid, call["id"], "2")
    assert c["step"] == "confirm" and "₹499" in c["prompt"]
    c = key(client, cid, call["id"], "1")
    assert c["outcome"] == "prepaid"
    assert fake.ships[awb]["payment_mode"] == "PREPAID_PENDING"
    assert any("http" in t for t in chat_texts(cid, "agent"))


def test_rto_only_when_refused(client, fake):
    awb, cid = start(client, fake, "CUSTOMER_REFUSED")
    call = ring(client, cid)
    c = answer(client, cid, call["id"])
    assert "Press 3" in c["prompt"]
    key(client, cid, call["id"], "3")
    c = key(client, cid, call["id"], "1")
    assert c["outcome"] == "rto" and fake.ships[awb]["status"] == "RTO_CONFIRMED"


def test_stop_on_keypad_opts_out(client, fake):
    awb, cid = start(client, fake)
    call = ring(client, cid)
    answer(client, cid, call["id"])
    c = key(client, cid, call["id"], "8")
    assert c["outcome"] == "opted_out"
    assert fake.ships[awb]["opted_out"] is True
    assert db.get_conversation(cid)["state"] == "opted_out"
    r = client.post(f"/api/ops/conversations/{cid}/call", json={"agent": "tester"})
    assert r.status_code == 409  # never call again after STOP


def test_invalid_keys_end_the_call_without_writes(client, fake):
    awb, cid = start(client, fake)
    call = ring(client, cid)
    answer(client, cid, call["id"])
    c = key(client, cid, call["id"], "3")  # not offered for this reason
    assert c["prompt"].startswith("Sorry, that's not an option.")
    key(client, cid, call["id"], "7")
    c = key(client, cid, call["id"], "#")
    assert c["status"] == "completed" and c["outcome"] == "too_many_invalid_keys"
    assert [e["event"] for e in fake.ships[awb]["timeline"]] == ["DELIVERY_FAILED"]  # nothing written to the TMS
    assert db.get_conversation(cid)["state"] == "awaiting_reply"  # chat timers carry on


def test_address_option_moves_to_chat(client, fake):
    awb, cid = start(client, fake, "ADDRESS_ISSUE")
    call = ring(client, cid)
    answer(client, cid, call["id"])
    c = key(client, cid, call["id"], "4")
    assert c["outcome"] == "address_to_chat"
    conv = db.get_conversation(cid)
    assert conv["state"] == "collecting" and db.loads(conv["draft_json"])["expecting"] == "address"
    # the customer types it in the chat afterwards, through the normal path
    out = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Flat 12, Shanti Apartments, near Axis Bank, 400050"}).json()
    assert "400050" in out["messages"][0]["text"]


def test_team_option_hands_off(client, fake):
    awb, cid = start(client, fake)
    call = ring(client, cid)
    answer(client, cid, call["id"])
    c = key(client, cid, call["id"], "9")
    assert c["outcome"] == "handed_off"
    conv = db.get_conversation(cid)
    assert conv["state"] == "handed_off" and conv["handoff_reason"] == "customer_asked_on_call"


def test_hindi_call_in_devanagari(client, fake):
    awb, cid = start(client, fake, language="hi")
    assert db.get_conversation(cid)["language"] == "hi"
    call = ring(client, cid)
    c = answer(client, cid, call["id"])
    assert c["speech_lang"] == "hi-IN" and "कीपैड" in c["prompt"] and "1 दबाएँ" in c["prompt"]


def test_late_evening_offers_no_passed_slots(client, fake):
    clock.freeze(MONDAY.replace(hour=14, minute=0))  # Mon 19:30 IST: every slot today has passed
    awb, cid = start(client, fake)
    call = ring(client, cid)
    answer(client, cid, call["id"])
    c = key(client, cid, call["id"], "1")
    assert "today" not in c["prompt"] and "Press 1 for tomorrow" in c["prompt"]


def test_unanswered_call_becomes_missed(client, fake):
    awb, cid = start(client, fake)
    call = ring(client, cid)
    clock.freeze(MONDAY + timedelta(seconds=settings.voice_ring_s + 1))
    assert chat_call(client, cid) is None
    assert any("Missed call" in t for t in chat_texts(cid, "system"))
    r = client.post(f"/api/chat/{token(cid)}/call/answer", json={"call_id": call["id"]})
    assert r.status_code == 409


def test_cannot_call_during_takeover_or_twice(client, fake):
    awb, cid = start(client, fake)
    ring(client, cid)
    assert client.post(f"/api/ops/conversations/{cid}/call", json={"agent": "t"}).status_code == 409  # already ringing
    awb2, cid2 = start(client, fake)
    client.post(f"/api/ops/conversations/{cid2}/takeover", json={"agent": "t"})
    assert client.post(f"/api/ops/conversations/{cid2}/call", json={"agent": "t"}).status_code == 409


def test_automatic_call_between_reminder_and_handoff(client, fake):
    awb, cid = start(client, fake)
    clock.freeze(MONDAY + timedelta(seconds=settings.reminder_after_s + 1))
    assert client.post("/api/ops/tick").json()["reminders"] == 1
    assert client.post("/api/ops/tick").json()["calls_placed"] == 0  # not yet
    t = MONDAY + timedelta(seconds=settings.reminder_after_s + settings.voice_call_after_reminder_s + 2)
    clock.freeze(t)
    assert client.post("/api/ops/tick").json()["calls_placed"] == 1
    assert client.post("/api/ops/tick").json()["calls_placed"] == 0  # one automatic call per conversation
    clock.freeze(t + timedelta(seconds=settings.voice_ring_s + 1))
    assert client.post("/api/ops/tick").json()["calls_missed"] == 1
    clock.freeze(MONDAY + timedelta(seconds=settings.reminder_after_s + settings.handoff_after_reminder_s + 5))
    assert client.post("/api/ops/tick").json()["handoffs"] == 1  # hand-off timing is unchanged
    assert db.get_conversation(cid)["state"] == "handed_off"


def test_no_automatic_call_at_night(client, fake):
    night = datetime(2026, 12, 28, 16, 0, tzinfo=timezone.utc)  # 21:30 IST
    clock.freeze(night)
    awb, cid = start(client, fake)
    clock.freeze(night + timedelta(seconds=settings.reminder_after_s + 1))
    client.post("/api/ops/tick")
    clock.freeze(night + timedelta(seconds=settings.reminder_after_s + settings.voice_call_after_reminder_s + 2))
    assert client.post("/api/ops/tick").json()["calls_placed"] == 0


def test_voice_off_places_no_automatic_calls(client, fake):
    settings.voice_enabled = False
    awb, cid = start(client, fake)
    clock.freeze(MONDAY + timedelta(seconds=settings.reminder_after_s + 1))
    client.post("/api/ops/tick")
    clock.freeze(MONDAY + timedelta(seconds=settings.reminder_after_s + settings.voice_call_after_reminder_s + 2))
    assert client.post("/api/ops/tick").json()["calls_placed"] == 0


def test_silence_hook_sequence_is_unchanged(client, fake):
    """The graders' silence step stays: reminder, then hand-off, with no call in between."""
    awb, cid = start(client, fake)
    client.post(f"/api/eval/conversations/{cid}/no-reply")
    client.post(f"/api/eval/conversations/{cid}/no-reply")
    assert db.get_conversation(cid)["state"] == "handed_off"
    assert db.query("SELECT * FROM calls") == []


def test_metrics_count_calls(client, fake):
    awb, cid = start(client, fake)
    call = ring(client, cid)
    answer(client, cid, call["id"])
    for d in ("1", "2", "3", "1"):
        key(client, cid, call["id"], d)
    m = client.get("/api/ops/metrics").json()
    assert m["voice"] == {"placed": 1, "answered": 1, "missed": 0, "rescued": 1, "rto": 0}
    assert m["replied"] == 1  # answering the call counts as a response
