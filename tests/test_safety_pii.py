from app.nlu_llm import _to_interp
from app.pii import Masker, mask_for_log
from app.safety import promise_violations
from app.templates import T


def test_masker_hides_phone_name_and_every_number():
    m = Masker(names=["Kavya Sharma"])
    masked = m.mask("Kavya here, call 9167021521. Flat 302, Sector 21, pincode 560038")
    assert "9167021521" not in masked and "302" not in masked and "560038" not in masked and "Kavya" not in masked
    restored = m.unmask({"address_line1": masked.split(". ")[1].split(", pincode")[0]})
    assert restored["address_line1"] == "Flat 302, Sector 21"


def test_llm_output_is_unmasked_and_validated():
    m = Masker()
    m.mask("pincode 411021")
    it = _to_interp(m.unmask({"language": "hinglish", "intents": ["address", "bogus"], "day_offset": 99, "date": "nope",
                              "slot": "night", "address_line1": None, "landmark": None, "no_landmark": False,
                              "pincode": "<N1>", "city": None}))
    assert it.pincode == "411021" and it.intents == {"address"} and it.day_offset is None and it.slot is None


def test_log_masking():
    s = mask_for_log("customer 9876543210 at 560038 wrote a@b.com")
    assert "9876543210" not in s and "560038" not in s and "a@b.com" not in s


def test_promise_detector():
    assert promise_violations("We will give you 10% off if you accept.")
    assert promise_violations("You'll get a full refund.")
    assert not promise_violations("I'm sorry, we can't offer discounts, refunds or free delivery.")


def test_no_template_makes_a_promise():
    for key, variants in T.items():
        for lang, text in variants.items():
            assert not promise_violations(text), (key, lang)


def test_every_template_has_all_four_languages():
    partial_ok = {"greet_formal", "addr_fmt_nolm"}
    for key, variants in T.items():
        if key not in partial_ok:
            assert set(variants) == {"en", "hinglish", "hi", "ta"}, key
