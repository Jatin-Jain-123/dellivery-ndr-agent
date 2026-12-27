# Dellivery NDR rescue agent

When a COD delivery fails (a non-delivery report, or NDR), this agent messages the customer in English, Hinglish, Hindi or Tamil. It gets one structured outcome:

- a new slot,
- a corrected address, with the pincode checked for serviceability,
- a switch to prepaid, or
- a confirmed return to origin (RTO).

It reads the outcome back to the customer, then writes it to the TMS exactly once and records it on a per-shipment timeline. The ops desk watches it all live and can take over any conversation.

- **Live:** https://dellivery-ndr-agent-jjc8.onrender.com/ops (ops console; "New demo NDR" opens a customer chat). Free Render instance: the first request after idling takes ~30 s
- **Discovery note (M1):** [`docs/discovery.md`](docs/discovery.md) · **TMS findings:** [`docs/tms-notes.md`](docs/tms-notes.md) · **Walkthrough prep:** [`docs/walkthrough.md`](docs/walkthrough.md)

```
pip install -r requirements.txt
cp .env.example .env               # set TMS_API_KEY; ANTHROPIC_API_KEY optional
EVAL_HOOKS_ENABLED=1 TMS_API_KEY=... uvicorn app.main:app --port 8000
python -m pytest -q                # 30 tests, offline (fake TMS)
python -m evals.run_eval           # 300 labelled conversations
python -m evals.run_eval --faults  # same, with 20% TMS 500s + 20% lost write responses
```

## Architecture

```
            poll /v1/ndr (primary)            ┌────────────── ops console (/ops) ──────────────┐
 TMS ──────────────────────────► poller ──┐   │ live list · filters · transcript · timeline     │
     ◄── webhook (hint, re-read) ─────────┤   │ takeover/release · manual actions · metrics     │
                                          ▼   └───────────────▲───────────────────────────────────┘
 customer chat (/c/{token}) ──► agent (state machine per NDR) ─┴─► SQLite: conversations, messages,
 eval hooks (/api/eval/...) ──►   │  understand: rules ─► LLM (masked text, JSON schema)      events (timeline),
                                  │  speak:      vetted templates × 4 languages              writebacks (ledger),
                                  │  validate:   dates, slot, pincode (+TMS serviceability)  optouts
                                  ▼
                        writeback.execute ──► TMS client (rate limit · retry+jitter · 429 Retry-After)
                        idempotency key = ndr:{id}:{action}:{sha256(payload)}  → reconcile by GET on doubt
```

| Module | Role |
|---|---|
| `app/tms.py` | Async TMS client: per-key sliding-window limiter (25/min), exponential backoff with full jitter on 5xx and network errors, `Retry-After` on 429, pagination iterator, `Idempotency-Key` on every write |
| `app/writeback.py` | Ledger row written **before** the first call; a repeat of the same outcome returns from the ledger; when retries run out or an unexpected 4xx comes back, it reads the shipment to confirm whether the write landed; otherwise parks the write for the background retrier |
| `app/agent.py` | Conversation state machine: opening by reason → collect → **read back and confirm** → write → done. It also handles the reminder, hand-off, STOP, abuse, discount requests, off-topic messages and human mode |
| `app/nlu_rules.py` / `nlu_llm.py` / `nlu.py` | Rules always run first (STOP, abuse, discount, plain yes/no). Claude extracts intent, date and address into a strict JSON schema from **masked** text, and rules are the fallback when no API key is set or the call fails |
| `app/templates.py` | Every customer-facing sentence, in en/hinglish/hi/ta (native script). The LLM never writes to the customer |
| `app/pii.py` | Reversible tokenisation (phones, names, emails, URLs, **every digit run**) before the LLM; log filter masks phones and digits |
| `app/brands.py` + `config/brands.json` | Per-brand tone, allowed actions, languages (G2) |
| `evals/` | Fake TMS with the real sandbox's semantics plus fault injection; harness over `data/sample_conversations.jsonl` |

## Requirement map

| | Where |
|---|---|
| **M1** discovery | `docs/discovery.md` |
| **M2** TMS client | `app/tms.py`, `app/writeback.py`; tests `tests/test_tms_client.py` (5xx retry, no 4xx retry, 429, max attempts, lost response dedupe, pagination, limiter) |
| **M3** conversations | One opening and flow per reason code; replies in the customer's language, re-detected on every message; exactly one reminder, then a hand-off; polite close on refusal (RTO confirm, with "deliver" to undo) and on abuse |
| **M4** write-back + timeline | `writeback.execute`; `events` table plus the live TMS timeline, both shown in the console's Timeline tab and at `GET /api/ops/shipments/{awb}/timeline` |
| **M5** ops console | `/ops`: live list, filters (state, reason, language, outcome, bot/human, needs-ops, search), transcript, takeover/release, ops reply with a promise warning, manual actions through the same idempotent path, KPI tiles (contacted, replied, rescued %, RTO, median time to resolve, ₹/rescue) and a breakdown by reason, language and brand |
| **M6** safety | PII masked in prompts and logs; templates only, plus a promise detector on ops messages; STOP → TMS `/opt-out` + local phone-hash registry, checked before any new conversation |
| **G1** eval + cost | `evals/run_eval.py`: per-action and per-language accuracy, double writes, LLM ₹ per rescued shipment |
| **G2** brand config | `config/brands.json` (try "Demo Restricted Brand": no prepaid or RTO, en/hinglish only) |
| Bonus | Pincode serviceability (`GET /v1/pincodes`) before every address write; native Hindi and Tamil script replies |

## Test hooks (enabled by `EVAL_HOOKS_ENABLED=1`, otherwise 404)

```
POST /api/eval/conversations                 {"awb","tms_api_key"} → {"conversation_id","messages":[{"text"}]}
POST /api/eval/conversations/{id}/messages   {"text"}              → {"messages":[{"text"}]}   (after any TMS write)
POST /api/eval/conversations/{id}/no-reply   (extra) fires the silence timer: reminder, then hand-off
```

The `tms_api_key` passed in is used for that conversation's TMS calls. Each key gets its own rate limiter.

## Results

| Run | Accuracy (300 conv.) | Double writes | TMS requests |
|---|---|---|---|
| rules-only, clean TMS | 100% | 0 | 279 |
| rules-only, 20% 5xx + 20% lost responses | 100% | 0 | 408 |

The same flows were also run against the real sandbox (`/v1/sandbox/ndr`): Hinglish reschedule, Tamil address with a bad then a good pincode, Hindi prepaid with a payment link, English "never ordered" RTO, and STOP. Each produced exactly one TMS event.

LLM cost: rules-only is ₹0. With the LLM on, 49% of the 499 customer turns in the samples still skip the model (STOP, abuse, plain "yes/no" confirmations), so there are about 255 model calls for 183 rescues. Run `python -m evals.run_eval --llm` with a key to measure ₹/rescue; `LLM_MODEL=claude-haiku-5-5` cuts it roughly 40×.

## Known limits

- SQLite on a single instance. The free Render disk is ephemeral, so conversations reset on redeploy. Postgres is the production swap.
- The web chat stands in for WhatsApp; the channel is one adapter (`add_message` plus the poller).
- Cross-city address changes keep the shipment's city; only the pincode is validated.
- Rules NLU is tuned to the sample phrasing; the LLM path covers open-ended phrasing.
