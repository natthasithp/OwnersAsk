"""End-to-end tests against the fake LiteLLM proxy."""

from __future__ import annotations

import json
import threading
import time

import pytest

from conftest import BUDGET_BODY, OK_REPLY
from ownersask import OwnersAsk, count_gaps, unrated
from ownersask.packet import DRAFT_NOTE
from ownersask.store import Store


def reasons(oa):
    return count_gaps(oa.store.since(0))["by_reason"]


def queued(settings):
    """an OwnersAsk whose jobs wait until the test runs them"""
    return OwnersAsk(settings, runner=lambda _id: None)


def chat_requests(fake):
    return [r for r in fake.requests if r["path"].endswith("/chat/completions")]


def test_submit_ok_returns_packet_with_cost(oa, fake):
    p = oa.submit("What is the invoice total?", context="line 3: total 1,200 due on the 5th", model="cheap")
    assert p["status"] == "ok"
    assert p["answer"] == OK_REPLY["answer"]
    assert p["confidence"] == "high"
    assert p["model"] == "cheap"
    assert p["route_reason"] == "first choice"
    assert p["cost_usd"] == pytest.approx(0.0012)
    assert p["drafts"] == [] and p["note"] == ""
    req = chat_requests(fake)[0]
    assert req["auth"] == "Bearer sk-test-worker"
    assert req["body"]["model"] == "cheap"
    user = req["body"]["messages"][-1]["content"]
    assert "invoice total" in user and "total 1,200" in user


def test_drafts_are_never_executed_and_flagged(oa, fake):
    reply = dict(OK_REPLY, drafts=[{"tool": "send_email", "args": {"to": "a@example.com"}, "why": "reply"}])
    fake.script.append({"reply": reply})
    p = oa.submit("Reply to the customer", model="cheap")
    assert p["status"] == "ok"
    assert p["drafts"] == [
        {"tool": "send_email", "args": {"to": "a@example.com"}, "why": "reply", "executed": False}
    ]
    assert p["note"] == DRAFT_NOTE
    # only the model call went out: nothing tried to run the draft
    assert [r["path"] for r in fake.requests] == ["/chat/completions"]


def test_allowed_draft_tools_drops_others(settings, fake):
    settings.allowed_draft_tools = frozenset({"send_email"})
    reply = dict(OK_REPLY, drafts=[
        {"tool": "send_email", "args": {}, "why": ""},
        {"tool": "delete_record", "args": {"id": 7}, "why": ""},
    ])
    fake.script.append({"reply": reply})
    oa = OwnersAsk(settings)
    p = oa.submit("Clean up", model="cheap")
    assert [d["tool"] for d in p["drafts"]] == ["send_email"]
    assert p["drafts_blocked"] == 1
    assert any("delete_record" in r for r in p["risks"])
    assert reasons(oa) == {"draft_blocked": 1}


def test_budget_refusal_becomes_refused(oa, fake):
    fake.script.append({"status": 400, "body": BUDGET_BODY})
    p = oa.submit("anything", model="cheap")
    assert p["status"] == "refused"
    assert "budget" in p["error"]
    assert reasons(oa) == {"budget_refused": 1}


def test_other_http_error_becomes_failed(oa, fake):
    fake.script.append({"status": 500, "body": {"error": {"message": "upstream down"}}})
    p = oa.submit("anything", model="cheap")
    assert p["status"] == "failed"
    assert "InternalServerError" in p["error"]


def test_invalid_reply_after_retries_fails(oa, fake):
    fake.script += [{"raw": '{"answer": 5}'}, {"raw": '{"nope": true}'}]
    p = oa.submit("anything", model="cheap")
    assert p["status"] == "failed"
    assert len(chat_requests(fake)) == 2  # one try + max_retries=1


def test_retry_cost_adds_up(oa, fake):
    fake.script += [{"raw": '{"answer": 5}', "cost": "0.001"}, {"reply": OK_REPLY, "cost": "0.002"}]
    p = oa.submit("anything", model="cheap")
    assert p["status"] == "ok"
    assert p["cost_usd"] == pytest.approx(0.003)


def test_timeout_becomes_timed_out(settings, fake):
    settings.timeout_s = 0.5
    fake.script.append({"delay": 2.0, "reply": OK_REPLY})
    p = OwnersAsk(settings).submit("slow one", model="cheap")
    assert p["status"] == "timed_out"


def test_input_caps_refuse_without_model_call(oa, fake):
    p = oa.submit("x" * (oa.settings.ask_cap + 1), model="cheap")
    assert p["status"] == "refused" and "cap" in p["error"]
    p = oa.submit("ok", context="y" * (oa.settings.context_cap + 1), model="cheap")
    assert p["status"] == "refused"
    assert oa.submit("   ", model="cheap")["status"] == "refused"
    assert chat_requests(fake) == []
    assert reasons(oa) == {"refused": 3}


def test_status_while_running_then_done(oa, fake):
    fake.script.append({"delay": 1.0, "reply": OK_REPLY})
    p = oa.submit("slowish", wait_s=0, model="cheap")
    assert p["status"] in ("queued", "running") and "Still working" in p["note"]
    done = oa.status(p["job_id"], wait_s=5)
    assert done["status"] == "ok"


def test_wait_is_capped(settings, fake):
    settings.wait_max_s = 0.3
    fake.script.append({"delay": 2.0, "reply": OK_REPLY})
    oa = OwnersAsk(settings)
    t = time.monotonic()
    p = oa.submit("slow", wait_s=100, model="cheap")
    assert time.monotonic() - t < 1.5
    assert p["status"] in ("queued", "running")


def test_unknown_job_raises(oa):
    with pytest.raises(KeyError):
        oa.status("nope")
    with pytest.raises(KeyError):
        oa.rate("nope", "good")


def test_reap_stale_marks_dead_worker_jobs(settings):
    oa = queued(settings)
    p = oa.submit("stuck", wait_s=0, model="cheap")
    assert oa.store.claim(p["job_id"]) is not None
    assert oa.store.reap_stale(-1) == 1
    packet = oa.status(p["job_id"])
    assert packet["status"] == "timed_out"
    assert "worker stopped" in packet["error"]
    assert reasons(oa) == {"timed_out": 1}


# -- edge cases found by the second review ---------------------------------


def _age_running_jobs(settings, seconds):
    import sqlite3

    with sqlite3.connect(settings.db_path) as c:
        c.execute("UPDATE jobs SET started_at = started_at - ? WHERE status = 'running'", (seconds,))


def test_status_reaps_job_stuck_running(settings):
    oa = queued(settings)
    p = oa.submit("stuck", wait_s=0, model="cheap")
    assert oa.store.claim(p["job_id"]) is not None
    _age_running_jobs(settings, settings.timeout_s * 2 + 120)
    assert oa.status(p["job_id"])["status"] == "running"  # a host's runner owns its jobs
    oa.runner = None
    packet = oa.status(p["job_id"])
    assert packet["status"] == "timed_out"
    assert oa.store.get(p["job_id"])["status"] == "timed_out"


def test_status_leaves_fresh_running_job_alone(settings):
    oa = queued(settings)
    p = oa.submit("busy", wait_s=0, model="cheap")
    assert oa.store.claim(p["job_id"]) is not None
    assert oa.status(p["job_id"])["status"] == "running"


def test_bad_config_inline_worker_does_not_strand_job(settings, fake):
    settings.base_url = "not a url\n"
    oa = OwnersAsk(settings)
    p = oa.submit("anything", wait_s=5, model="cheap")
    assert p["status"] == "failed"
    assert p["error"]


def test_finalisation_error_still_ends_job(settings, fake, monkeypatch):
    import ownersask.worker as worker

    real = worker.build_packet
    calls = {"n": 0}

    def flaky(**kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("packet build broke")
        return real(**kw)

    monkeypatch.setattr(worker, "build_packet", flaky)
    fake.script.append({"reply": OK_REPLY})
    oa = queued(settings)
    p = oa.submit("anything", wait_s=0, model="cheap")
    packet = oa.run(p["job_id"])
    assert packet["status"] == "failed"
    assert "packet build broke" in packet["error"]
    assert oa.store.get(p["job_id"])["status"] == "failed"


@pytest.mark.parametrize("field", ["task_type", "model"])
def test_long_task_type_or_model_is_refused_and_capped(settings, field):
    settings.packet_cap = 700
    oa = queued(settings)
    p = oa.submit("anything", wait_s=0, **{field: "x" * 5000})
    assert p["status"] == "refused"
    assert field in p["error"]
    assert len(json.dumps(p, ensure_ascii=False)) <= 700


def test_packet_cap_has_a_floor(settings):
    settings.packet_cap = 300
    with pytest.raises(ValueError, match="packet_cap"):
        OwnersAsk(settings)


def test_still_running_packet_fits_the_cap(settings):
    settings.packet_cap = 500
    oa = queued(settings)
    p = oa.submit("anything", task_type="t" * 64, wait_s=0, model="cheap")
    assert p["status"] == "queued"
    assert len(json.dumps(p, ensure_ascii=False)) <= 500


def test_non_json_reply_gives_a_readable_error(oa, fake):
    fake.script += [{"raw": "hello there"}, {"raw": "still not json"}]
    p = oa.submit("anything", model="cheap")
    assert p["status"] == "failed"
    assert not p["error"].startswith("StopIteration")
    assert "schema" in p["error"]


@pytest.mark.parametrize("field", ["task_type", "model"])
def test_long_name_refusal_fits_the_cap_floor(settings, field):
    settings.packet_cap = 500
    oa = queued(settings)
    p = oa.submit("anything", wait_s=0, **{field: "x" * 5000})
    assert p["status"] == "refused"
    assert len(json.dumps(p, ensure_ascii=False)) <= 500


def test_a_list_of_models_is_tried_in_turn_and_each_try_is_a_job(oa, fake):
    fake.script += [{"status": 429, "body": {"error": {"message": "too many requests"}}}, {"reply": OK_REPLY}]
    p = oa.submit("x", task_type="log", model=["first", "spare", "never"])
    assert (p["status"], p["model"], p["route_reason"]) == ("ok", "spare", "first: failed")
    assert [(j["model"], j["status"]) for j in oa.store.since(0)] == [("first", "failed"), ("spare", "ok")]
    assert reasons(oa) == {"failed": 1}


def test_when_no_model_answers_the_last_packet_comes_back(oa, fake):
    fake.script += [{"status": 500}, {"status": 500}]
    p = oa.submit("x", model=["a", "b"])
    assert p["status"] == "failed" and p["model"] == "b"


def test_a_job_needs_a_model(oa, fake):
    assert oa.submit("x")["error"] == "no model given"
    with pytest.raises(ValueError):
        oa.submit("x", model=[])
    assert chat_requests(fake) == []


def test_ratings_feed_the_counts(oa, fake):
    good, poor, _ = (oa.submit(x, model="cheap") for x in "abc")
    assert oa.rate(good["job_id"], "good") == {"job_id": good["job_id"], "rating": "good"}
    oa.rate(poor["job_id"], "poor", "wrong total")
    with pytest.raises(ValueError):
        oa.rate(good["job_id"], "meh")  # type: ignore[arg-type]
    jobs = oa.store.since(0)
    assert count_gaps(jobs)["ratings"] == {"good": 1, "poor": 1, "unrated": 1}
    assert len(unrated(jobs)) == 1 and jobs[1]["rating_reason"] == "wrong total"


def test_a_job_is_claimed_once(tmp_path):
    store = Store(str(tmp_path / "j.sqlite3"))
    ids = [store.add(task_type="answer", ask=str(i), context="", model="m", route_reason="r") for i in range(20)]
    claimed: list[str] = []

    def worker():
        for i in ids:
            if store.claim(i):
                claimed.append(i)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(claimed) == sorted(ids)


def test_a_job_table_of_0_2_keeps_working(settings, fake):
    """0.2 had one more column; the rows and the ratings in it stay readable and new jobs go in"""
    import sqlite3

    Store(settings.db_path)
    with sqlite3.connect(settings.db_path) as c:
        c.execute("ALTER TABLE jobs ADD COLUMN trace_ctx TEXT")
        c.execute("INSERT INTO jobs (id, created_at, task_type, ask, model, route_reason, status, packet, trace_ctx)"
                  " VALUES ('old', 1, 'log', 'x', 'm', 'override', 'ok', '{\"answer\": \"42\"}', '{}')")
    oa = OwnersAsk(settings)
    assert oa.status("old")["answer"] == "42" and oa.rate("old", "good")["rating"] == "good"
    assert oa.submit("new", model="cheap")["status"] == "ok"
