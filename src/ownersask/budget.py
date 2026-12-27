"""Recognise LiteLLM refusing a call because the key's budget is used up.

OwnersAsk keeps no spending counter of its own. Give the worker a LiteLLM
virtual key with ``max_budget`` and ``budget_duration="1d"``: the proxy counts
the spend, resets it daily, and refuses calls once the budget is gone.
"""

from __future__ import annotations

#: LiteLLM's own two wordings for a key over its budget, nothing wider.
BUDGET_MARKERS = ("budget_exceeded", "budget has been exceeded")


def is_budget_text(text: str) -> bool:
    """True when an error text carries LiteLLM's over-budget marker."""
    low = text.lower()
    return any(m in low for m in BUDGET_MARKERS)


def is_budget_refusal(exc: BaseException) -> bool:
    """True when an OpenAI-client error is LiteLLM refusing an over-budget key.

    LiteLLM answers HTTP 400/422/429 with ``error.type == "budget_exceeded"``
    and a message starting "Budget has been exceeded".
    """
    if getattr(exc, "status_code", None) not in (400, 422, 429):
        return False
    return is_budget_text(f"{exc} {getattr(exc, 'body', None)}")
