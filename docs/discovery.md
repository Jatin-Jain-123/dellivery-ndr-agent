# Discovery note: NDR rescue pilot (Dellivery)

*FDE placement, 5 days. Sources: client brief (Ritu Malhotra), kick-off call (Ritu, Karan from the TMS team, Fatima from the NDR desk), the TMS sandbox (probed live), 2,000 NDR events and 300 sample conversations.*

## 1. Users and what each one needs

| User | Need | What it means for the build |
|---|---|---|
| **COD customer** (EN, Hinglish, Hindi script in UP/Bihar, Tamil in TN) | Fix the delivery in a minute, in their own language, without a phone call | WhatsApp-style chat; replies in their script; a one-tap "Yes" to confirm |
| **NDR desk** (40 agents, Gurugram; lead: Fatima) | Stop cold-calling from a spreadsheet; step in only where a human is needed | Live console, filters, **human takeover**, hand-off queue ("needs ops") |
| **Ops head** (Ritu) | Fewer RTOs, proof it worked, a cost story for finance | Metrics: contacted, rescued %, time to resolve, ₹ per rescue |
| **TMS team** (Karan) | "Don't break it", no double-booked couriers | Rate limit, retries, Idempotency-Key on every write, polling and not only webhooks |
| **Couriers** | The next run shows the correct slot and address | One clean write per outcome, read by the courier app |
| **Brands / Legal** | No unauthorised promises; no PII in third-party AI logs; STOP respected | Template-only replies; address messages understood locally, other PII tokenised before the LLM; opt-out endpoint + local registry |

## 2. Today's process (as-is)

Courier marks the NDR → TMS → desk exports a spreadsheet → agents phone customers. They reach **~35%**, often *after* the courier has already marked the parcel for return. Languages depend on who picks up. Outcomes are typed back by hand. Promises are ad hoc: last year a 10%-off offer was billed back to Dellivery. RTO on pilot brands is **31%**; each RTO costs the brand **₹150–200** in two-way freight.

## 3. Success metrics

**Business (4-week pilot, from the brief):** RTO rate on pilot brands 31% → **< 24%**; re-attempt success **> 70%**; median time to resolve **< 2 h**; every NDR contacted **within 30 min**.

**Agent / operational (what the console and eval harness report):**
- *Funnel:* contacted ÷ NDRs, reply rate, **rescued %** (re-attempt, address fixed or prepaid ÷ contacted), RTO confirmed, hand-off rate.
- *Quality:* outcome accuracy on labelled conversations (≥ 95%; 100% on the 300 provided samples, rules-only, also with 20% TMS 500s + 20% lost responses; the samples are not a held-out test); human audit of 50 conversations/day in week 1.
- *Guardrails (must be zero):* double-booked re-attempts, messages after STOP, refund/discount promises, phone numbers or addresses in LLM prompts or logs.
- *Unit economics:* ₹ per rescued shipment (LLM + messaging) < ₹10, against ₹150–200 saved per avoided RTO.

*Causality:* hold out ~10% of NDRs on today's desk process, so the RTO delta is measured rather than assumed.

## 4. Scope

**In (built):** intake by polling (primary; webhooks drop events) plus webhook; a conversation per failure reason in EN, Hinglish, Hindi and Tamil script; structured outcomes (slot today to +3 days, no Sundays, morning/afternoon/evening; corrected address with pincode format and serviceability checks; landmark; switch to prepaid with the TMS payment link; confirmed RTO), each read back and confirmed before the write. One reminder then hand-off; polite close on abuse; redirect when off-topic; a fixed "can't offer discounts" reply; STOP → TMS opt-out + local registry. Ops console with filters, transcript, timeline, takeover, manual actions and metrics. Per-brand tone, actions and languages; eval harness with ₹ per rescue.

**Out (deliberately):** real WhatsApp BSP onboarding (the web chat stands in; the channel is one adapter); real outbound voice (a simulated keypad call is built as the fallback); payments (TMS-owned); refunds and disputes; courier-app changes; prepaid-order NDRs; cross-city moves (only the pincode is checked); ML prioritisation of whom to contact first.

## 5. Key design decisions (trade-offs)

1. **Templates speak; the model only listens.** The LLM extracts intent, day and slot into a JSON schema (address messages are parsed locally, for privacy); every customer-facing sentence comes from vetted templates in four languages. We lose some conversational flair and gain a guarantee of no false promises, consistent wording that legal can review, and lower cost.
2. **Rules first for safety-critical signals.** STOP, abuse and discount requests are caught deterministically, before any model call. Plain "Yes, correct" confirmations skip the LLM.
3. **Confirm before write.** Every write is read back ("Tuesday 29 Dec, evening, correct?"). That is the main defence against a wrong reschedule.
4. **One automated re-attempt per NDR.** Any later change goes to a human. Couriers are penalised for double bookings; a rare manual step costs less.
5. **Polling over webhooks**, because Karan says webhooks drop events. Webhook events are treated as hints and re-read from the TMS.

## 6. Risks and mitigations

| Risk | Mitigation |
|---|---|
| **Wrong reschedule** (misread "not tomorrow, Wednesday") | Read-back + explicit Yes; LLM handles negation; per-shipment timeline shows exactly what was understood and written; desk can override in one click |
| **Double booking** from retries / lost responses | Deterministic Idempotency-Key per (NDR, action, payload), persisted before the call; ledger short-circuits repeats; reconcile by reading the shipment when retries run out; tested with 20% lost responses: 0 doubles |
| **TMS outage / 429s** | Per-key sliding-window limiter (25/min, headroom for others sharing the key), Retry-After honoured, jittered backoff, failed writes parked and retried by a background job, customer told "team will confirm" |
| **PII leak to AI vendor** | Messages carrying address details never go to the LLM (parsed locally); for others, phone, name, email, URLs, every digit run and the known address text are tokenised before the prompt and restored locally; logs and tracebacks masked |
| **Unauthorised promises** | No free-text generation; discount asks get a fixed "can't offer" + real options; ops messages scanned and flagged |
| **Opt-out breach** | STOP short-circuits everything; TMS opt-out + local phone-hash registry checked before any new conversation |
| **"Not ordered" fraud / family orders** | Don't argue: confirm RTO once, with a one-word way back ("deliver") |
| **Language misdetection** | Script detection for Hindi and Tamil; lexical Hinglish detection; switch per message |
| **Cost creep** | Cheap paths skip the LLM; cost logged per conversation; model is configurable (Haiku 5.5 is ~40x cheaper than Opus) |

**Open questions for the client:** WhatsApp BSP and approved templates; should the desk see full phone numbers; serviceability source of truth for city changes; should a confirmed RTO notify the brand.
