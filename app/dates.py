"""Re-attempt date rules: today .. today+3 (IST), never Sunday, slot in morning/afternoon/evening."""
from __future__ import annotations

from datetime import date, timedelta

from . import clock

SLOTS = ("morning", "afternoon", "evening")
MAX_DAYS_AHEAD = 3

WEEKDAYS = {
    "en": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
    "hinglish": ["Somvaar", "Mangalvaar", "Budhvaar", "Guruvaar", "Shukravaar", "Shanivaar", "Ravivaar"],
    "hi": ["सोमवार", "मंगलवार", "बुधवार", "गुरुवार", "शुक्रवार", "शनिवार", "रविवार"],
    "ta": ["திங்கள்", "செவ்வாய்", "புதன்", "வியாழன்", "வெள்ளி", "சனி", "ஞாயிறு"],
}
MONTHS_EN = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
RELATIVE = {
    "en": {0: "today", 1: "tomorrow", 2: "day after tomorrow"},
    "hinglish": {0: "aaj", 1: "kal", 2: "parso"},
    "hi": {0: "आज", 1: "कल", 2: "परसों"},
    "ta": {0: "இன்று", 1: "நாளை", 2: "நாளை மறுநாள்"},
}
SLOT_NAMES = {
    "en": {"morning": "morning", "afternoon": "afternoon", "evening": "evening"},
    "hinglish": {"morning": "subah", "afternoon": "dopahar", "evening": "shaam"},
    "hi": {"morning": "सुबह", "afternoon": "दोपहर", "evening": "शाम"},
    "ta": {"morning": "காலை", "afternoon": "மதியம்", "evening": "மாலை"},
}


def valid_dates(today: date | None = None) -> list[date]:
    today = today or clock.today_ist()
    out = []
    for i in range(MAX_DAYS_AHEAD + 1):
        d = today + timedelta(days=i)
        if d.weekday() != 6:
            out.append(d)
    return out


def resolve(day_offset: int | None = None, iso_date: str | None = None, weekday: int | None = None) -> date | None:
    today = clock.today_ist()
    if iso_date:
        try:
            return date.fromisoformat(iso_date)
        except ValueError:
            return None
    if day_offset is not None:
        return today + timedelta(days=day_offset)
    if weekday is not None:
        delta = (weekday - today.weekday()) % 7
        return today + timedelta(days=delta)
    return None


SLOT_LAST_START_HOUR = {"morning": 11, "afternoon": 15, "evening": 19}  # IST; a window needs at least an hour left


def check(d: date) -> str | None:
    """None if `d` is bookable, else an error code: PAST | SUNDAY | TOO_FAR (Sunday first: it's the more useful reason)."""
    today = clock.today_ist()
    if d < today:
        return "PAST"
    if d.weekday() == 6:
        return "SUNDAY"
    if d > today + timedelta(days=MAX_DAYS_AHEAD):
        return "TOO_FAR"
    return None


def slot_passed(d: date, slot: str) -> bool:
    """True if `slot` on `d` is today and too late to start."""
    if d != clock.today_ist() or slot not in SLOT_LAST_START_HOUR:
        return False
    return clock.now_ist().hour >= SLOT_LAST_START_HOUR[slot]


def fmt(d: date, lang: str) -> str:
    lang = lang if lang in WEEKDAYS else "en"
    wd = WEEKDAYS[lang][d.weekday()]
    off = (d - clock.today_ist()).days
    rel = RELATIVE[lang].get(off)
    if lang in ("en", "hinglish"):
        core = f"{wd}, {d.day} {MONTHS_EN[d.month - 1]}"
    else:
        core = f"{wd}, {d.day:02d}/{d.month:02d}"
    return f"{rel} ({core})" if rel else core


def slot_name(slot: str, lang: str) -> str:
    return SLOT_NAMES.get(lang, SLOT_NAMES["en"]).get(slot, slot)


def options_text(lang: str) -> str:
    return ", ".join(fmt(d, lang) for d in valid_dates())
