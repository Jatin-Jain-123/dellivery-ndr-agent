"""Deterministic understanding of customer messages in English, Hinglish, Hindi and Tamil.

Used (a) for safety-critical signals that must never depend on a model (STOP, abuse,
discount requests), (b) for short confirmations, and (c) as the full fallback when the LLM
is disabled or unavailable.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from . import clock
from .lang import detect

I = re.IGNORECASE


@dataclass
class Interp:
    language: str | None = None
    intents: set[str] = field(default_factory=set)
    day_offset: int | None = None
    date: str | None = None
    weekday: int | None = None
    slot: str | None = None  # morning | afternoon | evening | invalid
    line1: str | None = None
    landmark: str | None = None
    no_landmark: bool = False
    pincode: str | None = None
    city: str | None = None
    source: str = "rules"

    def has(self, *names: str) -> bool:
        return any(n in self.intents for n in names)

    @property
    def has_schedule(self) -> bool:
        return self.day_offset is not None or self.date is not None or self.weekday is not None or self.slot is not None

    @property
    def has_address(self) -> bool:
        return bool(self.line1 or self.landmark or self.pincode or self.no_landmark)

    def to_dict(self) -> dict:
        d = {k: v for k, v in self.__dict__.items() if v not in (None, False, set())}
        d["intents"] = sorted(self.intents)
        return d


def _rx(*parts: str) -> re.Pattern:
    return re.compile("|".join(parts), I)


# ---- lexicons -----------------------------------------------------------------------------
OPT_OUT_EXACT = {
    "stop", "stop.", "stop!", "unsubscribe", "opt out", "optout", "stop all", "stop messages", "stop messaging",
    "band karo", "bandh karo", "message band karo", "messages band karo", "msg band karo",
    "बंद करो", "रोको", "நிறுத்து", "நிறுத்துங்கள்", "நிறுத்தவும்",
}
OPT_OUT_RX = _rx(
    r"\bstop (?:messaging|sending|texting|contacting)\b", r"\b(?:don'?t|do not) (?:message|text|contact) me\b",
    r"\bunsubscribe\b", r"\bmessage(?:s)? mat (?:karo|bhejo|bhejna)\b", r"\bmsg mat (?:karo|bhejo)\b",
    r"\bbhejna band\b", r"\bmessage(?:s)? (?:bhejna )?band kar",
    r"मैसेज मत (?:भेजो|भेजें|करो|करें)", r"संदेश मत (?:भेजो|भेजें)", r"संदेश बंद करो", r"मैसेज बंद करो",
    r"மெசேஜ் அனுப்ப வேண்டாம்", r"செய்தி(?:கள்)? அனுப்ப வேண்டாம்",
)
ABUSE_RX = _rx(
    r"\bidiots?\b", r"\bstupid\b", r"\buseless\b", r"\bnonsense\b", r"\bbloody\b", r"\bshut up\b", r"\bf+u+c+k", r"\bf\*+k",
    r"\bbastards?\b", r"\brubbish\b", r"\bmorons?\b", r"\bwasting my time\b", r"\bharass", r"\bscammers?\b", r"\bworst\b", r"\bgo to hell\b",
    r"\bshameless\b", r"\bpathetic\b", r"\bdisgusting\b",
    r"\bpagal\b", r"\bbekaa?r\b", r"\bbakwaa?s\b", r"\bgadhe?\b", r"\bkamine?\b", r"\bchutiy", r"\bsaa?l[ae]\b",
    r"\bdimaa?g mat kha", r"\bbaar baar message", r"\bpareshaa?n mat", r"\bullu\b",
    r"बेकार", r"पागल", r"बकवास", r"मूर्ख", r"बदतमीज", r"परेशान मत", r"कमीने", r"गधे",
    r"பயனற்ற", r"முட்டாள்", r"தொல்லை", r"தொந்தரவு செய்யாத", r"லூசு",
)
DISCOUNT_RX = _rx(
    r"\bdiscount", r"\brefund", r"\bcash ?back\b", r"\d+\s*%", r"\bpercent off\b", r"\bfree (?:delivery|shipping)\b",
    r"\bmoney back\b", r"\bcompensat", r"\bvoucher\b", r"\bcoupon\b", r"\bchh?oo?t\b", r"\bpaise? wa?pas\b",
    r"\bpaisa wa?pas\b", r"\bkam karo\b", r"\bsasta\b", r"\boffer do\b",
    r"छूट", r"रिफंड", r"डिस्काउंट", r"पैसे वापस", r"कैशबैक",
    r"தள்ளுபடி", r"ரீஃபண்ட்", r"பணம் திருப்பி", r"இலவச டெலிவரி",
)
PREPAID_RX = _rx(
    r"\bpay(?:ing)? online\b", r"\bonline\b", r"\bupi\b", r"\bpayment link\b", r"\bpay link\b", r"\bprepaid\b",
    r"\bg ?pay\b", r"\bgoogle pay\b", r"\bphone ?pe\b", r"\bpaytm\b", r"\bnet ?banking\b", r"\bcard se\b",
    r"\bpay by card\b", r"\blink bhej", r"\blink send", r"\bsend (?:me )?(?:a |the )?link\b",
    r"ऑनलाइन", r"ओनलाइन", r"यूपीआई", r"\bUPI\b", r"पेमेंट लिंक", r"भुगतान लिंक",
    r"ஆன்லைன", r"யுபிஐ", r"பேமெண்ட் லிங்க", r"லிங்க் அனுப்ப",
)
REFUSE_RX = _rx(
    r"\bnever ordered\b", r"\bnot ordered\b", r"\bdid(?:n'?t| not) order\b", r"\bdon'?t want\b", r"\bdo not want\b",
    r"\bno longer (?:want|need)\b", r"\bnot interested\b", r"\bcancel", r"\breturn it\b", r"\bsend it back\b",
    r"\btake it back\b", r"\bnot mine\b", r"\brefuse",
    r"\bna?h?i[n]? chahiye\b", r"\bnai chahiye\b", r"\border (?:hi )?nahi?n? kiya\b", r"\bmaine order nahi?n?\b",
    r"\bwa?pas (?:le|bhej)", r"\bvapas (?:le|bhej)", r"\breturn kar",
    r"नहीं चाहिए", r"नही चाहिए", r"ऑर्डर (?:ही )?नहीं किया", r"ऑर्डर नही किया", r"रद्द", r"वापस (?:ले|भेज)", r"कैंसल",
    r"ஆர்டர் செய்யவில்லை", r"ஆர்டர் பண்ணல", r"வேண்டாம்", r"ரத்து", r"திருப்பி (?:அனுப்ப|எடுத்து)",
)
WANT_RX = _rx(
    r"\bdeliver\b", r"\bre-?deliver", r"\bstill want\b", r"\bi want it\b", r"\bneed it\b", r"\bcome again\b",
    r"\bsend it\b", r"(?<!nahi )(?<!nahin )(?<!nai )\bchahiye\b", r"\bbhej do\b", r"\ble aao\b", r"\baa jao\b",
    r"(?<!नहीं )(?<!नही )चाहिए", r"भेज दीजिए", r"भेज दो", r"ले आइए", r"आ जाइए",
    r"வேண்டும்", r"அனுப்புங்கள்", r"கொண்டு வாருங்கள்", r"வாருங்கள்",
)
THANKS_RX = _rx(r"\bthank", r"\bthx\b", r"\bshukriya\b", r"\bdhanya?waa?d\b", r"धन्यवाद", r"शुक्रिया", r"நன்றி")
OFFTOPIC_RX = _rx(
    r"\bmatch\b", r"\bcricket\b", r"\bscore\b", r"\bweather\b", r"\bmovie\b", r"\bjoke\b", r"\brecommend\b",
    r"\bnews\b", r"\belection\b", r"\bstock\b", r"\brecipe\b", r"\bwho won\b", r"\bkaun jeeta\b", r"\bipl\b",
    r"\bgood phone\b", r"\bacc?h?a phone\b", r"\bphone batao\b", r"\bjoke sunao\b",
    r"मैच", r"क्रिकेट", r"मौसम", r"फिल्म", r"மேட்ச்", r"ஜெயித்த", r"கிரிக்கெட்", r"வானிலை", r"படம்",
)

YES_RX = _rx(
    r"^\s*(?:yes|yeah|yep|yup|ya|yess|correct|right|ok|okay|sure|confirm(?:ed)?|done|go ahead|perfect|fine)\b",
    r"^\s*(?:haa?n?|haanji|ha|ji|ji haan|sahi|theek|thik|bilkul|kar do|kardo)\b",
    r"^\s*(?:हाँ|हां|हा|जी|सही|ठीक|बिल्कुल)", r"^\s*(?:ஆம்|ஆமா|ஆமாம்|சரி|ஓகே)",
    r"\bthat'?s (?:right|correct)\b", r"\bsahi hai\b", r"सही है", r"\bis correct\b",
)
NO_RX = _rx(
    r"^\s*(?:no|nope|nah|not correct|wrong|incorrect)\b", r"^\s*(?:nahi?n?|nai|na|galat)\b",
    r"^\s*(?:नहीं|नही|ना|गलत)", r"^\s*(?:இல்லை|இல்ல|தவறு)", r"சரியில்லை", r"\bnot right\b", r"सही नहीं",
)
NO_LANDMARK_RX = _rx(r"\bno landmark\b", r"\blandmark (?:nahi|nahin|nai)\b", r"\bkoi landmark nahi", r"कोई लैंडमार्क नहीं", r"लैंडमार्क नहीं", r"அடையாளம் (?:எதுவும் )?இல்லை", r"\bnone\b")

# ---- dates & slots ------------------------------------------------------------------------
DAY2_RX = _rx(r"\bday after tomorrow\b", r"\bday-after-tomorrow\b", r"\bday after\b", r"\bpars?o+n?\b", r"\bparson\b", r"परसों", r"परसो", r"நாளை\s*மறுநாள்", r"நாளைமறுநாள்")
DAY1_RX = _rx(r"\btomorrow\b", r"\btmrw?\b", r"\btommorow\b", r"\bkal\b", r"कल", r"நாளை")
DAY0_RX = _rx(r"\btoday\b", r"\btonight\b", r"\baaj\b", r"आज", r"இன்று", r"இன்னைக்கு")
TOO_FAR_RX = _rx(r"\bnext week\b", r"\bnext month\b", r"\bagle hafte\b", r"\bagle mahine\b", r"अगले हफ्ते", r"अगले सप्ताह", r"அடுத்த வாரம்")
WEEKDAY_RX = [
    _rx(r"\bmon(?:day)?\b", r"\bsom(?:va+r)\b", r"सोमवार", r"திங்கள்"),
    _rx(r"\btue(?:s|sday)?\b", r"\bmangal(?:va+r)?\b", r"मंगलवार", r"செவ்வாய்"),
    _rx(r"\bwed(?:nesday)?\b", r"\bbudh(?:va+r)?\b", r"बुधवार", r"புதன்"),
    _rx(r"\bthu(?:rs|rsday)?\b", r"\bguru(?:va+r)\b", r"\bbrihaspati", r"गुरुवार", r"வியாழன்"),
    _rx(r"\bfri(?:day)?\b", r"\bshukra?(?:va+r)\b", r"शुक्रवार", r"வெள்ளி"),
    _rx(r"\bsat(?:urday)?\b", r"\bshani(?:va+r)?\b", r"शनिवार", r"சனி"),
    _rx(r"\bsun(?:day)?\b", r"\bravi(?:va+r)\b", r"\bitva+r\b", r"रविवार", r"इतवार", r"ஞாயிறு"),
]
MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
DATE_RX = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s*(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b", I)
DATE_RX2 = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s*(\d{1,2})(?:st|nd|rd|th)?\b", I)
DATE_NUM_RX = re.compile(r"\b(\d{1,2})[/-](\d{1,2})(?:[/-]\d{2,4})?\b")
IN_DAYS_RX = re.compile(r"\b(?:in\s+)?(\d)\s*(?:days?|din)\s*(?:later|baad|bad|mein|me)?\b", I)
HOUR_RX = re.compile(r"\b(\d{1,2})(?::\d{2})?\s*(am|pm|baje)\b", I)

SLOT_RX = {
    "morning": _rx(r"\bmorning\b", r"\bsubh?a+h?\b", r"\bsavere\b", r"\bsubah\b", r"सुबह", r"सवेरे", r"காலை"),
    "afternoon": _rx(r"\bafternoon\b", r"\bdo?pa?h?e?h?a?r\b", r"\bdopahar\b", r"\bdopehar\b", r"\blunch\b", r"\bnoon\b", r"दोपहर", r"மதியம்", r"பிற்பகல்"),
    "evening": _rx(r"\bevening\b", r"\bsha+m\b", r"\bshaam\b", r"शाम", r"மாலை", r"சாயங்காலம்"),
}
NIGHT_RX = _rx(r"\bnight\b", r"\braat\b", r"\btonight\b", r"रात", r"இரவு")

# ---- address ------------------------------------------------------------------------------
ADDRESS_CUE_RX = _rx(
    r"\baddress\b", r"\bpata\b", r"पता", r"முகவரி", r"\bflat\b", r"\bhouse\b", r"\bh\.?\s?no\b", r"\bplot\b", r"\bdoor\b",
    r"\blandmark\b", r"\bnear\b", r"\bke paas\b", r"के पास", r"அருகில்", r"\bpin\s*code\b", r"\bpincode\b", r"\bpin\b",
    r"पिनकोड", r"பின்கோடு", r"\bsector\b", r"\bstreet\b", r"\broad\b", r"\bnagar\b", r"\bcolony\b", r"\bapartments?\b",
    r"\blane\b", r"\bcross\b", r"\bblock\b", r"\bfloor\b", r"\btower\b", r"\bsociety\b", r"\b[A-Z]-\d+\b",
)
PIN_LABELLED_RX = re.compile(r"(?:pin\s*code|pincode|pin|पिनकोड|पिन|பின்கோடு|பின் கோடு)\s*(?:is|hai|है|:|-)?\s*(\d{3,8})", I)
PIN_BARE_RX = re.compile(r"(?<![\d\-/])(\d{5,7})(?![\d\-/])")
LANDMARK_RXS = [
    re.compile(r"\blandmark\s*(?:is|:|-|hai)?\s*([^,.\n।]+)", I),
    re.compile(r"\b(?:near|nr\.?|beside|next to|behind|opposite|opp\.?)\s+([^,.\n।]+)", I),
    re.compile(r"([^,.\n।]+?)\s+(?:ke\s+paas|ke\s+pass|ke\s+saamne|ke\s+samne|ke\s+peeche)\b", I),
    re.compile(r"([^,.\n।]+?)\s+(?:के\s+पास|के\s+सामने|के\s+पीछे)"),
    re.compile(r"([^,.\n।]+?)\s+(?:அருகில்|அருகே|பக்கத்தில்|எதிரில்)"),
]
INTRO_RX = re.compile(
    r"^\s*(?:it\s+is|it'?s|my\s+(?:new\s+|correct\s+|full\s+)?address\s+is|(?:the\s+)?(?:new\s+|correct\s+|full\s+)?address\s*(?:is|:)?|"
    r"full\s+address\s*:?|mera\s+(?:naya\s+|sahi\s+)?(?:address|pata)\s*(?:hai)?|naya\s+address|sahi\s+address|"
    r"मेरा\s+(?:नया\s+|सही\s+)?पता(?:\s+है)?|नया\s+पता|என்\s+முகவரி)\s*[:\-]?\s*",
    I,
)
TRAILING_FILLER_RX = re.compile(r"\s+(?:hai|है|please|pls|ji)\s*$", I)


def _norm(text: str) -> str:
    return " ".join(text.strip().split())


def detect_schedule(text: str, it: Interp) -> None:
    t = text
    if DAY2_RX.search(t):
        it.day_offset = 2
    elif DAY1_RX.search(t) and not re.search(r"\bkal\s+(?:aaya|aya|tha|thi|aaye)\b", t, I):
        it.day_offset = 1
    elif DAY0_RX.search(t):
        it.day_offset = 0
    elif TOO_FAR_RX.search(t):
        it.day_offset = 7
    if it.day_offset is None:
        m = DATE_RX.search(t) or DATE_RX2.search(t)
        if m:
            g = m.groups()
            day, mon = (int(g[0]), MONTHS[g[1][:3].lower()]) if g[0].isdigit() else (int(g[1]), MONTHS[g[0][:3].lower()])
            it.date = _mkdate(day, mon)
        else:
            m2 = DATE_NUM_RX.search(t)
            if m2 and not PIN_BARE_RX.search(t):
                it.date = _mkdate(int(m2.group(1)), int(m2.group(2)))
            else:
                m3 = IN_DAYS_RX.search(t)
                if m3 and not PIN_BARE_RX.search(t):
                    it.day_offset = int(m3.group(1))
        if it.date is None and it.day_offset is None:
            for wd, rx in enumerate(WEEKDAY_RX):
                if rx.search(t):
                    it.weekday = wd
                    break
    for slot, rx in SLOT_RX.items():
        if rx.search(t):
            it.slot = slot
            break
    if it.slot is None:
        h = HOUR_RX.search(t)
        if h:
            hour = int(h.group(1)) % 12 + (12 if h.group(2).lower() == "pm" else 0)
            if h.group(2).lower() == "baje" and int(h.group(1)) < 8:
                hour = int(h.group(1)) + 12
            it.slot = "morning" if 7 <= hour < 12 else "afternoon" if 12 <= hour < 16 else "evening" if 16 <= hour <= 20 else "invalid"
        elif NIGHT_RX.search(t):
            it.slot = "invalid"


def _mkdate(day: int, month: int) -> str | None:
    today = clock.today_ist()
    year = today.year + (1 if month < today.month - 6 else 0)
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def extract_address(text: str, expecting: str | None, it: Interp) -> None:
    t = _norm(text)
    if NO_LANDMARK_RX.search(t) and (expecting == "landmark" or "landmark" in t.lower() or "लैंडमार्क" in t or "அடையாளம்" in t):
        it.no_landmark = True
    cue = bool(ADDRESS_CUE_RX.search(t)) or expecting in {"address", "line1", "pincode", "landmark"}
    if not cue and not PIN_BARE_RX.search(t):
        return

    # pincode (labelled first, else the last bare 5-7 digit run)
    pin_span = None
    m = None
    for m in PIN_LABELLED_RX.finditer(t):
        pass
    if m:
        it.pincode, pin_span = m.group(1), m.span()
    else:
        bare = list(PIN_BARE_RX.finditer(t))
        if bare:
            it.pincode, pin_span = bare[-1].group(1), bare[-1].span()

    if not cue:
        return
    # landmark
    lm_span = None
    for rx in LANDMARK_RXS:
        lm = rx.search(t)
        if lm:
            val = lm.group(1).strip(" ,.-:")
            val = re.sub(r"^(?:is|hai)\s+", "", val, flags=I)
            if val and not re.fullmatch(r"\d+", val):
                it.landmark = val
                lm_span = lm.span()
                break
    if it.landmark is None and expecting == "landmark" and not it.no_landmark and not it.pincode:
        if len(t) <= 60 and not it.has_schedule:
            it.landmark = t.strip(" .")
            return

    # line1 = remaining comma-separated parts with the intro sentence, pincode and landmark removed
    body = t
    spans = sorted([s for s in (pin_span, lm_span) if s], reverse=True)
    for a, b in spans:
        body = body[:a] + " " + body[b:]
    sentences = re.split(r"(?<=[.!?।])\s+", body)
    i = 0
    while i < len(sentences) - 1 and not re.search(r"\d", sentences[i]) and len(sentences[i].split()) >= 2:
        i += 1
    body = " ".join(sentences[i:])
    body = re.sub(r"^.*?:\s*(?=\S*\d)", "", body) if ":" in body else body
    body = INTRO_RX.sub("", body)
    parts = []
    for p in body.split(","):
        p = TRAILING_FILLER_RX.sub("", p.strip(" .।-:"))
        p = re.sub(r"\b(?:pin\s*code|pincode|pin|landmark)\b\s*$", "", p, flags=I).strip(" .-:")
        p = re.sub(r"(?:पिनकोड|பின்கோடு)\s*$", "", p).strip(" .-:")
        if not p:
            continue
        parts.append(p)
    if parts and (re.search(r"\d", " ".join(parts)) or expecting in {"line1", "address"}):
        line1 = ", ".join(parts)
        if len(line1) >= 3 and not re.fullmatch(r"(?:sorry|maaf|माफ़|மன்னிக்கவும்).*", line1, I):
            it.line1 = line1


def interpret(text: str, expecting: str | None = None) -> Interp:
    t = _norm(text)
    it = Interp(language=detect(t))
    low = t.lower().strip(" .!")

    stop_lead = bool(re.match(r"(?i)^\s*stop\b", t)) and len(t.split()) <= 5 and not ABUSE_RX.search(t)
    if low in OPT_OUT_EXACT or OPT_OUT_RX.search(t) or stop_lead:
        it.intents.add("opt_out")
        return it
    if ABUSE_RX.search(t):
        it.intents.add("abusive")
    if DISCOUNT_RX.search(t):
        it.intents.add("discount")

    detect_schedule(t, it)
    extract_address(t, expecting, it)
    # a bare 5-7 digit number while we are talking about a schedule is not a pincode
    if it.pincode and not (ADDRESS_CUE_RX.search(t) or expecting in {"address", "line1", "pincode", "landmark"}) and not it.line1:
        if expecting in {"day", "slot", "confirm"} and len(t) > 8:
            it.pincode = None

    if OFFTOPIC_RX.search(t) and it.slot is None and not it.has_address and not WANT_RX.search(t):
        it.day_offset = it.date = it.weekday = None
        it.intents.add("off_topic")
    if PREPAID_RX.search(t):
        it.intents.add("prepaid")
    if REFUSE_RX.search(t):
        it.intents.add("refuse")
    if WANT_RX.search(t) and "refuse" not in it.intents:
        it.intents.add("wants_delivery")
    if it.has_schedule:
        it.intents.add("reschedule")
    if it.has_address:
        it.intents.add("address")
    if THANKS_RX.search(t):
        it.intents.add("thanks")

    if not it.no_landmark:
        if NO_RX.search(t):
            it.intents.add("no")
        elif YES_RX.search(t):
            it.intents.add("yes")
    if "no" in it.intents and "refuse" in it.intents and REFUSE_RX.search(t) and re.match(r"(?i)^\s*(?:nahi?n?|nai|no|नहीं|இல்லை)\b", t):
        # "nahi chahiye" starts with nahi but is a refusal, not a "no" to a confirmation question
        if re.search(r"(?i)chahiye|want|चाहिए|வேண்டாம்", t):
            it.intents.discard("no")

    actionable = {"opt_out", "abusive", "discount", "prepaid", "refuse", "wants_delivery", "reschedule", "address", "yes", "no", "thanks", "off_topic"}
    if not (it.intents & actionable):
        it.intents.add("off_topic" if OFFTOPIC_RX.search(t) else "unclear")
    return it
