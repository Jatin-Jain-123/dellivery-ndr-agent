"""Combines deterministic rules with the LLM.

- STOP / opt-out is decided by rules only and never waits on a model.
- Plain confirmations ("Yes, correct", "हाँ, सही है") are decided by rules (no LLM cost).
- Everything else goes to the LLM when it is configured; safety signals found by rules
  (abuse, discount requests) are OR-ed in, and the rules result is the fallback.
"""
from __future__ import annotations

from dataclasses import dataclass

from . import nlu_llm
from .nlu_rules import Interp, interpret as rules_interpret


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
    if it.intents == {"abusive"}:
        return True
    return False


def merge(rules: Interp, llm: Interp) -> Interp:
    out = llm
    out.source = "llm+rules"
    out.intents |= rules.intents & {"abusive", "discount", "opt_out"}
    if out.language is None:
        out.language = rules.language
    if "address" in out.intents or out.has_address:
        out.pincode = out.pincode or rules.pincode
        out.landmark = out.landmark or rules.landmark
        out.line1 = out.line1 or rules.line1
    if not out.intents:
        out.intents = rules.intents
    return out


async def understand(text: str, *, expecting: str | None, reason_code: str, last_agent_message: str | None,
                     customer_name: str | None) -> Understanding:
    rules = rules_interpret(text, expecting)
    if _is_simple(rules, expecting) or not nlu_llm.enabled():
        return Understanding(rules)
    llm, cost = await nlu_llm.interpret(
        text, reason_code=reason_code, expecting=expecting, last_agent_message=last_agent_message, customer_name=customer_name
    )
    if llm is None:
        return Understanding(rules, cost, used_llm=cost > 0)
    return Understanding(merge(rules, llm), cost, used_llm=True)
