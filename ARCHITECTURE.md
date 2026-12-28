# Architecture

One FastAPI service (Python 3.11) with SQLite, a background loop, and two static pages. It sits between the Dellivery TMS and the customer. It pulls failed COD deliveries (NDRs) from the TMS, talks to the customer in their language, and writes one confirmed outcome back to the TMS.

```
            poll /v1/ndr (primary)              ┌────────────── ops console (/ops) ───────────────┐
 TMS ──────────────────────────► poller ──┐     │ live list · filters · transcript · timeline      │
     ◄── webhook (hint, re-read) ─────────┤     │ takeover/release · manual actions · metrics      │
                                          ▼     └────────────────▲─────────────────────────────────┘
 customer chat (/c/{token}) ──► agent: one state machine per NDR ─┴─► SQLite
 grader hooks (/api/eval/...) ─►  │ understand  rules first, then Claude on masked text
                                  │ speak       vetted templates × 4 languages (never the LLM)
                                  │ validate    date window, slot, pincode (+ TMS serviceability)
                                  ▼
                        writeback.execute ──► TMS client (rate limit · retry + jitter · 429 Retry-After)
                        Idempotency-Key = ndr:{id}:{action}:{sha256(payload)} · reconcile by reading the shipment
```

## Request flows

**1. An NDR arrives.** `poller.poll_once` scans `GET /v1/ndr?status=open` from page 1 each cycle, oldest first, so items that shift pages as others close are never skipped. A webhook only hints: the NDR is re-read by AWB. `ingest` reads the shipment first. If the customer opted out (TMS flag or local registry), or the shipment is already returned or delivered, no message is sent. Otherwise `agent.start_conversation` sends an opening built for the failure reason. The NDR is marked seen only after the conversation exists, so a failure is retried on the next cycle. The grader hook `POST /api/eval/conversations` enters at the same point.

**2. The customer replies.** `agent.handle_customer_message` takes a per-conversation lock and stores the message, then:
1. **STOP** wins in every state and mode, human takeover included. It is checked by rules, never by a model.
2. In **human mode** the bot stays silent and flags the conversation for ops.
3. Otherwise `nlu.understand` produces an `Interp` (intents, day, slot, address parts), and `_respond` routes it. The routes are: abuse → polite close; discount ask → a fixed "can't offer" reply; refusal → RTO proposal; prepaid → proposal; address → address flow (format check plus `GET /v1/pincodes`); day or slot → schedule flow (today to +3 days, no Sundays, no window that has already passed); anything else → redirect, with a hand-off after 3 tries.

Every outcome is **read back and confirmed** (`awaiting_confirmation`) before anything is written.

**3. The customer confirms.** `_execute` re-validates, then calls `writeback.execute`. The message endpoint returns only after the write has finished or been parked. That is what the graders' hook requires.

**4. Silence.** `agent.tick` runs every 15 s. It sends exactly one reminder, hands off to ops after a further hour, and retries parked writes with the same key. In between, `voice.tick` places one simulated call (15 minutes after the reminder, 09:00-21:00 IST only) and marks calls nobody answered within 60 s as missed.

**5. A simulated call** (`app/voice.py`). The call rings in the customer's chat page, which speaks each prompt with the browser's own voice; the customer answers on a keypad. The call has its own small state machine (`menu → day → slot → confirm`, plus prepaid, RTO, address, team and STOP branches). A confirmation calls the same `agent._execute` as chat, so the date rules, idempotency key and double-booking guard are shared. Answering a call is not a chat reply: if the call ends without an outcome, the hand-off timer still runs. A real provider would replace the page with its webhook and keep this state machine.

## Conversation states

`awaiting_reply → collecting → awaiting_confirmation → completed`, with side exits `closed` (abuse), `handed_off` (no reply, repeated confusion, stuck write, a change after completion) and `opted_out` (final: nothing is ever sent again). `mode` is `agent` or `human`, independent of state.

## Understanding (`nlu_rules.py`, `nlu_llm.py`, `nlu.py`)

- **Rules always run.** They decide STOP, insults versus complaints-with-a-request, discount asks, plain yes/no, and every message with address details. Address messages are never sent to the LLM, for privacy. Rules also discard days the customer rules out ("not tomorrow", "kal nahi", "नहीं", "வேண்டாம்"). The last day they did not rule out wins.
- **Claude** (`claude-haiku-5-5`, structured JSON-schema output, low effort) handles everything else when a key is set. Its input is masked first:
  - phones, names, emails, URLs, every digit run and the conversation's known address text become tokens such as `<N1>` and `<ADDR1>`;
  - the tokens are restored locally after the call.

  Rules-detected insults and STOP are added on top, and the rules are the fallback when a call fails. The last failure is shown on `/healthz` and in the console.
- The model only **reads**. Every customer-facing sentence is a template (`templates.py`, en, Hinglish, Hindi and Tamil in native script), so a refund or discount can never be promised.

## Write-back and idempotency (`writeback.py`, `tms.py`)

- **Deterministic key** per (NDR, action, payload minus note), written to the `writebacks` ledger **before** the first HTTP call. A repeat confirmation returns from the ledger with no call.
- **TMS client:**
  - a per-key sliding-window limiter (25/min, under the TMS's 30);
  - exponential backoff with full jitter on 5xx and network errors, always with the same key;
  - `Retry-After` on 429, which doesn't count as an attempt;
  - 4xx errors are not retried.
- **Lost responses** (the write applied but the reply was lost): when retries run out, or an unexpected 4xx comes back, the shipment is read. If the change is there, the write counts as succeeded. Otherwise it is parked as `retry_pending`, and the customer is told the team will confirm.
- **No double booking:** at most one automated re-attempt per NDR. Before a *different* slot is booked, a parked re-attempt is settled by reading the shipment. If it landed, the change goes to ops. If not, it is marked `superseded` and never retried.
- The TMS accepts a re-attempt even after `RTO_CONFIRMED`, so the agent guards that itself.

## Data model (SQLite, `db.py`)

| Table | Holds |
|---|---|
| `conversations` | one row per NDR conversation: state, mode, language, draft and pending outcome, masked phone + hash, timers, LLM cost |
| `messages` | every inbound and outbound message, with its sender: customer, agent, ops or system |
| `events` | the per-shipment **timeline**: what was understood, confirmations, each write attempt and its result |
| `writebacks` | the idempotency ledger: key, payload, status (`in_flight`, `succeeded`, `retry_pending`, `rejected`, `superseded`), attempts |
| `opt_outs` | STOP registry keyed by TMS tenant + phone hash + AWB; `OPT_OUT_SCOPE` decides whether a lookup matches by phone (real customers) or by shipment (sandbox, where test NDRs share a number) |
| `calls` | simulated calls: status (`ringing`, `in_progress`, `completed`, `missed`, `declined`, `ended`), IVR step and context, who placed it, outcome |
| `seen_ndrs`, `tms_keys` | intake dedupe per tenant; the tenant key for each conversation (grader keys stay per conversation) |

## Ops console and safety

- `/ops` is a vanilla HTML/JS page over `/api/ops/*`: list and filters, transcript, live TMS timeline beside the agent's own, write ledger, takeover/release, manual actions through the same idempotent path, and metrics (contacted, replied, rescued %, RTO, time to resolve, ₹ per rescue).
- **Auth fails closed.** Without `OPS_TOKEN` the API answers 401. The token travels only in the `X-Ops-Token` header and is compared in constant time.
- Ops messages are scanned for promise language (`safety.py`). Messaging an opted-out customer is blocked.
- Logs are masked (phones, emails, digits, tracebacks). Access logs drop customer chat tokens.
- The grader hooks (`routes/eval.py`) exist only when `EVAL_HOOKS_ENABLED=1` and need no ops token.

## Testing

- `tests/`: 169 offline tests against `evals/fake_tms.py`, which reproduces the real sandbox's behaviour. They cover the TMS client, end-to-end flows through the grader hooks, the audit regressions, and varied phrasings in all four languages.
- `evals/run_eval.py` replays the 300 labelled sample conversations. It scores the outcome, the no-promise rule and the reply language, and counts double writes and ₹ per rescue. Run it clean, with `--faults` (20% 5xx + 20% lost responses), or with `--llm`.

## Trade-offs

| Decision | Gave up | Got |
|---|---|---|
| Templates speak; the LLM only extracts | Free-flowing, personalised replies | No invented promises, wording legal can review, four reviewed languages, low cost |
| Rules first, Claude second | Some coverage of unusual phrasing in the rules-only mode | STOP, insults and confirmations never depend on a vendor; the agent still works with no key or during an outage |
| Address messages never reach the LLM | Model help on messy addresses | Street, building and landmark text stays out of third-party systems |
| Read back and confirm before every write | One extra message per rescue | The main defence against a wrong reschedule; "yes" always confirms something concrete |
| One automated re-attempt per NDR; later changes go to ops | Full self-service changes | No double-booked couriers |
| Polling as the source of truth, webhooks as hints | A little latency (2-minute cycle) | No lost NDRs when webhooks drop |
| Rescan from page 1 each poll | Some repeat reads | No NDR skipped as the open list shifts |
| SQLite, one process | Horizontal scale | Simple to run and inspect; per-conversation locks are enough at pilot volume |
| Simulated keypad call, not real telephony | Real phone reach | A working, testable voice fallback with no telephony account, no cost and no risk of ringing a real number (sandbox NDRs share one); keypad rather than speech recognition, so no customer audio leaves the device |
| Opt-out by phone in production, by shipment on the sandbox | One behaviour everywhere | Real customers are never re-contacted after STOP; sandbox test NDRs that share a phone number stay testable |

## Deliberate limits

- SQLite on one instance. Postgres is the production swap, and the free host's disk is temporary.
- A web chat stands in for WhatsApp. The channel is one adapter.
- Moves between cities keep the shipment's city; only the pincode is validated.
- Voice calls are simulated in the browser, not wired to a telephony provider. Hindi and Tamil speech needs the matching voice installed in the browser; otherwise the script is shown on screen.
