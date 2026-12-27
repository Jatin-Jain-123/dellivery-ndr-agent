# TMS sandbox: observed behaviour

I probed this live against `https://d2fx6o52qv8n2b.cloudfront.net` with a sandbox tenant on 27 Dec 2026, a Sunday in IST. `evals/fake_tms.py` reproduces it.

| Area | Observed | How the agent handles it |
|---|---|---|
| Auth | `Authorization: Bearer <key>`; a bad key returns 401 | The key is passed per conversation (eval hook) or set globally (`TMS_API_KEY`) |
| Listing | `GET /v1/ndr?status=open&page=N&per_page=50` returns a `next_page` that is null at the end; `?awb=` filters to one NDR | `iter_ndr` pages until `next_page` is null; the poller dedupes through `seen_ndrs` |
| Rate limit | 30 requests/min per key, sliding window; 429 with `Retry-After` | Client-side limiter at 25/min per key. On a 429 the limiter blocks for `Retry-After` and the attempt does **not** count toward max attempts |
| 5xx | Intermittent `INTERNAL` errors; some writes apply but the response is lost | Exponential backoff with full jitter (0.5s base, 8s cap, 7 attempts); writes are always retried with the **same** Idempotency-Key |
| Idempotency | A repeated `Idempotency-Key` returns the first cached response, even when the body differs. With no key, **every** write applies (duplicate `REATTEMPT_SCHEDULED`) | Key = `ndr:{ndr_id}:{action}:{sha256(payload minus note)[:16]}`, deterministic across process restarts; persisted in the `writebacks` ledger before the first call |
| Re-attempt | `POST /reattempt {date, slot, note}`; 422 `SUNDAY`, `BAD_DATE` (outside today to +3), `BAD_SLOT`; 409 `OPTED_OUT` | The agent validates first (`app/dates.py`), so 422s are a backstop. The TMS **accepts a re-attempt after RTO_CONFIRMED**, so the agent guards that itself |
| Address | `POST /address {line1, landmark, city, pincode}`; 422 `BAD_PINCODE` (not 6 digits), `NOT_SERVICEABLE` | `GET /v1/pincodes/{pin}` (`valid`, `serviceable`) is checked **before** confirming with the customer |
| Prepaid | `POST /payment-mode {mode: prepaid}` returns `PREPAID_PENDING` + `payment_link` | The link is relayed to the customer verbatim from the TMS response |
| RTO / opt-out | `POST /rto {reason}`, `POST /opt-out {}` | RTO needs an explicit customer yes; opt-out is immediate on STOP |
| Opt-out scope | The TMS flag is per shipment: opting out one shipment leaves another with the same phone at `opted_out: false`. Every `/v1/sandbox/ndr` NDR (and pack NDR #1) shares one phone number | The local registry is keyed by tenant, and by phone or shipment (`OPT_OUT_SCOPE`); the sandbox deployment uses `shipment` |
| Webhooks | `POST /v1/webhooks {url}`; per Karan, events can drop | Treated as hints: the NDR is re-read by AWB; polling remains the source of truth |
| Sandbox | `POST /v1/sandbox/ndr {reason_code, language, customer_name}` creates an NDR | Powers the console's "New demo NDR" button |

## Reconciliation rule

If every retry fails, or the TMS returns an unexpected non-business 4xx (for example a 409 on a key it has already seen), the agent `GET`s the shipment and checks for the intended effect:

- **Reattempt:** `next_attempt` equals the requested slot.
- **Address:** the address pincode equals the requested one.
- **Prepaid:** payment mode is `PREPAID*`.
- **RTO:** status is `RTO_CONFIRMED`.
- **Opt-out:** `opted_out` is true.

If the effect is there, the write counts as succeeded. Otherwise it is parked as `retry_pending` and the background tick retries it with the same key. If the customer then picks a different slot, the parked write is settled first by reading the shipment: if it landed, the change goes to ops; if not, it is marked `superseded` and never retried, so the old slot cannot overwrite the new one. The customer is told the team will confirm; we never claim success we haven't seen.
