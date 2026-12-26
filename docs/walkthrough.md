# Walkthrough prep

## 1. Role-play: explaining a wrong reschedule to Ritu (ops head)

**Scenario:** a customer wrote "not tomorrow, day after". The courier showed up tomorrow, the customer wasn't home, and the attempt failed again.

**Structure: own it, facts, impact, fix, prevention. No jargon.**

> "Ritu, one of yesterday's rescheduled deliveries went to the wrong day, and that's on us. Here's exactly what happened.
>
> **What happened.** The customer for AWB …123 wrote 'not tomorrow, day after'. The agent read that as 'tomorrow'. It then asked: 'Confirm: tomorrow, Tuesday 29 Dec, evening. Correct?' The customer replied 'ok'. So the TMS got Tuesday, and the courier went Tuesday. All of this is on the shipment timeline: the message, what we understood, the confirmation, and the single write.
>
> **Impact.** One failed attempt; the parcel wasn't returned. This morning I searched every conversation since launch with negation plus a date, 'not X' or 'X nahi'. There were 14. I checked all 14 against what was written: this was the only wrong one.
>
> **Fixed today.** Fatima's desk called the customer and rebooked Wednesday through the console. It used the same write path, so there's no double booking. The courier app shows Wednesday.
>
> **Prevention.**
> 1. The confirmation now repeats the customer's own words next to our reading, and names the date in full ('Wednesday 30 Dec').
> 2. Any message with a negation and a date now goes through the language model, not the fast rules. I added this exact phrase and 20 variants in Hindi and Tamil to the test set that runs before every release.
> 3. For the next two weeks, a desk agent reviews every reschedule where the confirmation was a one-word 'ok'.
>
> I'll send you the rate of wrong reschedules weekly. Right now it's 1 in 412."

**Principles:** don't blame the customer's "ok". Lead with a number, not "it's rare". Show the audit trail. Show a fix that's already done, not just promised.

## 2. Scoping trade-offs I made (and would defend)

| Decision | Gave up | Got |
|---|---|---|
| **Templates speak, LLM only listens** | Natural, free-form chat | No unauthorised promises by construction; legal can review every sentence; ~half of turns need no model call |
| **Confirm before every write** | One extra customer message | The main defence against wrong reschedules; customer agreement is on record |
| **Max one automated re-attempt per NDR** | Some customer self-service | No courier double booking; edge cases reach humans |
| **Polling primary, webhooks as hints** | Seconds of latency | No dropped NDRs (Karan's warning) |
| **Web chat, not WhatsApp** | Realism of the channel | Shippable in 5 days; the channel is an adapter |
| **SQLite, single instance** | Horizontal scale | Simplicity for a 4-week pilot; Postgres swap is mechanical |
| **City kept, only pincode validated** | Inter-city moves | No unvalidated serviceability claims |
| **Rules first, LLM second** | Some coverage of odd phrasing when no key | Works (100% on samples) with no LLM; STOP and abuse never depend on a vendor |

## 3. What I'd measure in week 1

**Daily, in the console:**
- Coverage: % of NDRs contacted within 30 min; poll lag; webhook-vs-poll gap.
- Funnel by reason × language × brand: replied, rescued, RTO confirmed, handed off, opted out.
- Time to resolve: median and p90.
- Guardrails, all of which must be 0:
  - double writes (two TMS events per idempotency key / NDR),
  - messages after STOP,
  - promise flags on ops messages,
  - PII in prompts (sampled log scan).

**Accuracy:** a human audit of 50 random resolved conversations per day. Was the written outcome what the customer wanted? Each error is labelled with its cause (rules, LLM, template, TMS). Wrong-reschedule rate is the headline number.

**The real goal, carried into weeks 2 to 4:** did the parcel get delivered on the re-attempt? This means joining NDR → write → next attempt result from the TMS. Compare RTO rate against a **10% hold-out** that stays on the old phone process, so the 31% → < 24% claim is causal.

**Unit economics:** LLM ₹ per rescue, messaging cost per contacted customer, and desk minutes per hand-off, all against ₹150–200 saved per avoided RTO.

**Signals to act on:**
- Hand-off rate above 15% on a reason or language means the templates or flow need work.
- Reply rate below 40% means opening-message timing or channel is the problem, not the agent.
