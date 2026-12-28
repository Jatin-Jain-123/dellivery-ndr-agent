# Dellivery NDR rescue agent

***Ops console token for reviewers: `ops_hKUHryBvnY_6-azcM71varThC4RTB5YI`. Open https://dellivery-ndr-agent-jjc8.onrender.com/ops and enter it in the login box, or open https://dellivery-ndr-agent-jjc8.onrender.com/ops#token=ops_hKUHryBvnY_6-azcM71varThC4RTB5YI directly. (Sandbox data only; a real deployment would keep this secret.)***

When a COD delivery fails (a non-delivery report, or NDR), this agent messages the customer in English, Hinglish, Hindi or Tamil. It gets one structured outcome:

- a new slot,
- a corrected address, with the pincode checked for serviceability,
- a switch to prepaid, or
- a confirmed return to origin (RTO).

It reads the outcome back to the customer, then writes it to the TMS exactly once and records it on a per-shipment timeline. The ops desk watches it all live and can take over any conversation.

- **Live:** https://dellivery-ndr-agent-jjc8.onrender.com/ops (ops console, behind a token shared with the submission; "New demo NDR" opens a customer chat). Free Render instance: the first request after idling takes ~30 s
- **Architecture:** [`ARCHITECTURE.md`](ARCHITECTURE.md) · **Discovery note (M1):** [`docs/discovery.md`](docs/discovery.md) · **TMS findings:** [`docs/tms-notes.md`](docs/tms-notes.md) · **Walkthrough prep:** [`docs/walkthrough.md`](docs/walkthrough.md)

```
pip install -r requirements.txt
cp .env.example .env               # set TMS_API_KEY and OPS_TOKEN; ANTHROPIC_API_KEY optional
EVAL_HOOKS_ENABLED=1 OPS_TOKEN=... TMS_API_KEY=... uvicorn app.main:app --port 8000
python -m pytest -q                # 169 tests, offline (fake TMS)
python -m evals.run_eval           # 300 labelled conversations
python -m evals.run_eval --faults  # same, with 20% TMS 500s + 20% lost write responses
```

## Feature status

| Feature | Status |
|---|---|
| TMS client: rate limit, retries with backoff, 429 `Retry-After`, pagination, idempotent writes (M2) | Done, tested against a fake TMS and the real sandbox |
| Conversation per failure reason in EN, Hinglish, Hindi, Tamil; one reminder; polite close (M3) | Done |
| Re-attempt, address (pincode + serviceability), prepaid link, RTO, each confirmed before writing (M4) | Done |
| Per-shipment timeline (agent events + live TMS events) (M4) | Done |
| Ops console: live list, filters, transcript, takeover, manual actions, metrics (M5) | Done, token-protected |
| PII masking for LLM and logs; no promises; STOP opt-out (M6) | Done |
| Eval harness with ₹ per rescue (G1) | Done: 100% on the 300 provided samples, rules-only and with Claude |
| Per-brand config (G2) | Done |
| Pincode serviceability check (bonus) | Done |
| Voice call for customers who never reply (bonus) | Done as a **simulation**: a keypad call rings in the customer's chat page, spoken by the browser's voice, writing through the same path (see below). No telephony provider is connected |
| Real WhatsApp channel | Not built; the web chat stands in |

## Architecture

Full description: [`ARCHITECTURE.md`](ARCHITECTURE.md).

```
            poll /v1/ndr (primary)            ┌────────────── ops console (/ops) ──────────────┐
 TMS ──────────────────────────► poller ──┐   │ live list · filters · transcript · timeline     │
     ◄── webhook (hint, re-read) ─────────┤   │ takeover/release · manual actions · metrics     │
                                          ▼   └───────────────▲───────────────────────────────────┘
 customer chat (/c/{token}) ──► agent (state machine per NDR) ─┴─► SQLite: conversations, messages,
 eval hooks (/api/eval/...) ──►   │  understand: rules ─► LLM (masked, no address text)      events (timeline),
                                  │  speak:      vetted templates × 4 languages              writebacks (ledger),
                                  │  validate:   dates, slot, pincode (+TMS serviceability)  opt_outs
                                  ▼
                        writeback.execute ──► TMS client (rate limit · retry+jitter · 429 Retry-After)
                        idempotency key = ndr:{id}:{action}:{sha256(payload)}  → reconcile by GET on doubt
```

| Module | Role |
|---|---|
| `app/tms.py` | Async TMS client: per-key sliding-window limiter (25/min), exponential backoff with full jitter on 5xx and network errors, `Retry-After` on 429, pagination iterator, `Idempotency-Key` on every write |
| `app/writeback.py` | Ledger row written **before** the first call; a repeat of the same outcome returns from the ledger; when retries run out or an unexpected 4xx comes back, it reads the shipment to confirm whether the write landed; otherwise parks the write for the background retrier. Before a *different* re-attempt is booked, a parked one is settled by reading the shipment: landed → hand to ops; not there → marked `superseded` and never retried |
| `app/agent.py` | Conversation state machine: opening by reason → collect → **read back and confirm** → write → done. It also handles the reminder, hand-off, STOP, abuse, discount requests, off-topic messages and human mode |
| `app/nlu_rules.py` / `nlu_llm.py` / `nlu.py` | Rules always run first: STOP (in every state, including human takeover), insults, discount requests, plain yes/no, and any message carrying address details. Rules discard days the customer rules out ("not tomorrow", "kal nahi", "நாளை வேண்டாம்") and tell a complaint with a request ("worst service, deliver tomorrow") from abuse. Claude (`claude-haiku-5-5`) handles the rest from **masked** text into a strict JSON schema; rules are the fallback when no key is set or a call fails, and the last failure is shown in the console |
| `app/templates.py` | Every customer-facing sentence, in en/hinglish/hi/ta (native script). The LLM never writes to the customer |
| `app/pii.py` | Reversible tokenisation (phones, names, emails, URLs, **every digit run**, and the conversation's known address text) before the LLM; messages with address details are not sent at all. The log filter masks phones and digits, including tracebacks; access logs drop chat tokens |
| `app/brands.py` + `config/brands.json` | Per-brand tone, allowed actions, languages (G2) |
| `evals/` | Fake TMS with the real sandbox's semantics plus fault injection; harness over `data/sample_conversations.jsonl` |

## Requirement map

| | Where |
|---|---|
| **M1** discovery | `docs/discovery.md` |
| **M2** TMS client | `app/tms.py`, `app/writeback.py`; tests `tests/test_tms_client.py` (5xx retry, no 4xx retry, 429, max attempts, lost response dedupe, pagination, limiter) |
| **M3** conversations | One opening and flow per reason code; replies in the customer's language, re-detected on every message; exactly one reminder, then a hand-off; polite close on refusal (RTO confirm, with "deliver" to undo) and on abuse |
| **M4** write-back + timeline | `writeback.execute`; `events` table plus the live TMS timeline, both shown in the console's Timeline tab and at `GET /api/ops/shipments/{awb}/timeline` |
| **M5** ops console | `/ops`, locked by `OPS_TOKEN` (fails closed without it; header only, never the URL): live list, filters (state, reason, language, outcome, bot/human, needs-ops, search), transcript, takeover/release, ops reply with a promise warning, manual actions through the same idempotent path, KPI tiles (contacted, replied, rescued %, RTO, median time to resolve from first message and from the failed attempt, ₹/rescue) and a breakdown by reason, language and brand |
| **M6** safety | PII masked in prompts and logs; templates only, plus a promise detector on ops messages; STOP → TMS `/opt-out` + local registry, checked before any new conversation (see *Opt-out scope*) |
| **G1** eval + cost | `evals/run_eval.py`: per-action and per-language accuracy, double writes, LLM ₹ per rescued shipment |
| **G2** brand config | `config/brands.json` (try "Demo Restricted Brand": no prepaid or RTO, en/hinglish only) |
| Bonus | Pincode serviceability (`GET /v1/pincodes`) before every address write; native Hindi and Tamil script replies |

## Test hooks (enabled by `EVAL_HOOKS_ENABLED=1`, otherwise 404)

```
POST /api/eval/conversations                 {"awb","tms_api_key"} → {"conversation_id","messages":[{"text"}]}
POST /api/eval/conversations/{id}/messages   {"text"}              → {"messages":[{"text"}]}   (after any TMS write)
POST /api/eval/conversations/{id}/no-reply   (extra) fires the silence timer: reminder, then hand-off
```

The `tms_api_key` passed in is used for that conversation's TMS calls. Each key gets its own rate limiter. The hooks need no ops token.

## Configuration that matters

| Variable | Meaning |
|---|---|
| `OPS_TOKEN` | Required for the console. Without it the ops API answers 401 (set `OPS_ALLOW_OPEN=1` only for local development). Open `/ops#token=...` once, or type it in the login box |
| `OPT_OUT_SCOPE` | `phone` (default): STOP blocks every shipment for that phone number within the TMS tenant, the right policy for real customers. `shipment`: only that shipment, matching the TMS's own per-shipment flag. **Use `shipment` on the sandbox**, where every test NDR shares one phone number. Opt-outs never cross tenants, and the TMS's `opted_out` flag is always honoured |
| `VOICE_ENABLED` | `1` (default): one automatic simulated call per silent customer, `VOICE_CALL_AFTER_REMINDER_S` (15 min) after the reminder and before the hand-off, only 09:00-21:00 IST. Ops can also ring any active conversation from the console |
| `POLL_ENABLED` | `1` starts conversations from the TMS feed: each pass scans from page 1 (oldest first, nearest to return), up to `POLL_MAX_NEW_PER_CYCLE` new conversations per `POLL_INTERVAL_S` |
| `ANTHROPIC_API_KEY`, `LLM_MODEL` | Optional understanding by Claude; default model `claude-haiku-5-5` |

## Simulated voice call (bonus)

For customers who don't answer the chat, the agent places a keypad call. No phone network is involved: the call rings inside the customer's chat page (`/c/{token}`), the browser speaks each prompt in the customer's language (en-IN, hi-IN, ta-IN voices) and shows it as a caption, and the customer answers on an on-screen keypad.

- **Menu:** 1 new delivery day → pick a day → pick a time → 1 to confirm; 2 pay online (COD orders); 3 return the order (only when the customer refused it); 4 fix the address (moves to the chat, where it's typed); 9 talk to our team; 8 stop all calls and messages; 0 repeat or go back.
- **Same guarantees as chat:** the same date and slot rules, the read-back before any write, the same idempotent write-back and double-booking guard, and the same opt-out. The written confirmation (and any payment link) also lands in the chat.
- **When:** automatically once, between the reminder and the hand-off, in calling hours; or from the console's **📞 Simulated call** button. A call rings for 60 s, then shows as missed. The graders' silence hook is unchanged (reminder, then hand-off).
- **Try it:** in `/ops`, click "New demo NDR", then "📞 Simulated call" on that conversation, and answer in the chat tab. Turn your sound on.

## Results

Accuracy below is on the 300 **provided** sample conversations, which the rules were tuned on; it is not a held-out score. The 169 tests add varied phrasings in all four languages beyond the samples.

| Run | Accuracy (300 conv.) | Double writes |
|---|---|---|
| rules-only, clean TMS | 100% | 0 |
| rules-only, 20% 5xx + 20% lost responses (seeds 1, 2, 3) | 100% | 0 |
| Claude (`claude-haiku-5-5`) + rules, clean TMS | 100% | 0 |

The same flows were also run against the real sandbox (`/v1/sandbox/ndr`): Hinglish reschedule, Tamil address with a bad then a good pincode, Hindi prepaid with a payment link, English "never ordered" RTO, and STOP. Each produced exactly one TMS event.

LLM cost: rules-only is ₹0. With the LLM on, 61% of the 484 customer turns in the samples skip the model (STOP, insults, plain yes/no, address details), leaving about 189 model calls for 183 rescues. Measured over all 300 with `python -m evals.run_eval --llm` on `claude-haiku-5-5`: ₹1.61 in total, **₹0.009 per rescued shipment** (183 rescues), against a target of under ₹10 and ₹150–200 saved per avoided return. Results: `evals/results/llm.json`.

## Known limits

- SQLite on a single instance. The free Render disk is ephemeral, so conversations reset on redeploy, and while the instance sleeps the reminder/hand-off timers and write-back retries pause. An always-on instance with Postgres is the production setup.
- The web chat stands in for WhatsApp; the channel is one adapter (`add_message` plus the poller).
- Cross-city address changes keep the shipment's city; only the pincode is validated.
- Rules NLU is tuned to the sample phrasing plus the tested variants; the LLM path covers open-ended phrasing, except in address messages, which stay local by design.
- A backlog of thousands of open NDRs cannot all be contacted within 30 minutes at the TMS's 30 requests/minute; steady-state arrivals can.
- Voice calls are simulated in the browser; a real provider (Exotel, Twilio) would replace the chat page with its webhook. Hindi and Tamil speech depends on the voices installed in the reviewer's browser; without one, the call shows the script on screen.

## AI usage log

| What | Tool | How it was used |
|---|---|---|
| Building the code, tests and docs | Claude Code (Claude Opus 5.5) | Pair-programming in the terminal: reading the pilot pack, probing the TMS sandbox, writing modules and tests, running the eval harness, and drafting the docs. Every change was run against the tests and the evals before it was kept |
| Code review | A separate Claude Code session | An independent audit of the finished build. It found five serious issues (shared opt-outs across sandbox NDRs, misread negated days, STOP gaps, an open console, a double-booking path) plus smaller ones, each with a failing regression test (`tests/test_audit_regressions.py`). All are fixed |
| Inside the product | Claude Haiku 5.5 (`claude-haiku-5-5`) via the Anthropic API | Reads customer messages into a fixed JSON schema (intent, day, slot). It never writes to customers, never sees phone numbers, names or address text, and can be switched off with no loss of accuracy on the samples |
| Decisions kept by the author | — | Scope, which outcomes to automate, the confirm-before-write rule, the privacy line on addresses, the opt-out policy, and what to submit |

