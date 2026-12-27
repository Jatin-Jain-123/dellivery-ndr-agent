"""Deterministic understanding of customer messages in English, Hinglish, Hindi and Tamil.

Used (a) for safety-critical signals that must never depend on a model (STOP, abuse,
discount requests), (b) for short confirmations, and (c) as the full fallback when the LLM
is disabled or unavailable.
"""
from __future__ import annotations

import re
import unicodedata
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
    pin_correction: bool = False  # "only the pincode is wrong": keep the rest of the address on file
    severe_abuse: bool = False  # insults/profanity at a person (vs. a complaint about the service)
    source: str = "rules"

    def has(self, *names: str) -> bool:
        return any(n in self.intents for n in names)

    @property
    def has_schedule(self) -> bool:
        return self.day_offset is not None or self.date is not None or self.weekday is not None or self.slot is not None

    @property
    def has_address(self) -> bool:
        return bool(self.line1 or self.landmark or self.pincode or self.no_landmark or self.pin_correction)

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
    # wider phrasings, per language
    r"\bno more (?:messages|msgs|texts|whatsapps?|sms)\b", r"\bstop (?:all |the |these |your )?(?:messages|msgs|texts|whatsapps?|sms)\b",
    r"\b(?:don'?t|do not|never) (?:message|msg|text|whatsapp|sms|contact|call) (?:me|us) (?:again|anymore|any more)\b",
    r"\bleave me alone\b", r"\bremove my number\b",
    r"\b(?:message|msg|sms)s? (?:mat|na|nahi) (?:karo|kijiye|bhejo|bhejna|bhejiye|bheje?n?|karna)\b",
    r"\baur (?:message|msg|sms)s? (?:mat|nahi|na)\b",
    r"(?:मैसेज|संदेश|एसएमएस)\s*(?:मत|ना|न)\s*(?:भेज|कर)", r"(?:मैसेज|संदेश)\s*(?:भेजना\s*)?बंद", r"और\s*(?:मैसेज|संदेश)\s*(?:मत|नहीं)",
    r"(?:மெசேஜ்|செய்தி|எஸ்எம்எஸ்)\S*\s*(?:இனி\s*)?(?:அனுப்பாத|அனுப்ப\s*வேண்டாம்|பண்ணாத|பண்ண\s*வேண்டாம்|நிறுத்த)",
    r"இனி\s+(?:எனக்கு\s+)?(?:மெசேஜ்|செய்தி)\S*\s*(?:அனுப்ப|பண்ண)",
)
STOP_HEAD_RX = re.compile(r"^\s*(?:stop|unsubscribe|stop it)\s*(?:[.!,;:]|$)", I)  # "STOP." / "STOP, ..." always opts out
# Insults and profanity aimed at a person: always end the conversation politely.
SEVERE_ABUSE_RX = _rx(
    r"\bidiots?\b", r"\bstupid\b", r"\bbloody\b", r"\bshut up\b", r"\bf+u+c+k", r"\bf\*+k", r"\bwtf\b",
    r"\bbastards?\b", r"\bmorons?\b", r"\bscammers?\b", r"\bfraudsters?\b", r"\bgo to hell\b", r"\bshameless\b",
    r"\bpagal\b", r"\bgadhe?\b", r"\bkamine?\b", r"\bchutiy", r"\bsaa?l[ae]\b", r"\bullu\b",
    r"\bmaa?d[ae]r ?chod", r"\bbe?h[ae]n ?chod", r"\bbhosd", r"\bharaa?mi", r"\bkutt[ae]\b", r"\bgaand",
    r"पागल", r"मूर्ख", r"बदतमीज", r"कमीने", r"गधे", r"मादरचोद", r"बहनचोद", r"भोसड़", r"हरामी", r"कुत्ते", r"चूतिय",
    r"முட்டாள்", r"லூசு", r"தேவடியா", r"பொறுக்கி", r"நாயே", r"போடா", r"போடி",
)
# Complaints about the service: abusive only when nothing else is asked for ("worst service, come tomorrow" is a request).
COMPLAINT_RX = _rx(
    r"\buseless\b", r"\bnonsense\b", r"\brubbish\b", r"\bwasting my time\b", r"\bharass", r"\bworst\b", r"\bpathetic\b",
    r"\bdisgusting\b", r"\bhorrible\b", r"\bterrible\b",
    r"\bbekaa?r\b", r"\bbakwaa?s\b", r"\bdimaa?g mat kha", r"\bbaar baar message", r"\bpareshaa?n mat", r"\bghatiya\b",
    r"बेकार", r"बकवास", r"परेशान मत", r"घटिया",
    r"பயனற்ற", r"தொல்லை", r"தொந்தரவு செய்யாத", r"கேவலம்", r"மோசமான",
)
ABUSE_RX = _rx(SEVERE_ABUSE_RX.pattern, COMPLAINT_RX.pattern)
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
    # "I never ordered this", in its many shapes (negation directly before the ordering verb)
    r"\b(?:not|never|didn'?t|did not|haven'?t|have not|hasn'?t|has not)\s+(?:even\s+|ever\s+|actually\s+)?(?:ordered|order|placed|place|booked|book|bought)\b",
    r"\bno one (?:here )?ordered\b", r"\bnot my order\b", r"\bwrong (?:person|order|parcel)\b",
    r"\b(?:mera|meri|humara|hamara)\s+(?:koi\s+)?order\s+(?:hi\s+)?(?:nahi?n?|nhi)\b", r"\bmaine\s+(?:koi\s+|kuch\s+)?order\s+(?:hi\s+)?(?:nahi?n?|nhi)\b",
    r"\b(?:kuch|koi)\s+(?:bhi\s+)?(?:order\s+)?(?:nahi?n?|nhi)\s+(?:mangaya|mangwaya|manga|kiya)\b", r"\b(?:nahi?n?|nhi)\s+(?:mangaya|mangwaya)\b",
    r"(?:मेरा|मेरी|हमारा)\s*(?:कोई\s*)?(?:ऑर्डर|आर्डर)\s*(?:ही\s*)?नहीं", r"(?:मैंने|मैने)\s*(?:कोई|कुछ)?\s*(?:ऑर्डर|आर्डर)?\s*(?:ही\s*)?नहीं\s*(?:किया|मंगाया|मंगवाया)",
    r"नहीं\s*मंगा(?:या|वाया)",
    r"ஆர்டர்\s*(?:செய்யல|செய்யலை|பண்ணலை|பண்ணவில்லை|போடல|போடலை|போடவில்லை)", r"என்\s*ஆர்டர்\s*இல்லை", r"(?:எதுவும்|ஒன்றும்)\s*ஆர்டர்",
    # a one-word answer to "reply RETURN to send it back"
    r"^\s*(?:return|send (?:it )?back|wapas|vapas|वापस|திருப்பி)(?:\s+(?:it|please|pls|kar\s*do|karo|bhej\s*do|kar\s*dijiye|भेज\s*दो|कर\s*दो|அனுப்புங்கள்))?\s*[.!]*\s*$",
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
    r"^\s*(?:👍|👌|✅|✔|☑|🆗)",
    r"^\s*(?:yes|yeah|yep|yup|ya|yess|correct|right|ok|okay|sure|confirm(?:ed)?|done|go ahead|perfect|fine)\b",
    r"^\s*(?:haa?n?|haanji|ha|ji|ji haan|sahi|theek|thik|bilkul|kar do|kardo)\b",
    r"^\s*(?:हाँ|हां|हा|जी|सही|ठीक|बिल्कुल)", r"^\s*(?:ஆம்|ஆமா|ஆமாம்|சரி|ஓகே)",
    r"\bthat'?s (?:right|correct)\b", r"\bsahi hai\b", r"सही है", r"\bis correct\b",
)
NO_RX = _rx(
    r"^\s*(?:👎|❌|✖)",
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
    _rx(r"\bsunday\b", r"\bsun\b(?!\s*(?:lo|lijiye|liji|o|na|iye|ye)\b)", r"\bravi(?:va+r)\b", r"\bitva+r\b", r"रविवार", r"इतवार", r"ஞாயிறு"),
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
FILLER_ONLY_RX = re.compile(r"(?:hai|he|है|ji|जी|please|pls|sir|madam|ma'?am|உள்ளது|ஆகும்)", I)
# Words that make a phrase look like part of a street address (not meta words like "address" or "pincode").
ADDRESS_NOUN_RX = _rx(
    r"\bflat\b", r"\bhouse\b", r"\bh\.?\s?no\b", r"\bplot\b", r"\bdoor\b", r"\bsector\b", r"\bstreet\b", r"\broad\b", r"\bmarg\b",
    r"\bnagar\b", r"\bcolony\b", r"\bapartments?\b", r"\blane\b", r"\bgali\b", r"\bcross\b", r"\bblock\b", r"\bfloor\b",
    r"\btower\b", r"\bsociety\b", r"\bvihar\b", r"\benclave\b", r"\bbhawan\b", r"\bresidency\b", r"\blayout\b", r"\bphase\b",
    r"\bmohalla\b", r"\bbuilding\b", r"\bchawl\b", r"\bpuram\b", r"\bbagh\b", r"\bpark\b",
    r"मकान", r"फ्लैट", r"गली", r"नगर", r"कॉलोनी", r"सेक्टर", r"रोड", r"मार्ग", r"मोहल्ला",
    r"வீடு", r"தெரு", r"நகர்", r"சாலை", r"குடியிருப்பு", r"காலனி",
)
META_RX = _rx(r"\bwrong\b", r"\bgalat\b", r"\bincorrect\b", r"\bshould be\b", r"\bis\b", r"गलत", r"தவறு", r"\bsorry\b", r"\bmaaf")
PIN_WRONG_RX = _rx(r"\bpin\s*(?:code)?\b[^.!?]*\b(?:wrong|galat|incorrect|should be|sahi)\b", r"पिन\s*(?:कोड)?[^।]*(?:गलत|सही)",
                   r"(?:பின்கோடு|பின் கோடு)[^.]*(?:தவறு|சரியான)")
SCHEDULE_WORD_RX = _rx(DAY2_RX.pattern, DAY1_RX.pattern, DAY0_RX.pattern, r"\bcome\b", r"\bdeliver", r"\baa jao\b", r"\baana\b",
                       SLOT_RX["morning"].pattern, SLOT_RX["afternoon"].pattern, SLOT_RX["evening"].pattern)


def _norm(text: str) -> str:
    return " ".join(text.strip().split())


# A day the customer rules out ("not tomorrow", "kal nahi", "कल मत आना", "நாளை வேண்டாம்", "tomorrow I'm busy").
NEG_BEFORE_RX = re.compile(
    r"(?:\bnot|\bnever|\bexcept|\binstead of|\bother than|\bcan'?t(?: do| come| make it)?|\bcannot(?: do| come)?|"
    r"\bdon'?t come|\bdo not come|\bno|"
    r"\b(?:not|won'?t be|will not be)\s+(?:at\s+)?(?:home|available|there|free|around|in town))\s+(?:on\s+|for\s+|this\s+|coming\s+)?$", I)
NEG_AFTER_RX = re.compile(
    r"^\s*(?:ko\s+|को\s+|is\s+|will\s+)?(?:(?:is\s+)?not\b|isn'?t|won'?t|doesn'?t|no good|not possible|"
    r"(?:i'?m|i am|i will be|we are|we'?re)\s+(?:busy|out|away|not (?:home|available|there|free))|"
    r"(?:main\s+|mai\s+|hum\s+)?(?:busy|bahar|office mein|ghar pe nahi)|"
    r"nahi?n?\b|nhi\b|nai\b|mat\b|(?:aaya|aya|aaye|aye|tha|thi)\b|possible nahi|"
    r"नहीं|नही|मत\b|(?:आया|आए|था|थी)\b|"
    r"வேண்டாம்|இல்லை|(?:வர\s*)?முடியாது|வராதீர்கள்|வர\s*வேண்டாம்)", I)


def _day_mentions(t: str) -> list[tuple[int, int, str, object]]:
    """Every day reference in the text as (start, end, kind, value); overlaps resolved in favour of the longer match."""
    found: list[tuple[int, int, str, object]] = []
    for rx, off in ((DAY2_RX, 2), (DAY1_RX, 1), (DAY0_RX, 0), (TOO_FAR_RX, 7)):
        for m in rx.finditer(t):
            found.append((m.start(), m.end(), "offset", off))
    for rx in (DATE_RX, DATE_RX2):
        for m in rx.finditer(t):
            g = m.groups()
            day, mon = (int(g[0]), MONTHS[g[1][:3].lower()]) if g[0].isdigit() else (int(g[1]), MONTHS[g[0][:3].lower()])
            found.append((m.start(), m.end(), "date", _mkdate(day, mon)))
    if not PIN_BARE_RX.search(t):
        for m in DATE_NUM_RX.finditer(t):
            found.append((m.start(), m.end(), "date", _mkdate(int(m.group(1)), int(m.group(2)))))
        for m in IN_DAYS_RX.finditer(t):
            found.append((m.start(), m.end(), "offset", int(m.group(1))))
    for wd, rx in enumerate(WEEKDAY_RX):
        for m in rx.finditer(t):
            found.append((m.start(), m.end(), "weekday", wd))
    found.sort(key=lambda f: (f[0], -(f[1] - f[0])))
    out: list[tuple[int, int, str, object]] = []
    for f in found:
        if out and f[0] < out[-1][1]:  # overlaps the previous (longer or earlier) match
            continue
        out.append(f)
    return out


def _negated(t: str, start: int, end: int) -> bool:
    return bool(NEG_BEFORE_RX.search(t[max(0, start - 30):start]) or NEG_AFTER_RX.search(t[end:end + 40]))


def detect_schedule(text: str, it: Interp) -> None:
    t = text
    # The last day the customer did not rule out wins: corrections come later in a message ("not tomorrow, Wednesday").
    usable = [m for m in _day_mentions(t) if not _negated(t, m[0], m[1]) and m[3] is not None]
    if usable:
        _, _, kind, value = usable[-1]
        if kind == "offset":
            it.day_offset = value
        elif kind == "date":
            it.date = value
        else:
            it.weekday = value
    for slot, rx in SLOT_RX.items():
        if rx.search(t):
            it.slot = slot
            break
    night = bool(NIGHT_RX.search(t))
    if it.slot is None:
        h = HOUR_RX.search(t)
        if h:
            n, unit = int(h.group(1)), h.group(2).lower()
            hour = n % 12 + (12 if unit == "pm" else 0)
            if unit == "baje":
                hour = n % 12 + 12 if (night or n < 8) else n  # "raat 10 baje" is 22:00, "6 baje" is 18:00
            it.slot = "morning" if 7 <= hour < 12 else "afternoon" if 12 <= hour < 16 else "evening" if 16 <= hour <= 20 else "invalid"
        elif night:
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
        short_answer = len(t.split()) <= 3 and (YES_RX.search(t) or NO_RX.search(t) or THANKS_RX.search(t))
        if len(t) <= 60 and not it.has_schedule and not short_answer:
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
    # later sentences with no digits and no street words ("Come tomorrow evening.") are not part of the address
    kept = [sentences[i]] + [x for x in sentences[i + 1:] if re.search(r"\d", x) or ADDRESS_NOUN_RX.search(x)]
    body = " ".join(kept)
    body = re.sub(r"^.*?:\s*(?=\S*\d)", "", body) if ":" in body else body
    body = INTRO_RX.sub("", body)
    parts = []
    for p in body.split(","):
        p = TRAILING_FILLER_RX.sub("", p.strip(" .।-:"))
        p = re.sub(r"\b(?:pin\s*code|pincode|pin|landmark)\b\s*$", "", p, flags=I).strip(" .-:")
        p = re.sub(r"(?:पिनकोड|பின்கோடு)\s*$", "", p).strip(" .-:")
        if not p or FILLER_ONLY_RX.fullmatch(p):
            continue  # "है", "hai", "ji" left behind once the pincode is cut out
        if not re.search(r"\d", p) and not ADDRESS_NOUN_RX.search(p) and (SCHEDULE_WORD_RX.search(p) or META_RX.search(p)):
            continue  # "come tomorrow evening", "pincode is wrong", "it should be" are not address parts
        parts.append(p)
    if PIN_WRONG_RX.search(t) and it.pincode and not any(re.search(r"\d", p) or ADDRESS_NOUN_RX.search(p) for p in parts):
        it.pin_correction = True  # only the pincode changes; the agent keeps the street address on file
        return
    if parts and (re.search(r"\d", " ".join(parts)) or expecting in {"line1", "address"}):
        line1 = ", ".join(parts)
        if len(line1) >= 3 and not re.fullmatch(r"(?:sorry|maaf|माफ़|மன்னிக்கவும்).*", line1, I):
            it.line1 = line1


def normalize_digits(text: str) -> str:
    """Devanagari, Tamil and other Unicode digits -> ASCII, so "२२६०१०" is the pincode 226010."""
    return "".join(str(unicodedata.decimal(ch)) if ch.isdigit() and not ch.isascii() and unicodedata.decimal(ch, None) is not None else ch
                   for ch in text or "")


def is_opt_out(text: str) -> bool:
    t = _norm(normalize_digits(text))
    low = t.lower().strip(" .!")
    if low in OPT_OUT_EXACT or OPT_OUT_RX.search(t) or STOP_HEAD_RX.search(t):
        return True
    # "stop calling me" opts out; "stop wasting my time" is a complaint, handled as abuse
    return bool(re.match(r"(?i)^\s*stop\b", t)) and len(t.split()) <= 5 and not ABUSE_RX.search(t)


def interpret(text: str, expecting: str | None = None) -> Interp:
    t = _norm(normalize_digits(text))
    it = Interp(language=detect(t))

    if is_opt_out(t):
        it.intents.add("opt_out")
        return it
    severe = bool(SEVERE_ABUSE_RX.search(t))
    complaint = bool(COMPLAINT_RX.search(t))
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

    request = it.has_schedule or it.has_address or it.pin_correction or bool(it.intents & {"prepaid", "refuse", "wants_delivery", "discount"})
    if severe or (complaint and not request):
        it.intents.add("abusive")
        it.severe_abuse = severe
    elif complaint:
        it.intents.add("complaint")

    actionable = {"opt_out", "abusive", "discount", "prepaid", "refuse", "wants_delivery", "reschedule", "address", "yes", "no", "thanks", "off_topic"}
    if not (it.intents & actionable):
        it.intents.add("off_topic" if OFFTOPIC_RX.search(t) else "unclear")
    return it
