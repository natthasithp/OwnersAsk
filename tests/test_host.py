"""A host that brings its own job store, runner and packet shape."""

from __future__ import annotations

import json
import random
import subprocess
import sys
import threading
import time

import pytest

from ownersask import (
    OwnersAsk, Settings, WorkerReply, build_packet, count_gaps, fit_packet, gap_of, gap_reasons, unrated,
)


class MemoryStore:
    """A host's job table: integer ids, a job is final when the host says so."""

    def __init__(self):
        self.jobs = {}

    def add(self, *, task_type, ask, context, model, route_reason, status="queued", error=""):
        job_id = len(self.jobs) + 1
        self.jobs[job_id] = {
            "id": job_id, "status": status, "task_type": task_type, "ask": ask, "context": context,
            "model": model, "route_reason": route_reason, "error": error, "packet": None, "rating": None,
        }
        return job_id

    def get(self, job_id):
        job = self.jobs.get(job_id)
        return dict(job) if job else None

    def finish(self, job_id, *, status, packet, error="", cost_usd=None, trace_ctx=None):
        self.jobs[job_id].update(status=status, packet=packet, error=error, cost_usd=cost_usd)

    def rate(self, job_id, verdict, reason):
        if self.jobs[job_id]["status"] in ("queued", "running"):
            return False
        self.jobs[job_id].update(rating=verdict, rating_reason=reason)
        return True

    def since(self, since_ts, until_ts=None):
        return list(self.jobs.values())


def view(job):
    return {"id": job["id"], "state": job["status"], "text": (job["packet"] or {}).get("answer", "")}


def host(**kw):
    store = MemoryStore()
    args = dict(store=store, view=view, runner=lambda job_id: None)
    args.update(kw)
    return store, OwnersAsk(Settings(tracing=False, poll_s=0.01, db_path="/nonexistent/never.sqlite3"), **args)


def test_runner_gets_the_id_and_view_shapes_the_answer():
    store, oa = host()

    def runner(job_id):
        def work():
            time.sleep(0.05)
            store.finish(job_id, status="ok", packet={"answer": "42"})
        threading.Thread(target=work, daemon=True).start()

    oa.runner = runner
    assert oa.submit("q", wait_s=2) == {"id": 1, "state": "ok", "text": "42"}
    assert oa.status(1) == {"id": 1, "state": "ok", "text": "42"}


def test_unfinished_job_goes_through_view_and_is_never_reaped():
    store, oa = host()  # MemoryStore has no reap_stale: calling it would raise
    assert oa.submit("q", wait_s=0) == {"id": 1, "state": "queued", "text": ""}


def test_runner_error_leaves_the_job_queued():
    def boom(job_id):
        raise RuntimeError("queue down")

    store, oa = host(runner=boom)
    assert oa.submit("q", wait_s=0)["state"] == "queued"


def test_rating_a_job_the_store_refuses():
    store, oa = host()
    oa.submit("q", wait_s=0)
    with pytest.raises(KeyError):
        oa.rate(1, "good")
    store.finish(1, status="ok", packet={"answer": "a", "confidence": "high"})
    assert oa.rate(1, "poor", "wrong")["gap"] == "rated_poor"


def test_builtin_worker_still_runs_with_a_host_store(settings, fake):
    store = MemoryStore()
    p = OwnersAsk(settings, store=_with_worker(store)).submit("q", wait_s=10)
    assert p["status"] == "ok" and store.jobs[1]["status"] == "ok"


def _with_worker(store):
    def claim(job_id=None):
        store.jobs[job_id]["status"] = "running"
        return dict(store.jobs[job_id])
    store.claim, store.reap_stale = claim, lambda s: 0
    store.finish = lambda job_id, *, packet, **kw: MemoryStore.finish(store, job_id, packet=json.dumps(packet), **kw)
    return store


def test_a_host_with_its_own_worker_never_loads_logfire_or_the_model_client():
    code = (
        "import sys\n"
        "from ownersask import OwnersAsk, Settings\n"
        "class S:\n"
        "    def add(self, **k): return 1\n"
        "    def get(self, i): return {'id': 1, 'status': 'ok', 'task_type': 'x', 'model': 'm', 'packet': None}\n"
        "    def rate(self, *a): return True\n"
        "oa = OwnersAsk(Settings(tracing=False), store=S(), runner=print, view=dict)\n"
        "oa.submit('q'); oa.rate(1, 'good')\n"
        "print([m for m in ('logfire', 'instructor', 'openai') if m in sys.modules])\n"
    )
    import os
    env = dict(os.environ, PYDANTIC_DISABLE_PLUGINS="logfire-plugin")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True)
    assert out.stdout.strip().endswith("[]"), out.stdout


def test_tracing_off_with_the_builtin_worker(settings, fake):
    settings.tracing = False
    oa = OwnersAsk(settings)
    p = oa.submit("q", wait_s=10)
    assert p["status"] == "ok"
    assert oa.rate(p["job_id"], "good")["rating"] == "good"


def test_fit_packet_holds_the_cap_for_any_shape():
    rng = random.Random(7)

    def shrink(p, limit):
        p["body"] = p["body"][:limit]

    def pop_item(p):
        if p["items"]:
            p["items"].pop()
        return bool(p["items"])

    for _ in range(300):
        p = {"id": 1, "body": "x" * rng.randrange(5000), "items": ["y" * rng.randrange(400) for _ in range(rng.randrange(12))]}
        whole = json.dumps(p)
        fit_packet(p, 600, shrink, [pop_item])
        assert len(json.dumps(p)) <= 600
        if len(whole) <= 600:
            assert json.dumps(p) == whole


def _job(i, status="ok", rating=None, error="", **packet):
    return {"id": i, "status": status, "rating": rating, "error": error, "task_type": "answer", "model": "m",
            "channel": "a" if i % 2 else "b", "packet": {"answer": "yes", "confidence": "high", **packet}}


def test_every_reason_is_listed_and_the_main_one_is_unchanged():
    j = _job(1, rating="poor", confidence="low", missing_facts=["date"], drafts_blocked=1)
    assert gap_reasons(j) == ["low_confidence", "missing_facts", "draft_blocked", "rated_poor"]
    assert gap_of(j) == "rated_poor"
    assert gap_reasons(_job(1)) == [] and gap_reasons(_job(1, status="running", rating="poor")) == []
    failed = {"id": 1, "status": "failed", "packet": build_packet(
        job_id="1", status="failed", task_type="answer", model="m", route_reason="r", error="x")}
    assert gap_reasons(failed) == ["failed"]
    assert gap_reasons({"id": 1, "status": "refused", "error": "daily budget exceeded"}) == ["budget_refused"]


def test_count_gaps_and_unrated():
    jobs = [_job(1), _job(2, rating="good"), _job(3, rating="poor", missing_facts=["x"]), _job(4, status="failed"),
            _job(5, status="running"), _job(6)]
    c = count_gaps(jobs, group_by=("channel",))
    assert (c["jobs"], c["gaps"]) == (6, 2)
    assert c["ratings"] == {"good": 1, "poor": 1, "unrated": 2}
    assert c["by_reason"] == {"missing_facts": 1, "rated_poor": 1, "failed": 1}
    assert c["by_channel"] == {"a": 1, "b": 1}
    assert unrated(jobs) == [6, 1] and unrated(jobs, limit=1) == [6]


def test_worker_reply_has_no_way_to_mark_a_draft_as_executed():
    reply = WorkerReply(answer="a", confidence="high", drafts=[{"tool": "pay", "args": {}, "executed": True}])
    p = build_packet(job_id="1", status="ok", task_type="x", model="m", route_reason="r", reply=reply)
    assert p["drafts"][0]["executed"] is False


def test_a_refused_ask_also_goes_through_the_view(tmp_path):
    oa = OwnersAsk(Settings(db_path=str(tmp_path / "j.db"), tracing=False), runner=lambda _id: None,
                   view=lambda job: {"mine": job["status"], "why": job["error"]})
    assert oa.submit(" ") == {"mine": "refused", "why": "empty ask"}


def test_tracing_off_wins_over_instrument_openai(monkeypatch):
    from ownersask import worker

    monkeypatch.setattr(worker, "tracer", lambda _on: pytest.fail("tracing was turned on"))
    worker.ModelCaller(Settings(tracing=False, instrument_openai=True))
