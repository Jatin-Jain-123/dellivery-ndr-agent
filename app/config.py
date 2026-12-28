"""Runtime configuration, read once from environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _bool(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


@dataclass
class Settings:
    # TMS
    tms_base_url: str = field(default_factory=lambda: os.getenv("TMS_BASE_URL", "https://d2fx6o52qv8n2b.cloudfront.net").rstrip("/"))
    tms_api_key: str = field(default_factory=lambda: os.getenv("TMS_API_KEY", ""))  # key used by poller / ops console
    tms_rpm: int = field(default_factory=lambda: _int("TMS_RPM", 25))  # headroom under the 30/min limit (graders share the key)
    tms_timeout_s: float = field(default_factory=lambda: _float("TMS_TIMEOUT_S", 15.0))
    tms_max_attempts: int = field(default_factory=lambda: _int("TMS_MAX_ATTEMPTS", 7))
    tms_backoff_base_s: float = field(default_factory=lambda: _float("TMS_BACKOFF_BASE_S", 0.5))
    tms_backoff_cap_s: float = field(default_factory=lambda: _float("TMS_BACKOFF_CAP_S", 8.0))

    # Feature flags
    eval_hooks_enabled: bool = field(default_factory=lambda: _bool("EVAL_HOOKS_ENABLED", False))
    poll_enabled: bool = field(default_factory=lambda: _bool("POLL_ENABLED", False))
    poll_interval_s: int = field(default_factory=lambda: _int("POLL_INTERVAL_S", 120))
    poll_max_new_per_cycle: int = field(default_factory=lambda: _int("POLL_MAX_NEW_PER_CYCLE", 25))
    public_base_url: str = field(default_factory=lambda: os.getenv("PUBLIC_BASE_URL", "").rstrip("/"))
    register_webhook: bool = field(default_factory=lambda: _bool("REGISTER_WEBHOOK", False))

    # Conversation timing
    reminder_after_s: int = field(default_factory=lambda: _int("REMINDER_AFTER_S", 30 * 60))
    handoff_after_reminder_s: int = field(default_factory=lambda: _int("HANDOFF_AFTER_REMINDER_S", 60 * 60))
    tick_interval_s: int = field(default_factory=lambda: _int("TICK_INTERVAL_S", 15))

    # Simulated voice call (keypad IVR in the customer's chat page; no telephony provider)
    voice_enabled: bool = field(default_factory=lambda: _bool("VOICE_ENABLED", True))
    voice_call_after_reminder_s: int = field(default_factory=lambda: _int("VOICE_CALL_AFTER_REMINDER_S", 15 * 60))
    voice_ring_s: int = field(default_factory=lambda: _int("VOICE_RING_S", 60))
    voice_hours_start: int = field(default_factory=lambda: _int("VOICE_HOURS_START", 9))   # IST; automatic calls only
    voice_hours_end: int = field(default_factory=lambda: _int("VOICE_HOURS_END", 21))

    # LLM
    llm_enabled: bool = field(default_factory=lambda: _bool("LLM_ENABLED", True))
    llm_model: str = field(default_factory=lambda: os.getenv("LLM_MODEL", "claude-haiku-5-5"))
    llm_effort: str = field(default_factory=lambda: os.getenv("LLM_EFFORT", "low"))
    llm_timeout_s: float = field(default_factory=lambda: _float("LLM_TIMEOUT_S", 30.0))
    usd_inr: float = field(default_factory=lambda: _float("USD_INR", 88.0))

    # Misc
    db_path: str = field(default_factory=lambda: os.getenv("DB_PATH", "data/app.db"))
    brands_path: str = field(default_factory=lambda: os.getenv("BRANDS_PATH", "config/brands.json"))
    ops_contact: str = field(default_factory=lambda: os.getenv("OPS_CONTACT", "support@dellivery.example"))
    ops_token: str = field(default_factory=lambda: os.getenv("OPS_TOKEN", ""))  # shared secret for the ops console/API
    # Without OPS_TOKEN the ops API refuses every request, unless this local-development flag is on.
    ops_allow_open: bool = field(default_factory=lambda: _bool("OPS_ALLOW_OPEN", False))
    # Opt-out scope. "phone": STOP blocks every shipment for that phone number within the TMS tenant
    # (right for real customers). "shipment": STOP blocks only that shipment, matching the TMS's own
    # per-shipment flag (use on the sandbox, where every test NDR shares one phone number).
    opt_out_scope: str = field(default_factory=lambda: os.getenv("OPT_OUT_SCOPE", "phone").strip().lower())


settings = Settings()

# USD per million tokens (input, output). Used for the cost-per-rescue metric.
MODEL_PRICES_USD_PER_MTOK = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),
}
