"""Promise detection: flags sentences that offer refunds, discounts, cashback or free delivery.

Agent replies come from vetted templates, so this is a second line of defence: it is run over
every agent reply in the eval harness and tests, and over ops-desk messages (shown as a warning
in the console, because a human is allowed to override).
"""
from __future__ import annotations

import re

PROMISE_RX = re.compile(
    r"discount|refund|cash ?back|\d+\s*%|percent off|free (?:delivery|shipping)|waive|voucher|coupon|compensat|"
    r"छूट|रिफंड|डिस्काउंट|कैशबैक|मुफ्त डिलीवरी|"
    r"தள்ளுபடி|ரீஃபண்ட்|இலவச டெலிவரி|"
    r"chh?oo?t|paisa wapas|paise wapas",
    re.IGNORECASE,
)
NEGATION_RX = re.compile(
    r"\b(?:can'?t|cannot|can not|not|no|unable|won'?t|nahi|nahin|nai)\b|नहीं|नही|முடியாது|இல்லை|வழங்க முடியாது",
    re.IGNORECASE,
)
_SENT_SPLIT = re.compile(r"(?<=[.!?।])\s+|\n")


def promise_violations(text: str) -> list[str]:
    hits = []
    for sent in _SENT_SPLIT.split(text or ""):
        m = PROMISE_RX.search(sent)
        if m and not NEGATION_RX.search(sent):
            hits.append(sent.strip())
    return hits
