"""Gap report: where the cheap model fell short, by task type and model.

A job is a "gap" when it did not give the caller a usable answer: it failed,
timed out, was refused, came back empty or unsure, needed facts it did not
have, proposed a write outside the allowed tools, or the caller rated it
poor. The weekly report counts gaps so the route table can be tuned with
numbers, not impressions.
"""

from __future__ import annotations

import datetime as dt
import json
import time
from collections import Counter, defaultdict
from typing import Any, Optional, Sequence

GAP_REASONS = (
    "failed",
    "timed_out",
    "budget_refused",
    "refused",
    "no_answer",
    "low_confidence",
    "missing_facts",
    "draft_blocked",
    "rated_poor",
)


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
    """Every reason a finished job counts as a gap. Empty: it was fine, or still runs."""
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


def gap_of(job: dict[str, Any]) -> Optional[str]:
    """Return the main gap reason for a finished job, or None if it was fine.

    A poor rating outranks everything: the caller saw the result and knows.
    """
    if job.get("rating") == "poor":
        return "rated_poor"
    found = gap_reasons(job)
    return found[0] if found else None


def unrated(jobs: list[dict[str, Any]], limit: int = 8) -> list[Any]:
    """Ids of finished jobs nobody rated yet, newest first (jobs come oldest first)."""
    return [j["id"] for j in reversed(jobs) if j.get("status") == "ok" and not j.get("rating")][:limit]


def count_gaps(jobs: list[dict[str, Any]], group_by: Sequence[str] = ("task_type", "model")) -> dict[str, Any]:
    """Like ``report``, but each job counts under every reason it has, and the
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


def report(jobs: list[dict[str, Any]], examples: int = 5) -> dict[str, Any]:
    """Summarise jobs: totals, gaps by task type / reason / model, cost, ratings."""
    by_task: dict[str, Counter[str]] = defaultdict(Counter)
    by_model: dict[str, Counter[str]] = defaultdict(Counter)
    reasons: Counter[str] = Counter()
    cost: Counter[str] = Counter()
    ratings: Counter[str] = Counter()
    samples: list[dict[str, Any]] = []
    finished = 0
    for job in jobs:
        if job.get("status") in ("queued", "running"):
            continue
        finished += 1
        task, model = job.get("task_type") or "?", job.get("model") or "?"
        by_task[task]["jobs"] += 1
        by_model[model]["jobs"] += 1
        cost[model] += float(job.get("cost_usd") or 0.0)
        if job.get("rating"):
            ratings[job["rating"]] += 1
        gap = gap_of(job)
        if gap is None:
            continue
        reasons[gap] += 1
        by_task[task]["gaps"] += 1
        by_task[task][gap] += 1
        by_model[model]["gaps"] += 1
        by_model[model][gap] += 1
        if len(samples) < examples:
            samples.append(
                {
                    "job_id": job["id"],
                    "task_type": task,
                    "model": model,
                    "reason": gap,
                    "ask": (job.get("ask") or "")[:120],
                    "detail": (job.get("rating_reason") or job.get("error") or "")[:160],
                }
            )
    gaps = sum(reasons.values())
    return {
        "jobs": finished,
        "gaps": gaps,
        "gap_rate": round(gaps / finished, 3) if finished else 0.0,
        "by_reason": dict(reasons.most_common()),
        "by_task_type": {k: dict(v) for k, v in sorted(by_task.items())},
        "by_model": {k: dict(v) for k, v in sorted(by_model.items())},
        "cost_usd_by_model": {k: round(v, 6) for k, v in sorted(cost.items())},
        "ratings": dict(ratings),
        "examples": samples,
    }


def week_window(now: Optional[float] = None, days: int = 7) -> tuple[float, float]:
    end = now if now is not None else time.time()
    return end - days * 86400, end


def summary_line(rep: dict[str, Any], days: int = 7) -> str:
    """One line for a daily or weekly brief. Empty string when nothing ran."""
    if not rep["jobs"]:
        return ""
    line = f"OwnersAsk, last {days} days: {rep['jobs']} jobs, {rep['gaps']} gaps"
    if rep["by_reason"]:
        top = ", ".join(f"{k} {v}" for k, v in list(rep["by_reason"].items())[:3])
        line += f" ({top})"
    worst = max(
        rep["by_task_type"].items(),
        key=lambda kv: (kv[1].get("gaps", 0) / max(1, kv[1]["jobs"]), kv[1].get("gaps", 0)),
        default=None,
    )
    if worst and worst[1].get("gaps"):
        line += f"; weakest task type: {worst[0]} ({worst[1]['gaps']}/{worst[1]['jobs']})"
    spent = sum(rep["cost_usd_by_model"].values())
    line += f"; spent ${spent:.2f}"
    return line


def monday_line(rep: dict[str, Any], today: Optional[dt.date] = None) -> str:
    """The weekly line, only on Mondays (empty on other days)."""
    today = today or dt.date.today()
    return summary_line(rep) if today.weekday() == 0 else ""
