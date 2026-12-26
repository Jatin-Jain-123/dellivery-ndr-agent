"""Language detection: en | hi (Devanagari) | hinglish (Hindi in Roman script) | ta (Tamil)."""
from __future__ import annotations

import re

LANGS = ("en", "hi", "hinglish", "ta")

_DEVANAGARI = re.compile(r"[ऀ-ॿ]")
_TAMIL = re.compile(r"[஀-௿]")

# Distinctive Romanised-Hindi words. Avoid words that are also common English ("do", "me", "the").
_HINGLISH = {
    "hai", "hain", "hoon", "hu", "tha", "thi", "nahi", "nahin", "nai", "haan", "haa", "ji", "kal", "parso", "parson",
    "aaj", "karo", "kar", "karna", "karta", "karti", "karenge", "mein", "mujhe", "mera", "meri", "mere", "ghar", "theek",
    "thik", "sahi", "galat", "chahiye", "bhaiya", "bhai", "bhej", "bhejo", "bhejna", "kya", "kyun", "kyu", "aap", "tum",
    "log", "abhi", "wapas", "subah", "shaam", "sham", "dopahar", "dopehar", "pagal", "bekaar", "bekar", "lunga",
    "lungi", "dena", "dijiye", "jao", "jaao", "aa", "aana", "paas", "ke", "ka", "ki", "ko", "hi", "toh", "phir",
    "pehle", "matlab", "accha", "acha", "haanji", "nahi", "dimaag", "mat", "khao", "baar", "kaun", "jeeta", "paisa",
    "paise", "sakta", "sakti", "hoga", "liya", "kiya", "diya", "batao", "bata", "chalega", "milega", "wala", "wali",
}
_EN_HINTS = {"the", "is", "please", "deliver", "tomorrow", "today", "address", "yes", "correct", "i", "my", "it", "you", "can", "will"}


def detect(text: str) -> str | None:
    """Return the language of `text`, or None when the text gives no signal (e.g. 'STOP', '600020')."""
    if not text or not text.strip():
        return None
    if _TAMIL.search(text):
        return "ta"
    if _DEVANAGARI.search(text):
        return "hi"
    words = re.findall(r"[a-zA-Z]+", text.lower())
    if not words:
        return None
    if len(words) == 1 and words[0] in {"stop", "ok", "okay", "yes", "no"}:
        return None
    hits = sum(1 for w in words if w in _HINGLISH)
    en_hits = sum(1 for w in words if w in _EN_HINTS)
    # "hi" / "ke" alone are weak signals; require a clear lead over English cues.
    strong = sum(1 for w in words if w in _HINGLISH and w not in {"hi", "ke", "ka", "ki", "ko", "aa", "log", "tum", "bhai", "ji"})
    if strong >= 1 and hits >= en_hits:
        return "hinglish"
    if hits >= 2 and hits > en_hits:
        return "hinglish"
    return "en"


def initial_language(preferred: str | None, city: str | None) -> str:
    """Language for the first outbound message, before the customer has written anything."""
    if preferred in LANGS:
        return preferred  # type: ignore[return-value]
    if preferred in {"hi-Latn", "hinglish"}:
        return "hinglish"
    c = (city or "").strip().lower()
    if c in {"chennai", "coimbatore", "madurai", "trichy", "tiruchirappalli", "salem", "tirunelveli", "vellore"}:
        return "ta"
    if c in {"delhi", "new delhi", "lucknow", "patna", "jaipur", "kanpur", "varanasi", "noida", "gurugram", "gurgaon", "agra"}:
        return "hinglish"
    return "en"
