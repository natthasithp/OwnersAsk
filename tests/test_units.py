"""Unit tests that need no server: routing, packet cap, budget detection, gaps."""

from __future__ import annotations

import json
import random

import httpx
import openai
import pytest

from ownersask import Draft, WorkerReply, build_packet, cap_packet, route
from ownersask.budget import is_budget_refusal
from ownersask.gaps import gap_of, summary_line, report


def test_route_order():
    routes = {"answer": "small"}
    r = route("answer", routes, "dflt")
    assert (r.model, r.reason) == ("small", "route table: answer")
    assert route("answer", routes, "dflt", "big").reason == "override"
    r = route("other", routes, "dflt")
    assert r.model == "dflt" and "no route" in r.reason


def _size(p):
    return len(json.dumps(p, ensure_ascii=False, default=str))


def _reply(rng: random.Random) -> WorkerReply:
    def text(n):
        alphabet = 'abc "\\\n\tü→€😀'
        return "".join(rng.choice(alphabet) for _ in range(n))

    return WorkerReply(
        answer=text(rng.randint(0, 9000)),
        missing_facts=[text(rng.randint(0, 900)) for _ in range(rng.randint(0, 12))],
        confidence=rng.choice(["high", "medium", "low"]),
        evidence=[text(rng.randint(0, 900)) for _ in range(rng.randint(0, 12))],
        drafts=[
            Draft(tool=text(10), args={"body": text(rng.randint(0, 5000))}, why=text(rng.randint(0, 500)))
            for _ in range(rng.randint(0, 8))
        ],
        risks=[text(rng.randint(0, 900)) for _ in range(rng.randint(0, 12))],
    )


@pytest.mark.parametrize("seed", range(150))
def test_packet_never_exceeds_cap(seed):
    rng = random.Random(seed)
    cap = rng.choice([700, 1200, 2000, 3500])
    p = build_packet(
        job_id="abc123def456", status="ok", task_type="answer", model="cheap",
        route_reason="route table: answer", reply=_reply(rng), cost_usd=0.01,
        elapsed_s=1.234, error="", cap=cap,
    )
    assert _size(p) <= cap
    for key in ("job_id", "status", "model", "cost_usd", "route_reason"):
        assert key in p
    assert all(d["executed"] is False for d in p["drafts"])


def test_small_packet_untouched():
    reply = WorkerReply(answer="42", confidence="high")
    p = build_packet(job_id="j", status="ok", task_type="answer", model="m", route_reason="r", reply=reply)
    assert p["answer"] == "42" and p["truncated"] is False


def test_cap_keeps_answer_before_evidence():
    p = {"job_id": "j", "status": "ok", "answer": "A" * 500, "evidence": ["E" * 3000], "risks": [],
         "missing_facts": [], "drafts": [], "note": "", "error": "", "truncated": False}
    cap_packet(p, 1500)
    assert _size(p) <= 1500
    assert p["answer"].startswith("A" * 400)
    assert p["truncated"] is True


def _status_error(code: int, body: dict) -> openai.APIStatusError:
    req = httpx.Request("POST", "http://x/chat/completions")
    resp = httpx.Response(code, request=req, json=body)
    cls = {400: openai.BadRequestError, 422: openai.UnprocessableEntityError,
           429: openai.RateLimitError, 500: openai.InternalServerError}[code]
    return cls(body["error"]["message"], response=resp, body=body)


@pytest.mark.parametrize("code", [400, 422, 429])
def test_budget_refusal_detected(code):
    body = {"error": {"message": "Budget has been exceeded! Current cost: 3.1", "type": "budget_exceeded"}}
    assert is_budget_refusal(_status_error(code, body))


def test_non_budget_errors_not_refusal():
    assert not is_budget_refusal(_status_error(429, {"error": {"message": "rate limited", "type": "rate"}}))
    assert not is_budget_refusal(_status_error(500, {"error": {"message": "budget_exceeded"}}))
    assert not is_budget_refusal(ValueError("budget_exceeded"))


def _job(status="ok", **packet):
    base = {"answer": "x", "confidence": "high", "missing_facts": [], "drafts": [], "drafts_blocked": 0}
    base.update(packet)
    return {"id": "j", "status": status, "task_type": "answer", "model": "m", "error": "",
            "packet": json.dumps(base), "rating": None}


def test_gap_reasons():
    assert gap_of(_job()) is None
    assert gap_of(_job(answer="")) == "no_answer"
    assert gap_of(_job(answer="", drafts=[{"tool": "t"}])) is None
    assert gap_of(_job(confidence="low")) == "low_confidence"
    assert gap_of(_job(missing_facts=["date"])) == "missing_facts"
    assert gap_of(_job(drafts_blocked=1)) == "draft_blocked"
    assert gap_of(_job("failed")) == "failed"
    assert gap_of(dict(_job("refused"), error="daily budget exceeded")) == "budget_refused"
    assert gap_of(dict(_job(), rating="poor")) == "rated_poor"
    assert gap_of(_job("running")) is None


def test_summary_line_empty_when_no_jobs():
    assert summary_line(report([])) == ""
