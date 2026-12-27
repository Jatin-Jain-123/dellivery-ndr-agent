"""PII handling.

Two jobs:
1. `mask_for_log` - irreversible masking for anything that goes to stdout/log files.
2. `Masker` - reversible tokenisation for text sent to the LLM. Phone numbers, emails,
   URLs, the customer's name and *every digit run* (house numbers, pincodes, flat numbers)
   are swapped for tokens like <N1>. The LLM returns tokens; we put the real values back
   locally. The LLM never sees a phone number, a pincode or a house number.
"""
from __future__ import annotations

import hashlib
import re

PHONE_RE = re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{9}(?!\d)")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
URL_RE = re.compile(r"https?://\S+")
DIGITS_RE = re.compile(r"\d+")


def phone_hash(phone: str | None) -> str:
    digits = re.sub(r"\D", "", phone or "")[-10:]
    return hashlib.sha256(f"dellivery:{digits}".encode()).hexdigest()[:24]


def mask_phone(phone: str | None) -> str:
    digits = re.sub(r"\D", "", phone or "")
    return ("X" * max(0, len(digits) - 4)) + digits[-4:] if digits else ""


def mask_for_log(text: str | None) -> str:
    if not text:
        return ""
    t = EMAIL_RE.sub("[EMAIL]", text)
    t = PHONE_RE.sub("[PHONE]", t)
    t = DIGITS_RE.sub(lambda m: "#" * len(m.group()), t)
    return t


class Masker:
    def __init__(self, names: list[str] | None = None, phrases: list[str] | None = None):
        self.map: dict[str, str] = {}
        self._rev: dict[str, str] = {}
        self._n = {"N": 0, "PHONE": 0, "EMAIL": 0, "URL": 0, "NAME": 0, "ADDR": 0}
        self.names = [n for n in (names or []) if n and len(n) >= 3]
        # known address text (street line, landmark) for this conversation; longest first so parts don't split it
        self.phrases = sorted({p.strip() for p in (phrases or []) if p and len(p.strip()) >= 3}, key=len, reverse=True)

    def _tok(self, kind: str, value: str) -> str:
        if value in self._rev:
            return self._rev[value]
        self._n[kind] += 1
        tok = f"<{kind}{self._n[kind]}>"
        self.map[tok] = value
        self._rev[value] = tok
        return tok

    def mask(self, text: str) -> str:
        if not text:
            return text
        t = text
        for phrase in self.phrases:
            t = re.sub(re.escape(phrase), lambda m: self._tok("ADDR", m.group()), t, flags=re.I)
        t = URL_RE.sub(lambda m: self._tok("URL", m.group()), t)
        t = EMAIL_RE.sub(lambda m: self._tok("EMAIL", m.group()), t)
        t = PHONE_RE.sub(lambda m: self._tok("PHONE", m.group()), t)
        for name in self.names:
            for part in {name, *name.split()}:
                if len(part) >= 3:
                    t = re.sub(rf"\b{re.escape(part)}\b", lambda m: self._tok("NAME", m.group()), t, flags=re.I)
        t = re.sub(r"(?<![<A-Z])\d+", lambda m: self._tok("N", m.group()), t)
        return t

    def unmask(self, value):
        if isinstance(value, str):
            return re.sub(r"<(?:N|PHONE|EMAIL|URL|NAME|ADDR)\d+>", lambda m: self.map.get(m.group(), m.group()), value)
        if isinstance(value, dict):
            return {k: self.unmask(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.unmask(v) for v in value]
        return value
