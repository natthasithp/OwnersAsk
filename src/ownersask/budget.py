"""Daily spending limit, delegated to the LiteLLM proxy.

OwnersAsk keeps no spending counter of its own. Give the worker a LiteLLM
virtual key with ``max_budget`` and ``budget_duration="1d"``; the proxy
tracks spend per key, resets it daily, and refuses calls once the budget is
used up. This module creates such a key, reads its spend, and recognises the
proxy's "budget exceeded" refusal.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

import httpx

BUDGET_MARKERS = ("budget_exceeded", "budget has been exceeded", "exceededbudget")


@dataclass(frozen=True)
class KeyBudget:
    spend: float
    max_budget: Optional[float]
    budget_duration: Optional[str]
    budget_reset_at: Optional[str]

    @property
    def remaining(self) -> Optional[float]:
        if self.max_budget is None:
            return None
        return max(0.0, self.max_budget - self.spend)


def create_key(
    base_url: str,
    master_key: str,
    *,
    daily_usd: float,
    models: Optional[list[str]] = None,
    alias: Optional[str] = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Create a LiteLLM virtual key that may spend ``daily_usd`` per day.

    Uses the proxy's ``POST /key/generate``. Returns the proxy's JSON (the
    new key is in ``key``). The master key is sent only to the proxy.
    """
    body: dict[str, Any] = {"max_budget": float(daily_usd), "budget_duration": "1d"}
    if models:
        body["models"] = list(models)
    if alias:
        body["key_alias"] = alias
    r = httpx.post(
        base_url.rstrip("/") + "/key/generate",
        json=body,
        headers={"Authorization": f"Bearer {master_key}"},
        timeout=timeout_s,
    )
    r.raise_for_status()
    return r.json()


def key_budget(base_url: str, api_key: str, *, timeout_s: float = 30.0) -> KeyBudget:
    """Read spend and budget for ``api_key`` (a key may read its own info)."""
    r = httpx.get(
        base_url.rstrip("/") + "/key/info",
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=timeout_s,
    )
    r.raise_for_status()
    info = r.json().get("info") or {}
    max_budget = info.get("max_budget")
    return KeyBudget(
        spend=float(info.get("spend") or 0.0),
        max_budget=float(max_budget) if max_budget is not None else None,
        budget_duration=info.get("budget_duration"),
        budget_reset_at=info.get("budget_reset_at"),
    )


def is_budget_text(text: str) -> bool:
    """True when an error text carries LiteLLM's over-budget marker."""
    low = text.lower()
    return any(m in low for m in BUDGET_MARKERS)


def is_budget_refusal(exc: BaseException) -> bool:
    """True when an OpenAI-client error is LiteLLM refusing an over-budget key.

    LiteLLM answers HTTP 400/422/429 with ``error.type == "budget_exceeded"``
    and a message starting "Budget has been exceeded".
    """
    status = getattr(exc, "status_code", None)
    if status not in (400, 422, 429):
        return False
    body = getattr(exc, "body", None)
    parts = [str(exc)]
    if isinstance(body, dict):
        err = body.get("error", body)
        if isinstance(err, dict):
            parts += [str(err.get("type", "")), str(err.get("message", ""))]
        else:
            parts.append(str(err))
    return is_budget_text(" ".join(parts))
