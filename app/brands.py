"""Per-brand configuration (G2): tone, allowed actions, languages."""
from __future__ import annotations

import json
import os
from functools import lru_cache

from .config import settings

DEFAULT = {
    "tone": "friendly",  # friendly | formal
    "allowed_actions": ["reattempt", "address_update", "prepaid", "rto"],
    "languages": ["en", "hi", "hinglish", "ta"],
    "fallback_language": "en",
}


@lru_cache(maxsize=1)
def _load() -> dict:
    path = settings.brands_path
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def get(brand: str | None) -> dict:
    data = _load()
    cfg = dict(DEFAULT)
    cfg.update(data.get("default", {}))
    if brand:
        cfg.update(data.get("brands", {}).get(brand, {}))
    return cfg


def allows(brand: str | None, action: str) -> bool:
    return action in get(brand)["allowed_actions"]


def language_for(brand: str | None, lang: str) -> str:
    cfg = get(brand)
    return lang if lang in cfg["languages"] else cfg["fallback_language"]


def reload() -> None:
    _load.cache_clear()
