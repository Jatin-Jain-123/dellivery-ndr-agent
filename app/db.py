"""SQLite persistence. Small and synchronous on purpose: every call is a few ms."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from typing import Any

from . import clock
from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS tms_keys (
    ref TEXT PRIMARY KEY,
    api_key TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    token TEXT UNIQUE NOT NULL,
    ndr_id TEXT NOT NULL,
    awb TEXT NOT NULL,
    brand TEXT,
    reason_code TEXT,
    courier_remark TEXT,
    attempt_no INTEGER,
    attempted_at TEXT,
    payment_mode TEXT,
    cod_amount REAL,
    customer_name TEXT,
    phone_masked TEXT,
    phone_hash TEXT,
    city TEXT,
    address_json TEXT,
    items_json TEXT,
    tms_key_ref TEXT,
    language TEXT,
    state TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'agent',
    outcome TEXT,
    outcome_json TEXT,
    pending_json TEXT,
    draft_json TEXT,
    unclear_count INTEGER NOT NULL DEFAULT 0,
    needs_ops INTEGER NOT NULL DEFAULT 0,
    handoff_reason TEXT,
    reminder_sent_at TEXT,
    source TEXT,
    created_at TEXT NOT NULL,
    last_customer_at TEXT,
    last_agent_at TEXT,
    resolved_at TEXT,
    llm_calls INTEGER NOT NULL DEFAULT 0,
    llm_cost_usd REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_conv_awb ON conversations(awb);
CREATE INDEX IF NOT EXISTS ix_conv_ndr ON conversations(ndr_id);
CREATE INDEX IF NOT EXISTS ix_conv_state ON conversations(state);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    direction TEXT NOT NULL,
    sender TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    meta_json TEXT
);
CREATE INDEX IF NOT EXISTS ix_msg_conv ON messages(conversation_id, id);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    awb TEXT NOT NULL,
    conversation_id TEXT,
    type TEXT NOT NULL,
    detail_json TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_evt_awb ON events(awb, id);
CREATE TABLE IF NOT EXISTS writebacks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    ndr_id TEXT NOT NULL,
    awb TEXT NOT NULL,
    action TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    idem_key TEXT UNIQUE NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    response_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_wb_ndr ON writebacks(ndr_id, action);
DROP TABLE IF EXISTS optouts;
CREATE TABLE IF NOT EXISTS opt_outs (
    tms_key_ref TEXT NOT NULL,
    phone_hash TEXT NOT NULL,
    awb TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (tms_key_ref, phone_hash, awb)
);
CREATE TABLE IF NOT EXISTS calls (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    awb TEXT NOT NULL,
    status TEXT NOT NULL,
    step TEXT,
    ctx_json TEXT,
    placed_by TEXT,
    outcome TEXT,
    created_at TEXT NOT NULL,
    answered_at TEXT,
    ended_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_calls_conv ON calls(conversation_id, created_at);
CREATE TABLE IF NOT EXISTS seen_ndrs (
    tms_key_ref TEXT NOT NULL,
    ndr_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (tms_key_ref, ndr_id)
);
"""

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None


def connect(path: str | None = None) -> sqlite3.Connection:
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
        path = path or settings.db_path
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        _conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        _conn.row_factory = sqlite3.Row
        if path != ":memory:":
            _conn.execute("PRAGMA journal_mode=WAL")
        _conn.executescript(SCHEMA)
        return _conn


def conn() -> sqlite3.Connection:
    if _conn is None:
        connect()
    assert _conn is not None
    return _conn


def execute(sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
    with _lock:
        return conn().execute(sql, params)


def query(sql: str, params: tuple | dict = ()) -> list[dict]:
    with _lock:
        return [dict(r) for r in conn().execute(sql, params).fetchall()]


def query_one(sql: str, params: tuple | dict = ()) -> dict | None:
    rows = query(sql, params)
    return rows[0] if rows else None


def dumps(v: Any) -> str | None:
    return None if v is None else json.dumps(v, ensure_ascii=False)


def loads(s: str | None) -> Any:
    return None if s in (None, "") else json.loads(s)


# ---- helpers -------------------------------------------------------------

def add_event(awb: str, type_: str, detail: dict | None = None, conversation_id: str | None = None) -> None:
    execute(
        "INSERT INTO events(awb, conversation_id, type, detail_json, created_at) VALUES (?,?,?,?,?)",
        (awb, conversation_id, type_, dumps(detail or {}), clock.iso()),
    )


def add_message(conversation_id: str, direction: str, sender: str, text: str, meta: dict | None = None) -> int:
    cur = execute(
        "INSERT INTO messages(conversation_id, direction, sender, text, created_at, meta_json) VALUES (?,?,?,?,?,?)",
        (conversation_id, direction, sender, text, clock.iso(), dumps(meta)),
    )
    return int(cur.lastrowid)


def update_conversation(conv_id: str, **fields: Any) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    execute(f"UPDATE conversations SET {cols} WHERE id=?", (*fields.values(), conv_id))


def get_conversation(conv_id: str) -> dict | None:
    return query_one("SELECT * FROM conversations WHERE id=?", (conv_id,))
