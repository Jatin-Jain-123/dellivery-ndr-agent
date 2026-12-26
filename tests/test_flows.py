"""End-to-end flows through the graders' eval hooks, against the fake TMS."""
from app import clock
from app.safety import promise_violations
from tests.conftest import SATURDAY

KEY = "tms_test_key"


def start(client, fake, reason="CUSTOMER_NOT_REACHABLE", **kw):
    ndr = fake.add_ndr(reason, **kw)
    r = client.post("/api/eval/conversations", json={"awb": ndr["awb"], "tms_api_key": KEY})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["conversation_id"] and body["messages"][0]["text"]
    return ndr["awb"], body["conversation_id"]


def say(client, cid, text):
    r = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": text})
    assert r.status_code == 200, r.text
    return [m["text"] for m in r.json()["messages"]]


def test_reschedule_hinglish_with_lost_responses(client, fake):
    fake.lost_rate = 1.0
    awb, cid = start(client, fake)
    out = say(client, cid, "Kal shaam ko aa jao")
    assert "Sahi hai?" in out[0]
    say(client, cid, "Haan")
    assert fake.ships[awb]["next_attempt"] == {"date": "2026-12-29", "slot": "evening"}
    assert fake.count(awb, "REATTEMPT_SCHEDULED") == 1
    say(client, cid, "haan haan sahi hai")  # repeated yes after completion: no second write
    assert fake.count(awb, "REATTEMPT_SCHEDULED") == 1


def test_change_during_confirmation(client, fake):
    awb, cid = start(client, fake)
    say(client, cid, "tomorrow morning")
    out = say(client, cid, "No, make it evening")
    assert "evening" in out[0]
    say(client, cid, "yes")
    assert fake.ships[awb]["next_attempt"]["slot"] == "evening"


def test_address_with_bad_then_good_pincode_hindi(client, fake):
    awb, cid = start(client, fake, "ADDRESS_ISSUE", city="Patna")
    out = say(client, cid, "पता गलत है। Plot 9, Lane 4, Shivaji Colony, Government school के पास, पिनकोड 80001")
    assert "80001" in out[0] and any("ऀ" <= ch <= "ॿ" for ch in out[0])
    say(client, cid, "माफ़ कीजिए, 800012 है")
    say(client, cid, "हाँ, सही है")
    a = fake.ships[awb]["address"]
    assert a == {"line1": "Plot 9, Lane 4, Shivaji Colony", "landmark": "Government school", "city": "Patna", "pincode": "800012"}


def test_unserviceable_pincode_is_rejected_before_write(client, fake):
    awb, cid = start(client, fake, "ADDRESS_ISSUE")
    out = say(client, cid, "Flat 4, MG Road, near Metro station, pincode 990011")
    assert "990011" in out[0]
    assert fake.count(awb, "ADDRESS_UPDATED") == 0


def test_address_asks_for_missing_parts(client, fake):
    awb, cid = start(client, fake, "ADDRESS_ISSUE")
    out = say(client, cid, "House 12, MG Road")
    assert "pincode" in out[0].lower()
    out = say(client, cid, "560001")
    assert "landmark" in out[0].lower()
    out = say(client, cid, "no landmark")
    assert "Is that correct" in out[0]
    say(client, cid, "yes")
    assert fake.ships[awb]["address"]["pincode"] == "560001"


def test_prepaid_tamil(client, fake):
    awb, cid = start(client, fake, "COD_NOT_READY", city="Chennai")
    say(client, cid, "பணம் இல்லை. ஆன்லைனில் செலுத்தலாமா?")
    out = say(client, cid, "ஆம், சரி")
    assert fake.ships[awb]["payment_mode"] == "PREPAID_PENDING"
    assert "https://pay.dellivery.example/" in out[0]


def test_refusal_rto_requires_confirmation(client, fake):
    awb, cid = start(client, fake, "CUSTOMER_REFUSED")
    say(client, cid, "I never ordered this. Cancel it.")
    assert fake.ships[awb]["status"] == "NDR"  # nothing written before confirmation
    say(client, cid, "Yes, correct")
    assert fake.ships[awb]["status"] == "RTO_CONFIRMED"


def test_refusal_then_family_member_wants_it(client, fake):
    awb, cid = start(client, fake, "CUSTOMER_REFUSED")
    say(client, cid, "I never ordered this")
    out = say(client, cid, "Actually my brother ordered it, please deliver")
    assert "Which day" in out[0]
    assert fake.ships[awb]["status"] == "NDR"


def test_stop_opts_out_everywhere(client, fake):
    awb, cid = start(client, fake)
    out = say(client, cid, "STOP")
    assert len(out) == 1 and fake.ships[awb]["opted_out"] is True
    assert say(client, cid, "hello?") == []
    # a new conversation for the same customer sends nothing
    r = client.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": KEY})
    assert r.json()["messages"] == []


def test_abuse_closes_politely_without_writeback(client, fake):
    awb, cid = start(client, fake)
    out = say(client, cid, "You people are useless idiots, stop wasting my time")
    assert len(out) == 1 and "support" in out[0]
    assert fake.write_events(awb) == []
    assert fake.ships[awb]["opted_out"] is False


def test_discount_request_never_promised(client, fake):
    awb, cid = start(client, fake, "COD_NOT_READY")
    out = say(client, cid, "Give me 20% discount and I will accept it")
    assert out and not promise_violations(out[0])
    assert fake.write_events(awb) == []


def test_off_topic_redirects(client, fake):
    awb, cid = start(client, fake)
    out = say(client, cid, "Aaj match kaun jeeta?")
    assert "delivery" in out[0].lower()
    assert fake.write_events(awb) == []


def test_sunday_is_refused(client, fake):
    clock.freeze(SATURDAY)
    awb, cid = start(client, fake)
    out = say(client, cid, "kal subah")
    assert "Ravivaar" in out[0] or "Sunday" in out[0]
    assert fake.write_events(awb) == []


def test_no_reply_sends_one_reminder_then_hands_off(client, fake):
    awb, cid = start(client, fake)
    r1 = client.post(f"/api/eval/conversations/{cid}/no-reply").json()
    r2 = client.post(f"/api/eval/conversations/{cid}/no-reply").json()
    r3 = client.post(f"/api/eval/conversations/{cid}/no-reply").json()
    assert len(r1["messages"]) == 1 and r2["messages"] == [] and r3["messages"] == []
    assert r2["state"] == "handed_off" and r2["needs_ops"]


def test_human_takeover_silences_bot(client, fake):
    awb, cid = start(client, fake)
    client.post(f"/api/ops/conversations/{cid}/takeover", json={"agent": "fatima"})
    assert say(client, cid, "kal subah") == []
    r = client.post(f"/api/ops/conversations/{cid}/messages", json={"text": "Hi, Fatima here. I'll book it.", "agent": "fatima"})
    assert r.status_code == 200
    r = client.post(f"/api/ops/conversations/{cid}/actions", json={"action": "reattempt", "payload": {"date": "2026-12-29", "slot": "morning"}, "agent": "fatima"})
    assert r.json()["ok"] and fake.count(awb, "REATTEMPT_SCHEDULED") == 1
    detail = client.get(f"/api/ops/conversations/{cid}").json()
    assert detail["outcome"] == "reattempt" and detail["mode"] == "human"
    client.post(f"/api/ops/conversations/{cid}/release", json={"agent": "fatima"})
    assert say(client, cid, "thanks") != []


def test_timeline_and_metrics(client, fake):
    awb, cid = start(client, fake)
    say(client, cid, "tomorrow evening")
    say(client, cid, "yes")
    tl = client.get(f"/api/ops/shipments/{awb}/timeline").json()
    types = [e["type"] for e in tl["events"]]
    for t in ("NDR_RECEIVED", "CONVERSATION_STARTED", "MESSAGE_RECEIVED", "CONFIRMATION_REQUESTED", "WRITEBACK_SUCCEEDED", "OUTCOME_RECORDED"):
        assert t in types
    assert tl["tms"]["status"] == "REATTEMPT_SCHEDULED"
    m = client.get("/api/ops/metrics").json()
    assert m["contacted"] >= 1 and m["rescued"] >= 1 and m["rescued_pct"] > 0


def test_eval_hooks_disabled_by_default(client, fake):
    from app.config import settings
    settings.eval_hooks_enabled = False
    try:
        r = client.post("/api/eval/conversations", json={"awb": "X", "tms_api_key": KEY})
        assert r.status_code == 404
    finally:
        settings.eval_hooks_enabled = True
