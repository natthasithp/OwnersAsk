"""The public API: submit a task, wait or poll, rate the result, read the report."""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Literal, Optional

from . import gaps
from .budget import KeyBudget, key_budget
from .config import Route, Settings, route
from .packet import build_packet
from .store import FINAL, JobId, JobStore, Store
from .tracing import tracer

if TYPE_CHECKING:  # the worker pulls in instructor and openai: loaded on first use
    from .worker import ModelCaller

log = logging.getLogger("ownersask")

Verdict = Literal["good", "poor"]

#: Smallest packet cap accepted: job facts (id, status, model, cost) are never
#: dropped, so a packet cannot shrink below a few hundred characters.
MIN_PACKET_CAP = 500
#: Longest task_type or model name accepted; they are echoed in every packet.
NAME_CAP = 64


class OwnersAsk:
    """Hand a whole task to a cheaper model and get a capped packet back.

    By default each submitted job runs on a background thread in this
    process. Pass ``inline_worker=False`` to only queue jobs and run them
    elsewhere with ``ownersask worker``.

    A host with its own job system can plug it in (all optional):

    - ``store``: any object with the ``JobStore`` methods, instead of SQLite.
    - ``runner``: called with the job id once the job is stored, instead of the
      built-in worker. It must start the work and return at once; the host then
      moves the job to a final status in its store. If it raises, the error is
      logged and the job stays queued.
    - ``view``: called with the stored job to build what ``submit`` and
      ``status`` return, instead of the stored packet. Use ``fit_packet`` in it
      to keep the size cap.
    """

    def __init__(
        self,
        settings: Optional[Settings] = None,
        *,
        inline_worker: bool = True,
        store: Optional[JobStore] = None,
        runner: Optional[Callable[[JobId], Any]] = None,
        view: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None,
    ) -> None:
        self.settings = settings or Settings.from_env()
        if self.settings.packet_cap < MIN_PACKET_CAP:
            raise ValueError(f"packet_cap must be at least {MIN_PACKET_CAP}, got {self.settings.packet_cap}")
        self.store: Any = store if store is not None else Store(self.settings.db_path)
        self.runner = runner
        self.view = view
        self.trace = tracer(self.settings.tracing)
        self.inline_worker = inline_worker
        self._caller: Optional["ModelCaller"] = None
        self._caller_lock = threading.Lock()

    # -- model side -----------------------------------------------------
    @property
    def caller(self) -> "ModelCaller":
        from .worker import ModelCaller

        with self._caller_lock:
            if self._caller is None:
                self._caller = ModelCaller(self.settings)
            return self._caller

    def _run(self, job_id: str) -> None:
        self.run(job_id)

    def _execute(self, job: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        if job is None:
            return None
        from .worker import fail_job, run_job

        try:
            caller = self.caller
        except Exception as exc:  # a bad setting fails the job, never strands it
            return fail_job(self.store, self.settings, job, f"{type(exc).__name__}: {exc}")
        return run_job(self.store, caller, job)

    def _reap(self) -> None:
        if self.runner is not None:
            return  # the host's own job system decides when a job is dead
        self.store.reap_stale(self.settings.timeout_s * 2 + 60)

    def run(self, job_id: str) -> Optional[dict[str, Any]]:
        """Run one queued job in the current thread. None if it was not queued."""
        return self._execute(self.store.claim(job_id))

    def run_next(self) -> Optional[dict[str, Any]]:
        """Claim and run the oldest queued job. Returns its packet, or None."""
        self._reap()
        return self._execute(self.store.claim())

    # -- caller side ----------------------------------------------------
    def route(self, task_type: str, model: Optional[str] = None) -> Route:
        return route(task_type, self.settings.routes, self.settings.default_model, model)

    def submit(
        self,
        ask: str,
        *,
        task_type: str = "answer",
        context: str = "",
        model: Optional[str] = None,
        wait_s: Optional[float] = None,
    ) -> dict[str, Any]:
        """Queue a task and wait up to ``wait_s`` seconds for its packet.

        ``wait_s`` defaults to ``settings.wait_max_s`` and is never longer.
        If the job is still running, the packet has status ``queued`` or
        ``running``; poll it with ``status(job_id)``.
        """
        s = self.settings
        r = self.route(task_type, model)
        refusal = ""
        if not ask.strip():
            refusal = "empty ask"
        elif len(ask) > s.ask_cap:
            refusal = f"ask is {len(ask)} characters; the cap is {s.ask_cap}. Split the task."
        elif len(context) > s.context_cap:
            refusal = f"context is {len(context)} characters; the cap is {s.context_cap}."
        elif len(task_type) > NAME_CAP:
            refusal = f"task_type is {len(task_type)} characters; the cap is {NAME_CAP}."
        elif len(r.model) > NAME_CAP:
            refusal = f"model is {len(r.model)} characters; the cap is {NAME_CAP}."
        with self.trace.span("ownersask submit {task_type}", task_type=task_type, model=r.model):
            if refusal:
                tt, mdl, why = task_type[:NAME_CAP], r.model[:NAME_CAP], r.reason[:NAME_CAP]
                job_id = self.store.add(
                    task_type=tt, ask=ask[: s.ask_cap], context="", model=mdl,
                    route_reason=why, status="refused", error=refusal,
                )
                packet = build_packet(
                    job_id=job_id, status="refused", task_type=tt, model=mdl,
                    route_reason=why, error=refusal, cap=s.packet_cap,
                )
                self.store.finish(job_id, status="refused", packet=packet, error=refusal)
                job = self.store.get(job_id) if self.view is not None else None
                return self.view(job) if self.view is not None and job is not None else packet
            job_id = self.store.add(
                task_type=task_type, ask=ask, context=context, model=r.model, route_reason=r.reason
            )
        if self.runner is not None:
            try:
                self.runner(job_id)
            except Exception as exc:  # the job is stored: the host can still pick it up
                log.warning("ownersask: runner did not start job %s: %s", job_id, type(exc).__name__)
        elif self.inline_worker:
            threading.Thread(target=self._run, args=(job_id,), daemon=True, name=f"ownersask-{job_id}").start()
        return self.status(job_id, wait_s=s.wait_max_s if wait_s is None else wait_s)

    def status(self, job_id: JobId, *, wait_s: float = 0.0) -> dict[str, Any]:
        """Return the job's packet, waiting up to ``wait_s`` (capped) for it to finish."""
        deadline = time.monotonic() + max(0.0, min(wait_s, self.settings.wait_max_s))
        self._reap()  # a job whose worker died must not read as running forever
        while True:
            job = self.store.get(job_id)
            if job is None:
                raise KeyError(f"no job {job_id!r}")
            if self.view is not None and (job["status"] in FINAL or time.monotonic() >= deadline):
                return self.view(job)
            if job["status"] in FINAL:
                if job["packet"]:
                    return json.loads(job["packet"])
                # Reaped job (its worker died): it has no stored packet, so build one.
                return build_packet(
                    job_id=job_id, status=job["status"], task_type=job["task_type"],
                    model=job["model"], route_reason=job["route_reason"],
                    error=job["error"] or "", cap=self.settings.packet_cap,
                )
            if time.monotonic() >= deadline:
                return {
                    "job_id": job_id,
                    "status": job["status"],
                    "task_type": job["task_type"],
                    "model": job["model"],
                    "route_reason": job["route_reason"],
                    "note": "Still working. Call status(job_id) again later.",
                }
            time.sleep(self.settings.poll_s)

    def rate(self, job_id: JobId, verdict: Verdict, reason: str = "") -> dict[str, Any]:
        """Record the caller's verdict on a result. It feeds the gap report.

        The rating is also sent to Logfire as a log inside the job's trace,
        so it sits next to the model call it judges.
        """
        if verdict not in ("good", "poor"):
            raise ValueError("verdict must be 'good' or 'poor'")
        job = self.store.get(job_id)
        if job is None:
            raise KeyError(f"no job {job_id!r}")
        if not self.store.rate(job_id, verdict, reason[:500]):
            raise KeyError(f"job {job_id!r} cannot be rated")
        attrs = {
            "job_id": job_id,
            "task_type": job["task_type"],
            "model": job["model"],
            "verdict": verdict,
            "reason": reason[:500],
            "gen_ai.evaluation.name": "caller_rating",
            "gen_ai.evaluation.score.value": 1.0 if verdict == "good" else 0.0,
            "gen_ai.evaluation.score.label": verdict,
        }
        ctx = json.loads(job["trace_ctx"]) if self.settings.tracing and job.get("trace_ctx") else None
        if ctx:
            with self.trace.attach_context(ctx):
                self.trace.info("ownersask rating {verdict} for {job_id}", **attrs)
        else:
            self.trace.info("ownersask rating {verdict} for {job_id}", **attrs)
        return {"job_id": job_id, "rating": verdict, "gap": gaps.gap_of(self.store.get(job_id) or {})}

    def report(self, days: int = 7, now: Optional[float] = None) -> dict[str, Any]:
        start, end = gaps.week_window(now, days)
        rep = gaps.report(self.store.since(start, end))
        rep["days"] = days
        return rep

    def monday_line(self, today: Optional[dt.date] = None) -> str:
        return gaps.monday_line(self.report(7), today)

    def budget(self) -> KeyBudget:
        """Spend and daily budget of the worker's LiteLLM key, read from the proxy."""
        return key_budget(self.settings.base_url, self.settings.api_key)
