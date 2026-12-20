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
from typing import Any, Optional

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
    try:
        return json.loads(raw)
    except ValueError:
        return {}


def gap_of(job: dict[str, Any]) -> Optional[str]:
    """Return the main gap reason for a finished job, or None if it was fine.

    A poor rating outranks everything: the caller saw the result and knows.
    """
    if job.get("rating") == "poor":
        return "rated_poor"
    status = job.get("status")
    if status in ("queued", "running"):
        return None
    if status == "failed":
        return "failed"
    if status == "timed_out":
        return "timed_out"
    if status == "refused":
        return "budget_refused" if "budget" in (job.get("error") or "") else "refused"
    p = _packet(job)
    if not (p.get("answer") or "").strip() and not p.get("drafts"):
        return "no_answer"
    if p.get("confidence") == "low":
        return "low_confidence"
    if p.get("missing_facts"):
        return "missing_facts"
    if p.get("drafts_blocked"):
        return "draft_blocked"
    return None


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
