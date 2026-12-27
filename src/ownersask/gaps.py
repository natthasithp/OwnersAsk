"""Where the cheap model fell short, and the brake that switches it off.

A job is a "gap" when it did not give the caller a usable answer: it failed,
timed out, was refused, came back empty or unsure, needed facts it did not
have, proposed a write outside the allowed tools, or the caller rated it poor.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Any, Sequence


def _packet(job: dict[str, Any]) -> dict[str, Any]:
    raw = job.get("packet")
    if not raw:
        return {}
    if isinstance(raw, dict):  # a host's own store may keep it parsed
        return raw
    try:
        return json.loads(raw)
    except ValueError:
        return {}


def gap_reasons(job: dict[str, Any]) -> list[str]:
    """Every reason a finished job counts as a gap. Empty: it was fine, or still runs.

    ``failed``, ``timed_out``, ``budget_refused``, ``refused``, ``no_answer``,
    ``low_confidence``, ``missing_facts``, ``draft_blocked``, ``rated_poor``.
    """
    status = job.get("status")
    if status in ("queued", "running"):
        return []
    p = _packet(job)
    ok = status not in ("failed", "timed_out", "refused")
    replied = ok or any(p.get(k) for k in ("answer", "missing_facts", "drafts", "evidence"))
    found = []
    if status == "refused":
        found.append("budget_refused" if "budget" in (job.get("error") or "") else "refused")
    elif not ok:
        found.append(str(status))
    elif not (p.get("answer") or "").strip() and not p.get("drafts"):
        found.append("no_answer")
    if replied and p.get("confidence") == "low":  # a job with no reply is "low" by default
        found.append("low_confidence")
    if p.get("missing_facts"):
        found.append("missing_facts")
    if p.get("drafts_blocked"):
        found.append("draft_blocked")
    if job.get("rating") == "poor":
        found.append("rated_poor")
    return found


def unrated(jobs: list[dict[str, Any]], limit: int = 8) -> list[Any]:
    """Ids of finished jobs nobody rated yet, newest first (jobs come oldest first)."""
    return [j["id"] for j in reversed(jobs) if j.get("status") == "ok" and not j.get("rating")][:limit]


def count_gaps(jobs: list[dict[str, Any]], group_by: Sequence[str] = ("task_type", "model")) -> dict[str, Any]:
    """Totals over jobs. A job counts under every reason it has, and the
    gaps can be grouped by any key a host's jobs carry. Most frequent first."""
    gaps = [(j, found) for j in jobs if (found := gap_reasons(j))]
    ratings = Counter(j.get("rating") or "unrated" for j in jobs if j.get("status") == "ok")
    out: dict[str, Any] = {
        "jobs": len(jobs),
        "gaps": len(gaps),
        "ratings": {k: ratings[k] for k in ("good", "poor", "unrated")},
        "by_reason": dict(Counter(r for _, found in gaps for r in found).most_common()),
    }
    for key in group_by:
        out[f"by_{key}"] = dict(Counter(str(j.get(key) or "?") for j, _ in gaps).most_common())
    return out


def switched_off(jobs: list[dict[str, Any]], keep: int = 10, poor_stop: int = 3) -> set[str]:
    """Task types with ``poor_stop`` poor ones among their last ``keep`` rated answers.

    The caller leaves these to the expensive model. Newer good ratings bring a
    task type back by themselves.
    """
    by: dict[str, list[tuple[float, str]]] = {}
    for j in jobs:
        if j.get("rating"):
            by.setdefault(j["task_type"], []).append((j.get("created_at") or 0, j["rating"]))
    return {k for k, v in by.items() if sum(x == "poor" for _, x in sorted(v)[-keep:]) >= poor_stop}
