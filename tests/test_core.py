"""End-to-end tests against the fake LiteLLM proxy."""

from __future__ import annotations

import datetime as dt
import json
import threading
import time

import pytest

from conftest import BUDGET_BODY, OK_REPLY
from ownersask import OwnersAsk, Settings
from ownersask.packet import DRAFT_NOTE
from ownersask.store import Store


def chat_requests(fake):
    return [r for r in fake.requests if r["path"].endswith("/chat/completions")]


def test_submit_ok_returns_packet_with_cost(oa, fake):
    p = oa.submit("What is the invoice total?", context="line 3: total 1,200 due on the 5th")
    assert p["status"] == "ok"
    assert p["answer"] == OK_REPLY["answer"]
    assert p["confidence"] == "high"
    assert p["model"] == "cheap"
    assert p["route_reason"] == "route table: answer"
    assert p["cost_usd"] == pytest.approx(0.0012)
    assert p["drafts"] == [] and p["note"] == ""
    req = chat_requests(fake)[0]
    assert req["auth"] == "Bearer sk-test-worker"
    assert req["body"]["model"] == "cheap"
    user = req["body"]["messages"][-1]["content"]
    assert "invoice total" in user and "total 1,200" in user


def test_route_table_override_and_default(oa, fake):
    assert oa.submit("Find sources", task_type="research")["model"] == "mid"
    p = oa.submit("x", task_type="unknown_kind")
    assert p["model"] == "cheap" and p["route_reason"].startswith("default")
    p = oa.submit("x", model="special")
    assert p["model"] == "special" and p["route_reason"] == "override"
    assert [r["body"]["model"] for r in chat_requests(fake)] == ["mid", "cheap", "special"]


def test_json_mode_works(settings, fake):
    settings.instructor_mode = "json"
    p = OwnersAsk(settings).submit("hello")
    assert p["status"] == "ok"
    assert "tools" not in chat_requests(fake)[0]["body"]


def test_drafts_are_never_executed_and_flagged(oa, fake):
    reply = dict(OK_REPLY, drafts=[{"tool": "send_email", "args": {"to": "a@example.com"}, "why": "reply"}])
    fake.script.append({"reply": reply})
    p = oa.submit("Reply to the customer")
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
    p = oa.submit("Clean up")
    assert [d["tool"] for d in p["drafts"]] == ["send_email"]
    assert p["drafts_blocked"] == 1
    assert any("delete_record" in r for r in p["risks"])
    assert oa.report()["by_reason"] == {"draft_blocked": 1}


def test_budget_refusal_becomes_refused(oa, fake):
    fake.script.append({"status": 400, "body": BUDGET_BODY})
    p = oa.submit("anything")
    assert p["status"] == "refused"
    assert "budget" in p["error"]
    assert oa.report()["by_reason"] == {"budget_refused": 1}


def test_other_http_error_becomes_failed(oa, fake):
    fake.script.append({"status": 500, "body": {"error": {"message": "upstream down"}}})
    p = oa.submit("anything")
    assert p["status"] == "failed"
    assert "InternalServerError" in p["error"]


def test_invalid_reply_after_retries_fails(oa, fake):
    fake.script += [{"raw": '{"answer": 5}'}, {"raw": '{"nope": true}'}]
    p = oa.submit("anything")
    assert p["status"] == "failed"
    assert len(chat_requests(fake)) == 2  # one try + max_retries=1


def test_retry_cost_adds_up(oa, fake):
    fake.script += [{"raw": '{"answer": 5}', "cost": "0.001"}, {"reply": OK_REPLY, "cost": "0.002"}]
    p = oa.submit("anything")
    assert p["status"] == "ok"
    assert p["cost_usd"] == pytest.approx(0.003)


def test_timeout_becomes_timed_out(settings, fake):
    settings.timeout_s = 0.5
    fake.script.append({"delay": 2.0, "reply": OK_REPLY})
    p = OwnersAsk(settings).submit("slow one")
    assert p["status"] == "timed_out"


def test_input_caps_refuse_without_model_call(oa, fake):
    p = oa.submit("x" * (oa.settings.ask_cap + 1))
    assert p["status"] == "refused" and "cap" in p["error"]
    p = oa.submit("ok", context="y" * (oa.settings.context_cap + 1))
    assert p["status"] == "refused"
    assert oa.submit("   ")["status"] == "refused"
    assert chat_requests(fake) == []
    assert oa.report()["by_reason"] == {"refused": 3}


def test_status_while_running_then_done(oa, fake):
    fake.script.append({"delay": 1.0, "reply": OK_REPLY})
    p = oa.submit("slowish", wait_s=0)
    assert p["status"] in ("queued", "running") and "Still working" in p["note"]
    done = oa.status(p["job_id"], wait_s=5)
    assert done["status"] == "ok"


def test_wait_is_capped(settings, fake):
    settings.wait_max_s = 0.3
    fake.script.append({"delay": 2.0, "reply": OK_REPLY})
    oa = OwnersAsk(settings)
    t = time.monotonic()
    p = oa.submit("slow", wait_s=100)
    assert time.monotonic() - t < 1.5
    assert p["status"] in ("queued", "running")


def test_unknown_job_raises(oa):
    with pytest.raises(KeyError):
        oa.status("nope")
    with pytest.raises(KeyError):
        oa.rate("nope", "good")


def test_rate_feeds_gap_report_and_monday_line(oa, fake):
    good = oa.submit("a")
    poor = oa.submit("b")
    fake.script.append({"reply": dict(OK_REPLY, confidence="low")})
    low = oa.submit("c", task_type="report")
    assert oa.rate(good["job_id"], "good")["gap"] is None
    assert oa.rate(poor["job_id"], "poor", "wrong total")["gap"] == "rated_poor"
    with pytest.raises(ValueError):
        oa.rate(low["job_id"], "meh")  # type: ignore[arg-type]
    rep = oa.report()
    assert rep["jobs"] == 3 and rep["gaps"] == 2
    assert rep["by_reason"] == {"rated_poor": 1, "low_confidence": 1}
    assert rep["ratings"] == {"good": 1, "poor": 1}
    assert rep["by_task_type"]["report"] == {"jobs": 1, "gaps": 1, "low_confidence": 1}
    assert rep["cost_usd_by_model"]["cheap"] == pytest.approx(0.0036)
    assert any(e["detail"] == "wrong total" for e in rep["examples"])
    monday = dt.date(2026, 12, 21)
    assert monday.weekday() == 0
    line = oa.monday_line(monday)
    assert line.startswith("OwnersAsk, last 7 days: 3 jobs, 2 gaps")
    assert "weakest task type: report (1/1)" in line
    assert oa.monday_line(monday + dt.timedelta(days=1)) == ""


def test_report_window_excludes_old_jobs(oa, fake):
    oa.submit("a")
    assert oa.report(7, now=time.time() + 8 * 86400)["jobs"] == 0


def test_rating_is_logged_in_job_trace(oa, fake, capfire):
    p = oa.submit("a")
    oa.rate(p["job_id"], "poor", "missed the date")
    spans = capfire.exporter.exported_spans_as_dict()
    job = next(s for s in spans if s["name"] == "ownersask job {task_type} on {model}")
    rating = next(s for s in spans if s["name"] == "ownersask rating {verdict} for {job_id}")
    assert rating["context"]["trace_id"] == job["context"]["trace_id"]
    attrs = rating["attributes"]
    assert attrs["gen_ai.evaluation.name"] == "caller_rating"
    assert attrs["gen_ai.evaluation.score.value"] == 0.0
    assert attrs["reason"] == "missed the date"
    assert job["attributes"]["status"] == "ok"
    assert job["attributes"]["cost_usd"] == pytest.approx(0.0012)


def test_queue_mode_and_run_next(settings, fake):
    oa = OwnersAsk(settings, inline_worker=False)
    p = oa.submit("queued job", wait_s=0)
    assert p["status"] == "queued"
    assert chat_requests(fake) == []
    done = oa.run_next()
    assert done is not None and done["status"] == "ok"
    assert oa.run_next() is None
    assert oa.status(p["job_id"])["status"] == "ok"


def test_claim_is_atomic(tmp_path):
    store = Store(str(tmp_path / "j.sqlite3"))
    ids = [store.add(task_type="answer", ask=str(i), context="", model="m", route_reason="r") for i in range(20)]
    claimed: list[str] = []
    lock = threading.Lock()

    def worker():
        while True:
            job = store.claim()
            if job is None:
                return
            with lock:
                claimed.append(job["id"])

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(claimed) == sorted(ids)  # every job exactly once


def test_reap_stale_marks_dead_worker_jobs(settings):
    oa = OwnersAsk(settings, inline_worker=False)
    p = oa.submit("stuck", wait_s=0)
    assert oa.store.claim(p["job_id"]) is not None
    assert oa.store.reap_stale(-1) == 1
    packet = oa.status(p["job_id"])
    assert packet["status"] == "timed_out"
    assert "worker stopped" in packet["error"]
    assert oa.report()["by_reason"] == {"timed_out": 1}


def test_budget_reads_key_info(oa, fake):
    b = oa.budget()
    assert b.spend == 1.25 and b.max_budget == 3.0 and b.remaining == pytest.approx(1.75)
    assert b.budget_duration == "1d"
    assert fake.requests[-1]["auth"] == "Bearer sk-test-worker"


def test_settings_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("OWNERSASK_BASE_URL", "http://proxy:4000")
    monkeypatch.setenv("OWNERSASK_ROUTES", json.dumps({"answer": "small"}))
    monkeypatch.setenv("OWNERSASK_ALLOWED_DRAFT_TOOLS", "send_email, create_note")
    monkeypatch.setenv("OWNERSASK_PACKET_CAP", "2000")
    s = Settings.from_env(db_path=str(tmp_path / "x.db"))
    assert s.base_url == "http://proxy:4000"
    assert s.routes == {"answer": "small"}
    assert s.allowed_draft_tools == frozenset({"send_email", "create_note"})
    assert s.packet_cap == 2000
    with pytest.raises(TypeError):
        Settings.from_env(no_such_setting=1)


# -- edge cases found by the second review ---------------------------------


def _age_running_jobs(settings, seconds):
    import sqlite3

    with sqlite3.connect(settings.db_path) as c:
        c.execute("UPDATE jobs SET started_at = started_at - ? WHERE status = 'running'", (seconds,))


def test_status_reaps_job_stuck_running(settings):
    oa = OwnersAsk(settings, inline_worker=False)
    p = oa.submit("stuck", wait_s=0)
    assert oa.store.claim(p["job_id"]) is not None
    _age_running_jobs(settings, settings.timeout_s * 2 + 120)
    packet = oa.status(p["job_id"])
    assert packet["status"] == "timed_out"
    assert oa.store.get(p["job_id"])["status"] == "timed_out"


def test_status_leaves_fresh_running_job_alone(settings):
    oa = OwnersAsk(settings, inline_worker=False)
    p = oa.submit("busy", wait_s=0)
    assert oa.store.claim(p["job_id"]) is not None
    assert oa.status(p["job_id"])["status"] == "running"


def test_bad_config_fails_job_instead_of_raising(settings, fake):
    settings.instructor_mode = "bogus"
    oa = OwnersAsk(settings, inline_worker=False)
    p = oa.submit("anything", wait_s=0)
    packet = oa.run_next()
    assert packet is not None and packet["status"] == "failed"
    assert "instructor_mode" in packet["error"]
    assert oa.store.get(p["job_id"])["status"] == "failed"


def test_bad_config_inline_worker_does_not_strand_job(settings, fake):
    settings.instructor_mode = "bogus"
    oa = OwnersAsk(settings)
    p = oa.submit("anything", wait_s=5)
    assert p["status"] == "failed"
    assert "instructor_mode" in p["error"]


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
    oa = OwnersAsk(settings, inline_worker=False)
    p = oa.submit("anything", wait_s=0)
    packet = oa.run_next()
    assert packet["status"] == "failed"
    assert "packet build broke" in packet["error"]
    assert oa.store.get(p["job_id"])["status"] == "failed"


@pytest.mark.parametrize("field", ["task_type", "model"])
def test_long_task_type_or_model_is_refused_and_capped(settings, field):
    settings.packet_cap = 700
    oa = OwnersAsk(settings, inline_worker=False)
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
    oa = OwnersAsk(settings, inline_worker=False)
    p = oa.submit("anything", task_type="t" * 64, wait_s=0)
    assert p["status"] == "queued"
    assert len(json.dumps(p, ensure_ascii=False)) <= 500


def test_non_json_reply_gives_a_readable_error(oa, fake):
    fake.script += [{"raw": "hello there"}, {"raw": "still not json"}]
    p = oa.submit("anything")
    assert p["status"] == "failed"
    assert not p["error"].startswith("StopIteration")
    assert "schema" in p["error"]


def test_context_cap_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("OWNERSASK_CONTEXT_CAP", "20000")
    s = Settings.from_env(db_path=str(tmp_path / "x.db"))
    assert s.context_cap == 20000


@pytest.mark.parametrize("field", ["task_type", "model"])
def test_long_name_refusal_fits_the_cap_floor(settings, field):
    settings.packet_cap = 500
    oa = OwnersAsk(settings, inline_worker=False)
    p = oa.submit("anything", wait_s=0, **{field: "x" * 5000})
    assert p["status"] == "refused"
    assert len(json.dumps(p, ensure_ascii=False)) <= 500
