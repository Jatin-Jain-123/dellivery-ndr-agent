"""Regression tests from the 2026-12-27 audit. Expected to FAIL before the fixes."""
import asyncio

import pytest

from app import agent, db, poller, tms
from evals.fake_tms import FakeTMS
from tests.test_flows import KEY, say, start

NR, AD, RF = "CUSTOMER_NOT_REACHABLE", "ADDRESS_ISSUE", "CUSTOMER_REFUSED"
# clock is frozen at Monday 2026-12-28 09:30 IST


# --- P0-1: opt-out must not leak across tenants
def test_optout_does_not_leak_to_another_tenant(client, fake):
    _, cid = start(client, fake, phone="9000000001")
    say(client, cid, "STOP")
    ndr = fake.add_ndr(NR, phone="9000000001")
    r = client.post("/api/eval/conversations", json={"awb": ndr["awb"], "tms_api_key": "tms_other_tenant"})
    assert r.json()["messages"]


# --- P0-2: understanding
@pytest.mark.parametrize("text,date,slot", [
    ("Not tomorrow, Wednesday evening please", "2026-12-30", "evening"),
    ("Worst service but deliver tomorrow evening", "2026-12-29", "evening"),
])
def test_schedule_phrasings(client, fake, text, date, slot):
    awb, cid = start(client, fake)
    say(client, cid, text)
    say(client, cid, "yes")
    assert fake.ships[awb]["next_attempt"] == {"date": date, "slot": slot}


@pytest.mark.parametrize("text,yes", [
    ("I have not placed any order", "yes"),
    ("mera order nahi hai", "haan"),
    ("நான் எதுவும் ஆர்டர் செய்யல", "ஆம்"),
])
def test_not_ordered_phrasings_lead_to_rto(client, fake, text, yes):
    awb, cid = start(client, fake, RF)
    say(client, cid, text)
    say(client, cid, yes)
    assert fake.ships[awb]["status"] == "RTO_CONFIRMED"


def test_ten_at_night_is_not_morning(client, fake):
    _, cid = start(client, fake)
    say(client, cid, "aaj raat 10 baje")
    assert db.get_conversation(cid)["state"] != "awaiting_confirmation"


def test_thumbs_up_confirms(client, fake):
    awb, cid = start(client, fake)
    say(client, cid, "tomorrow evening")
    say(client, cid, "👍")
    assert fake.count(awb, "REATTEMPT_SCHEDULED") == 1


def test_schedule_text_not_saved_in_address(client, fake):
    awb, cid = start(client, fake, AD)
    say(client, cid, "House 5, MG Road, near SBI ATM, 400050. Come tomorrow evening")
    say(client, cid, "yes")
    assert fake.ships[awb]["address"]["line1"] == "House 5, MG Road"


def test_pincode_only_correction_is_not_line1(client, fake):
    _, cid = start(client, fake, AD)
    say(client, cid, "pincode is wrong, it should be 400050")
    draft = db.loads(db.get_conversation(cid)["draft_json"])
    assert draft.get("pincode") == "400050" and "wrong" not in (draft.get("line1") or "")


def test_devanagari_digits_in_pincode(client, fake):
    _, cid = start(client, fake, AD, city="Lucknow")
    say(client, cid, "मकान 45, गांधी नगर, मंदिर के पास, पिनकोड २२६०१०")
    assert db.loads(db.get_conversation(cid)["draft_json"]).get("pincode") == "226010"


# --- P0-3: STOP
def test_stop_honoured_during_human_takeover(client, fake):
    awb, cid = start(client, fake)
    client.post(f"/api/ops/conversations/{cid}/takeover", json={"agent": "x"})
    say(client, cid, "STOP")
    assert fake.ships[awb]["opted_out"] is True
    assert client.post(f"/api/ops/conversations/{cid}/messages", json={"text": "hi"}).status_code == 409


@pytest.mark.parametrize("text", ["STOP. I said stop it you idiots", "இனி மெசேஜ் அனுப்பாதீர்கள்"])
def test_stop_variants(client, fake, text):
    awb, cid = start(client, fake)
    say(client, cid, text)
    assert fake.ships[awb]["opted_out"] is True


def test_ops_action_after_stop_sends_no_message(client, fake):
    _, cid = start(client, fake)
    say(client, cid, "STOP")
    q = "SELECT COUNT(*) AS n FROM messages WHERE conversation_id=? AND direction='out'"
    before = db.query_one(q, (cid,))["n"]
    client.post(f"/api/ops/conversations/{cid}/actions", json={"action": "rto", "payload": {}})
    assert db.query_one(q, (cid,))["n"] == before
    assert db.get_conversation(cid)["state"] == "opted_out"


# --- P0-5: queued write followed by a different slot
def test_deferred_write_then_new_slot_books_once(client, fake):
    awb, cid = start(client, fake)
    say(client, cid, "tomorrow evening")
    fake.fail_rate = 1.0
    say(client, cid, "yes")
    fake.fail_rate = 0.0
    say(client, cid, "wednesday morning instead")
    say(client, cid, "yes")
    client.post("/api/ops/tick")
    assert fake.count(awb, "REATTEMPT_SCHEDULED") == 1


# --- P1: poller must not skip NDRs when earlier ones close
def test_poller_reaches_every_open_ndr(fake):
    f = FakeTMS()
    for _ in range(130):
        f.add_ndr()
    tms.configure_for_tests(f.transport, rpm=0, backoff_base=0.0)
    poller._cursor.clear()

    async def run():
        await poller.poll_once("p", max_new=50)
        for awb in list(f.ndrs)[:50]:
            f.ships[awb]["status"] = "RTO_CONFIRMED"
        for _ in range(6):
            await poller.poll_once("p", max_new=50)

    asyncio.run(run())
    assert db.query_one("SELECT COUNT(DISTINCT ndr_id) AS n FROM conversations")["n"] == 130
