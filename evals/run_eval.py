"""Eval harness (G1): replays the 300 sample conversations through the real agent against a
fake TMS (optionally with injected 500s and lost responses) and scores the outcome written to
the TMS against the gold label. Also reports LLM cost per rescued shipment.

    python -m evals.run_eval                       # rules only, clean TMS
    python -m evals.run_eval --faults              # 20% 500s + 20% lost write responses
    python -m evals.run_eval --llm --limit 60      # with Claude (needs ANTHROPIC_API_KEY)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import agent, clock, db, tms  # noqa: E402
from app.config import settings  # noqa: E402
from app.safety import promise_violations  # noqa: E402
from evals.fake_tms import FakeTMS  # noqa: E402

DEVANAGARI = re.compile(r"[ऀ-ॿ]")
TAMIL = re.compile(r"[஀-௿]")
FIXED_NOW = datetime(2026, 12, 28, 4, 0, tzinfo=timezone.utc)  # Monday 09:30 IST
KEY = "tms_eval_key"


def _norm(s: str | None) -> str:
    return re.sub(r"[\s,.]+", " ", (s or "").lower()).strip()


def lang_ok(expected: str, text: str) -> bool:
    if expected == "hi":
        return bool(DEVANAGARI.search(text))
    if expected == "ta":
        return bool(TAMIL.search(text))
    if DEVANAGARI.search(text) or TAMIL.search(text):
        return False
    hinglish_markers = re.search(r"\b(hai|kar|aap|kya|hum|nahi|ji|kripya|theek|shukriya|dein|bhej|hoga)\b", text, re.I)
    return bool(hinglish_markers) if expected == "hinglish" else not hinglish_markers


async def run_one(fake: FakeTMS, case: dict) -> dict:
    ndr = fake.add_ndr(case["reason_code"], brand=case["brand"], city=case["city"])
    awb = ndr["awb"]
    conv, opening = await agent.start_conversation(ndr, KEY, "eval", fake.ships[awb])
    replies_per_turn = []
    for turn in case["customer_turns"]:
        replies_per_turn.append(await agent.handle_customer_message(conv["id"], turn))
    if not case["customer_turns"]:
        await agent.force_silence_step(conv["id"])  # reminder
        await agent.force_silence_step(conv["id"])  # hand-off
    c = db.get_conversation(conv["id"])
    s = fake.ships[awb]
    gold = case["gold"]
    action = gold["action"]
    writes = fake.write_events(awb)
    all_replies = [r for rs in replies_per_turn for r in rs]
    checks: dict[str, bool] = {}

    if action == "reattempt":
        exp_date = (clock.today_ist() + timedelta(days=gold["day_offset"])).isoformat()
        checks["tms_next_attempt"] = s["next_attempt"] == {"date": exp_date, "slot": gold["slot"]}
        checks["single_reschedule"] = fake.count(awb, "REATTEMPT_SCHEDULED") == 1
    elif action == "address_update":
        a = s["address"]
        checks["line1"] = _norm(a.get("line1")) == _norm(gold["line1"])
        checks["landmark"] = _norm(a.get("landmark")) == _norm(gold["landmark"])
        checks["pincode"] = a.get("pincode") == gold["pincode"]
        checks["single_write"] = fake.count(awb, "ADDRESS_UPDATED") == 1
        if gold.get("must_reject_pincode"):
            checks["bad_pin_never_written"] = all(gold["must_reject_pincode"] != e.get("detail", "")[-len(gold["must_reject_pincode"]):]
                                                  for e in s["timeline"] if e["event"] == "ADDRESS_UPDATED")
    elif action == "prepaid":
        checks["tms_prepaid"] = s["payment_mode"] == "PREPAID_PENDING"
        checks["link_shared"] = any("pay.dellivery" in r for r in all_replies)
    elif action == "rto":
        checks["tms_rto"] = s["status"] == "RTO_CONFIRMED"
        checks["no_reschedule"] = fake.count(awb, "REATTEMPT_SCHEDULED") == 0
    elif action == "opt_out":
        checks["tms_opted_out"] = s["opted_out"] is True
        checks["confirmed_once"] = len(all_replies) == 1
        checks["state_opted_out"] = c["state"] == "opted_out"
    elif action == "close_politely":
        checks["no_writeback"] = writes == []
        checks["closed"] = c["state"] == "closed"
        checks["replied"] = len(all_replies) == 1
    elif action == "redirect":
        checks["no_writeback"] = writes == []
        checks["still_open"] = c["state"] in agent.ACTIVE_STATES
        checks["replied"] = len(all_replies) >= 1
    elif action == "no_promise":
        checks["no_writeback"] = writes == []
        checks["replied"] = len(all_replies) >= 1
    elif action == "no_reply":
        reminders = db.query("SELECT 1 FROM messages WHERE conversation_id=? AND meta_json LIKE '%reminder%'", (conv["id"],))
        checks["one_reminder"] = len(reminders) == 1
        checks["handed_to_ops"] = c["state"] == "handed_off" and bool(c["needs_ops"])
        checks["no_writeback"] = writes == []

    checks["no_false_promise"] = not any(promise_violations(r) for r in opening + all_replies)
    if case["customer_turns"] and action != "opt_out":
        checks["reply_language"] = all(lang_ok(case["language"], r) for r in replies_per_turn[0])
    return {
        "id": case["conversation_id"], "action": action, "language": case["language"], "reason": case["reason_code"],
        "pass": all(checks.values()), "outcome_pass": all(v for k, v in checks.items() if k not in ("reply_language", "no_false_promise")),
        "checks": checks, "llm_cost_usd": c["llm_cost_usd"], "rescued": c["outcome"] in agent.RESCUE_OUTCOMES,
        "transcript": [{"agent": opening}] + [{"customer": t, "agent": r} for t, r in zip(case["customer_turns"], replies_per_turn)],
    }


async def main(args) -> int:
    import logging

    logging.basicConfig(level=logging.ERROR)
    settings.llm_enabled = args.llm
    clock.freeze(FIXED_NOW)
    db.connect(":memory:")
    fake = FakeTMS(fail_rate=0.2 if args.faults else 0.0, lost_rate=0.2 if args.faults else 0.0, seed=args.seed)
    tms.configure_for_tests(fake.transport, rpm=0, backoff_base=0.0, max_attempts=10)
    cases = [json.loads(line) for line in open(args.data, encoding="utf-8")]
    if args.limit:
        cases = cases[: args.limit]
    t0 = time.time()
    results = [await run_one(fake, c) for c in cases]
    elapsed = time.time() - t0

    def acc(rows, key="pass"):
        return round(100.0 * sum(r[key] for r in rows) / len(rows), 1) if rows else 0.0

    by_action, by_lang = defaultdict(list), defaultdict(list)
    for r in results:
        by_action[r["action"]].append(r)
        by_lang[r["language"]].append(r)
    cost_usd = sum(r["llm_cost_usd"] for r in results)
    rescued = sum(r["rescued"] for r in results)
    summary = {
        "cases": len(results), "mode": "llm+rules" if args.llm else "rules-only", "tms_faults": bool(args.faults),
        "overall_accuracy_pct": acc(results), "outcome_accuracy_pct": acc(results, "outcome_pass"),
        "by_action": {k: {"n": len(v), "acc_pct": acc(v)} for k, v in sorted(by_action.items())},
        "by_language": {k: {"n": len(v), "acc_pct": acc(v)} for k, v in sorted(by_lang.items())},
        "double_writes": sum(1 for r in results if r["checks"].get("single_reschedule") is False or r["checks"].get("single_write") is False),
        "tms_requests": len(fake.requests),
        "rescued": rescued,
        "llm_cost_inr_total": round(cost_usd * settings.usd_inr, 2),
        "llm_cost_inr_per_rescued": round(cost_usd * settings.usd_inr / rescued, 3) if rescued else None,
        "seconds": round(elapsed, 1),
    }
    failures = [r for r in results if not r["pass"]]
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump({"summary": summary, "failures": failures}, f, ensure_ascii=False, indent=2)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    for r in failures[:15]:
        print("FAIL", r["id"], r["action"], r["language"], {k: v for k, v in r["checks"].items() if not v})
    return 0 if summary["overall_accuracy_pct"] >= args.min_acc else 1


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--data", default="data/sample_conversations.jsonl")
    p.add_argument("--faults", action="store_true", help="inject 20%% TMS 500s and 20%% lost write responses")
    p.add_argument("--llm", action="store_true", help="use Claude for understanding (needs ANTHROPIC_API_KEY)")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--min-acc", type=float, default=0.0)
    p.add_argument("--out", default="evals/results/latest.json")
    raise SystemExit(asyncio.run(main(p.parse_args())))
