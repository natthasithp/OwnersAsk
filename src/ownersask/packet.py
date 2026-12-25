"""The packet: what the worker must return and what the caller gets back.

``WorkerReply`` is the schema the cheap model fills in (validated by
instructor). ``build_packet`` wraps it with job facts and enforces the hard
size cap, so the expensive caller never reads more than ``packet_cap``
characters, whatever the worker wrote.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Literal, Optional, Sequence

from pydantic import BaseModel, Field

Confidence = Literal["high", "medium", "low"]
Status = Literal["queued", "running", "ok", "failed", "timed_out", "refused"]

DRAFT_NOTE = (
    "Drafts were recorded only, never executed. "
    "Re-issue any you want through your own tools and approval gates."
)
TRUNCATED = "…[truncated]"
#: Text limits tried one after the other until a packet fits its cap.
SHRINK_STEPS = (800, 400, 160, 60)


class Draft(BaseModel):
    """A write the worker proposes. It is never executed by OwnersAsk."""

    tool: str = Field(description="Name of the tool the caller would run.")
    args: dict[str, Any] = Field(default_factory=dict, description="Arguments for that tool.")
    why: str = Field(default="", description="One line: why this write is needed.")


class WorkerReply(BaseModel):
    """Structured reply the worker model must produce."""

    answer: str = Field(description="The result of the task. Short and complete.")
    missing_facts: list[str] = Field(
        default_factory=list,
        description="Facts you needed but were not given. Empty if none.",
    )
    confidence: Confidence = Field(description="Your honest confidence in the answer.")
    evidence: list[str] = Field(
        default_factory=list, description="Short pointers to the facts you relied on."
    )
    drafts: list[Draft] = Field(
        default_factory=list,
        description="Writes you would make. Recorded as drafts only; you cannot act.",
    )
    risks: list[str] = Field(default_factory=list, description="Anything the caller should check.")


def filter_drafts(
    reply: WorkerReply, allowed: Optional[frozenset[str]]
) -> tuple[list[dict[str, Any]], list[str], int]:
    """Split drafts into kept drafts and risk lines.

    Returns ``(drafts, risks, blocked_count)``. With an allow-list, a draft
    for a tool outside it is dropped and named in ``risks``.
    """
    drafts: list[dict[str, Any]] = []
    risks = list(reply.risks)
    blocked = 0
    for d in reply.drafts:
        if allowed is not None and d.tool not in allowed:
            blocked += 1
            risks.append(f"dropped a draft for tool {d.tool!r}: not in the allowed draft tools")
            continue
        drafts.append({"tool": d.tool, "args": d.args, "why": d.why, "executed": False})
    return drafts, risks, blocked


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - len(TRUNCATED))] + TRUNCATED


def _size(p: dict[str, Any]) -> int:
    return len(json.dumps(p, ensure_ascii=False, default=str))


def _shrink(p: dict[str, Any], limit: int) -> None:
    p["answer"] = _cut(p.get("answer") or "", limit)
    for key in ("missing_facts", "evidence", "risks"):
        p[key] = [_cut(str(x), limit) for x in p.get(key) or []]
    for d in p.get("drafts") or []:
        d["why"] = _cut(d.get("why") or "", limit)
        args = json.dumps(d.get("args") or {}, ensure_ascii=False, default=str)
        if len(args) > limit:
            d["args"] = {"_truncated": _cut(args, limit)}


def cap_packet(p: dict[str, Any], cap: int) -> dict[str, Any]:
    """Shrink a packet in place until its JSON is at most ``cap`` characters.

    Order: shorten every text field step by step, then drop draft args, then
    drop drafts, then evidence, then cut the answer to whatever room is left.
    Job facts (id, status, model, cost) are never dropped.
    """
    if _size(p) <= cap:
        return p
    p["truncated"] = True
    for limit in SHRINK_STEPS:
        _shrink(p, limit)
        if _size(p) <= cap:
            return p
    for d in p.get("drafts") or []:
        d["args"] = {"_dropped": "too large for the packet cap"}
    if _size(p) <= cap:
        return p
    if p.get("drafts"):
        p["risks"] = list(p.get("risks") or []) + [f"{len(p['drafts'])} draft(s) dropped by the packet cap"]
        p["drafts"] = []
    if _size(p) <= cap:
        return p
    p["evidence"] = []
    p["risks"] = (p.get("risks") or [])[:3]
    p["missing_facts"] = (p.get("missing_facts") or [])[:3]
    if _size(p) <= cap:
        return p
    answer = p.get("answer") or ""
    p.update(answer="", risks=[], missing_facts=[], note="", error=_cut(p.get("error") or "", 60))
    room = cap - _size(p)
    if room > len(TRUNCATED) + 2:
        # JSON escaping can make a string longer than its text; step down until it fits.
        limit = room
        while limit > len(TRUNCATED):
            p["answer"] = _cut(answer, limit)
            if _size(p) <= cap:
                break
            limit -= max(1, limit // 10)
        else:
            p["answer"] = ""
    return p


def fit_packet(
    p: dict[str, Any],
    cap: int,
    shrink: Callable[[dict[str, Any], int], Any],
    drops: Sequence[Callable[[dict[str, Any]], Any]] = (),
) -> dict[str, Any]:
    """Cap a packet of the host's own shape, in place.

    ``shrink(p, limit)`` shortens the long text for each of ``SHRINK_STEPS``.
    If that is not enough, each function in ``drops`` removes something and
    returns True while it has more to remove. Stops as soon as the packet fits.
    """
    for limit in SHRINK_STEPS:
        if _size(p) <= cap:
            return p
        shrink(p, limit)
    for drop in drops:
        while _size(p) > cap and drop(p):
            pass
    return p


def build_packet(
    *,
    job_id: str,
    status: str,
    task_type: str,
    model: str,
    route_reason: str,
    reply: Optional[WorkerReply] = None,
    allowed_draft_tools: Optional[frozenset[str]] = None,
    cost_usd: Optional[float] = None,
    elapsed_s: Optional[float] = None,
    error: str = "",
    cap: int = 3500,
) -> dict[str, Any]:
    """Assemble the packet returned to the caller and cap its size."""
    p: dict[str, Any] = {
        "job_id": job_id,
        "status": status,
        "task_type": task_type,
        "model": model,
        "route_reason": route_reason,
        "answer": "",
        "missing_facts": [],
        "confidence": "low",
        "evidence": [],
        "drafts": [],
        "risks": [],
        "drafts_blocked": 0,
        "cost_usd": cost_usd,
        "elapsed_s": round(elapsed_s, 2) if elapsed_s is not None else None,
        "error": error,
        "note": "",
        "truncated": False,
    }
    if reply is not None:
        drafts, risks, blocked = filter_drafts(reply, allowed_draft_tools)
        p.update(
            answer=reply.answer,
            missing_facts=list(reply.missing_facts),
            confidence=reply.confidence,
            evidence=list(reply.evidence),
            drafts=drafts,
            risks=risks,
            drafts_blocked=blocked,
        )
        if drafts or blocked:
            p["note"] = DRAFT_NOTE
    return cap_packet(p, cap)
