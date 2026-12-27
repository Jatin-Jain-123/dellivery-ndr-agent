# Walkthrough prep

## 1. Role-play: explaining a wrong reschedule to Ritu (ops head)

*Rehearsal script. The bug class is real: before the audit fixes, the rules fallback read "not tomorrow, Wednesday" as tomorrow. Figures in [brackets] are placeholders to fill from the timeline on the day, not measured numbers.*

**Scenario:** a customer wrote "not tomorrow, day after". The courier came tomorrow, nobody was home, and the attempt failed again.

**Structure: own it, facts, impact, fix, prevention. No jargon.**

> "Ritu, one of yesterday's rescheduled deliveries went to the wrong day, and that's on us. Here's exactly what happened.
>
> **What happened.** The customer for AWB [...] wrote 'not tomorrow, day after'. The agent read that as 'tomorrow' and asked: 'Confirm: tomorrow, Tuesday 29 Dec, evening. Correct?' The customer replied 'ok', so the TMS got Tuesday. All of it is on the shipment timeline: the message, what we understood, the confirmation, and the single write.
>
> **Impact.** One failed attempt; the parcel wasn't returned. I searched every conversation since launch that pairs a negation with a day ('not X', 'X nahi', 'X வேண்டாம்') and checked each against what we wrote: [N] found, [N] wrong.
>
> **Fixed today.** The desk rebooked Wednesday from the console, through the same idempotent write path, so there's no second booking.
>
> **Prevention (built).**
> 1. A day the customer rules out is now discarded, in all four languages ('not tomorrow', 'kal nahi', 'कल नहीं', 'நாளை வேண்டாம்', 'tomorrow I'm busy'), and the last day they did not rule out wins. The language model gets the same instruction.
> 2. Those phrasings and their variants are in the test suite that runs before every release, next to the 300 sample conversations.
> 3. The read-back always names the weekday and date in full, so 'ok' confirms something concrete.
>
> **Prevention (proposed for week 1).** A desk agent reviews every reschedule confirmed with a one-word 'ok' for two weeks. I'll send you the wrong-reschedule rate weekly."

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
| **Rules first, LLM second** | Some coverage of odd phrasing when no key | Works with no LLM (100% on the provided samples); STOP and insults never depend on a vendor |
| **Address messages stay local** | LLM help on messy addresses | No street, building or landmark text reaches a third-party model |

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
