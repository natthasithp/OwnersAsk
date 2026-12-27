"""The public API: submit a task, wait or poll, rate the result."""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Literal, Optional, Sequence, Union

from .packet import build_packet
from .settings import Settings
from .store import FINAL, JobId, JobStore, Store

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

    By default jobs live in SQLite and each one runs on a background thread of
    this process. A host with its own job system plugs it in (all optional):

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
        store: Optional[JobStore] = None,
        runner: Optional[Callable[[JobId], Any]] = None,
        view: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None,
    ) -> None:
        self.settings = settings or Settings()
        if self.settings.packet_cap < MIN_PACKET_CAP:
            raise ValueError(f"packet_cap must be at least {MIN_PACKET_CAP}, got {self.settings.packet_cap}")
        self.store: Any = store if store is not None else Store(self.settings.db_path)
        self.runner = runner
        self.view = view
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

    def run(self, job_id: str) -> Optional[dict[str, Any]]:
        """Run one queued job in the current thread. None if it was not queued."""
        job = self.store.claim(job_id)
        if job is None:
            return None
        from .worker import fail_job, run_job

        try:
            caller = self.caller
        except Exception as exc:  # a bad setting fails the job, never strands it
            return fail_job(self.store, self.settings, job, f"{type(exc).__name__}: {exc}")
        return run_job(self.store, caller, job)

    def _reap(self) -> None:
        if self.runner is None:  # a host's own job system decides when a job is dead
            self.store.reap_stale(self.settings.timeout_s * 2 + 60)

    # -- caller side ----------------------------------------------------
    def submit(
        self,
        ask: str,
        *,
        task_type: str = "other",
        context: str = "",
        model: Union[str, Sequence[str]] = "",
        wait_s: Optional[float] = None,
    ) -> dict[str, Any]:
        """Queue a task and wait up to ``wait_s`` seconds for its packet.

        ``wait_s`` defaults to ``settings.wait_max_s`` and is never longer.
        If the job is still running, the packet has status ``queued`` or
        ``running``; poll it with ``status(job_id)``.

        ``model`` is an alias on your proxy, or a list of them: each is tried
        in turn, as a job of its own, until one gives an answer. The last
        packet comes back. ``route_reason`` says why a model was asked.
        """
        models = [model] if isinstance(model, str) else list(model)
        if not models:
            raise ValueError("model is an empty list")
        why, packet = "first choice", {}
        for m in models:
            packet = self._submit(ask, task_type, context, m, why, wait_s)
            if packet.get("status") == "ok":
                break
            why = f"{m[:NAME_CAP]}: {packet.get('status')}"
        return packet

    def _submit(
        self, ask: str, task_type: str, context: str, model: str, why: str, wait_s: Optional[float]
    ) -> dict[str, Any]:
        s = self.settings
        refusal = ""
        if not ask.strip():
            refusal = "empty ask"
        elif len(ask) > s.ask_cap:
            refusal = f"ask is {len(ask)} characters; the cap is {s.ask_cap}. Split the task."
        elif len(context) > s.context_cap:
            refusal = f"context is {len(context)} characters; the cap is {s.context_cap}."
        elif len(task_type) > NAME_CAP:
            refusal = f"task_type is {len(task_type)} characters; the cap is {NAME_CAP}."
        elif len(model) > NAME_CAP:
            refusal = f"model is {len(model)} characters; the cap is {NAME_CAP}."
        elif not model and self.runner is None:
            refusal = "no model given"
        if refusal:
            facts = {"task_type": task_type[:NAME_CAP], "model": model[:NAME_CAP], "route_reason": why}
            job_id = self.store.add(ask=ask[: s.ask_cap], context="", status="refused", error=refusal, **facts)
            packet = build_packet(job_id=job_id, status="refused", error=refusal, cap=s.packet_cap, **facts)
            self.store.finish(job_id, status="refused", packet=packet, error=refusal)
            job = self.store.get(job_id) if self.view is not None else None
            return self.view(job) if self.view is not None and job is not None else packet
        job_id = self.store.add(task_type=task_type, ask=ask, context=context, model=model, route_reason=why)
        if self.runner is None:
            threading.Thread(target=self.run, args=(job_id,), daemon=True, name=f"ownersask-{job_id}").start()
        else:
            try:
                self.runner(job_id)
            except Exception as exc:  # the job is stored: the host can still pick it up
                log.warning("ownersask: runner did not start job %s: %s", job_id, type(exc).__name__)
        return self.status(job_id, wait_s=s.wait_max_s if wait_s is None else wait_s)

    def status(self, job_id: JobId, *, wait_s: float = 0.0) -> dict[str, Any]:
        """Return the job's packet, waiting up to ``wait_s`` (capped) for it to finish."""
        deadline = time.monotonic() + max(0.0, min(wait_s, self.settings.wait_max_s))
        self._reap()  # a job whose worker died must not read as running forever
        while True:
            job = self.store.get(job_id)
            if job is None:
                raise KeyError(f"no job {job_id!r}")
            final = job["status"] in FINAL
            if final or time.monotonic() >= deadline:
                break
            time.sleep(self.settings.poll_s)
        if self.view is not None:
            return self.view(job)
        if final and job["packet"]:
            return json.loads(job["packet"])
        facts = {k: job[k] for k in ("status", "task_type", "model", "route_reason")}
        if final:  # its worker died: no packet was stored, so build one
            return build_packet(job_id=job_id, error=job["error"] or "", cap=self.settings.packet_cap, **facts)
        return {"job_id": job_id, **facts, "note": "Still working. Call status(job_id) again later."}

    def rate(self, job_id: JobId, verdict: Verdict, reason: str = "") -> dict[str, Any]:
        """Record the caller's verdict on a result. The counts and the brake in ``gaps`` read it."""
        if verdict not in ("good", "poor"):
            raise ValueError("verdict must be 'good' or 'poor'")
        if self.store.get(job_id) is None:
            raise KeyError(f"no job {job_id!r}")
        if not self.store.rate(job_id, verdict, reason[:500]):
            raise KeyError(f"job {job_id!r} cannot be rated")
        return {"job_id": job_id, "rating": verdict}
