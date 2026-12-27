"""Combines deterministic rules with the LLM.

- STOP / opt-out is decided by rules only and never waits on a model.
- Plain confirmations ("Yes, correct", "हाँ, सही है") are decided by rules (no LLM cost).
- Messages that carry address details are understood locally and never sent to the LLM, so street
  names, buildings and landmarks don't reach a third-party model.
- Everything else goes to the LLM when it is configured; safety signals found by rules (insults,
  discount requests) are OR-ed in, and the rules result is the fallback.
"""
from __future__ import annotations

from dataclasses import dataclass

from . import nlu_llm
from .nlu_rules import Interp, interpret as rules_interpret, is_opt_out as _rules_opt_out, normalize_digits


def is_opt_out(text: str) -> bool:
    return _rules_opt_out(text)


@dataclass
class Understanding:
    interp: Interp
    llm_cost_usd: float = 0.0
    used_llm: bool = False


def _is_simple(it: Interp, expecting: str | None) -> bool:
    if "opt_out" in it.intents:
        return True
    core = it.intents - {"thanks"}
    if expecting == "confirm" and core and core <= {"yes", "no"} and not it.has_schedule and not it.has_address:
        return True
    if it.severe_abuse or it.intents == {"abusive"}:
        return True
    if it.has_address or expecting in ("address", "line1", "pincode", "landmark"):
        return True  # privacy: address text stays local
    return False


def merge(rules: Interp, llm: Interp) -> Interp:
    out = llm
    out.source = "llm+rules"
    out.intents |= rules.intents & {"discount", "opt_out"}
    if rules.severe_abuse:  # insults are decided by rules; a complaint with a request is not abuse
        out.intents.add("abusive")
        out.severe_abuse = True
    elif "abusive" in out.intents and (out.has_schedule or out.intents & {"prepaid", "refuse", "wants_delivery"}):
        out.intents.discard("abusive")
        out.intents.add("complaint")
    if out.language is None:
        out.language = rules.language
    if not out.intents:
        out.intents = rules.intents
    return out


async def understand(text: str, *, expecting: str | None, reason_code: str, last_agent_message: str | None,
                     customer_name: str | None, redact: list[str] | None = None) -> Understanding:
    text = normalize_digits(text)
    rules = rules_interpret(text, expecting)
    if _is_simple(rules, expecting) or not nlu_llm.enabled():
        return Understanding(rules)
    llm, cost = await nlu_llm.interpret(
        text, reason_code=reason_code, expecting=expecting, last_agent_message=last_agent_message, customer_name=customer_name,
        redact=redact,
    )
    if llm is None:
        return Understanding(rules, cost, used_llm=cost > 0)
    return Understanding(merge(rules, llm), cost, used_llm=True)
