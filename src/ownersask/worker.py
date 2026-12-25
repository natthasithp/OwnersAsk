"""Run one job: call the cheap model through LiteLLM, validate, store a packet.

The model call goes through the OpenAI client pointed at a LiteLLM proxy,
wrapped by instructor so the reply must match ``WorkerReply``. The cost of
the call is read from LiteLLM's ``x-litellm-response-cost`` header. Nothing
here executes a draft: drafts are data in the packet.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

import httpx
import instructor
import openai
from instructor.core.exceptions import InstructorRetryException

from .budget import is_budget_refusal
from .config import Settings
from .packet import WorkerReply, build_packet
from .store import JobStore
from .tracing import tracer

log = logging.getLogger("ownersask")

COST_HEADER = "x-litellm-response-cost"


class _CostCapture:
    """httpx response hook that keeps the last LiteLLM cost header per thread."""

    def __init__(self) -> None:
        self._local = threading.local()

    def reset(self) -> None:
        self._local.cost = None

    @property
    def cost(self) -> Optional[float]:
        return getattr(self._local, "cost", None)

    def __call__(self, response: httpx.Response) -> None:
        raw = response.headers.get(COST_HEADER)
        if raw is None:
            return
        try:
            cost = float(raw)
        except ValueError:
            log.warning("ownersask: unreadable %s header: %r", COST_HEADER, raw)
            return
        self._local.cost = (self.cost or 0.0) + cost  # instructor retries add up


def _mode(name: str) -> instructor.Mode:
    modes = {"tools": instructor.Mode.TOOLS, "json": instructor.Mode.JSON}
    if name not in modes:
        raise ValueError(f"instructor_mode must be one of {sorted(modes)}, got {name!r}")
    return modes[name]


class ModelCaller:
    """Holds one OpenAI + instructor client for a Settings object."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.costs = _CostCapture()
        self.raw = openai.OpenAI(
            base_url=settings.base_url,
            api_key=settings.api_key or "missing-key",
            timeout=settings.timeout_s,
            max_retries=0,
            http_client=httpx.Client(event_hooks={"response": [self.costs]}),
        )
        if settings.instrument_openai and settings.tracing:
            tracer(True).instrument_openai(self.raw)
        self.client = instructor.from_openai(self.raw, mode=_mode(settings.instructor_mode))

    def call(self, model: str, ask: str, context: str, task_type: str) -> tuple[WorkerReply, Optional[float]]:
        user = f"Task type: {task_type}\n\nTask:\n{ask}"
        if context:
            user += f"\n\nFacts you may use:\n{context}"
        self.costs.reset()
        reply = self.client.chat.completions.create(
            model=model,
            response_model=WorkerReply,
            max_retries=self.settings.max_retries,
            messages=[
                {"role": "system", "content": self.settings.system_prompt},
                {"role": "user", "content": user},
            ],
        )
        return reply, self.costs.cost


def _unwrap(exc: BaseException) -> BaseException:
    """instructor wraps provider errors in its retry exception; find the cause."""
    seen = 0
    while seen < 5:
        inner = getattr(exc, "__cause__", None) or getattr(exc, "__context__", None)
        if isinstance(exc, (openai.APIStatusError, openai.APITimeoutError)) or inner is None:
            return exc
        exc = inner
        seen += 1
    return exc


def run_job(store: JobStore, caller: ModelCaller, job: dict[str, Any]) -> dict[str, Any]:
    """Run a claimed job to a final status and store its packet."""
    s = caller.settings
    started = time.time()
    status, error, reply, cost = "ok", "", None, None
    trace = tracer(s.tracing)
    with trace.span(
        "ownersask job {task_type} on {model}",
        job_id=job["id"],
        task_type=job["task_type"],
        model=job["model"],
        route_reason=job["route_reason"],
    ) as span:
        trace_ctx = dict(trace.get_context()) if s.tracing else None
        try:
            reply, cost = caller.call(job["model"], job["ask"], job["context"], job["task_type"])
        except Exception as exc:  # every failure becomes a packet, never a crash
            cost = caller.costs.cost
            root = _unwrap(exc)
            if is_budget_refusal(root):
                status, error = "refused", "daily budget exceeded on the LiteLLM key"
            elif isinstance(root, (openai.APITimeoutError, httpx.TimeoutException)):
                status, error = "timed_out", f"model call exceeded {s.timeout_s:g}s"
            elif isinstance(exc, InstructorRetryException) and not isinstance(root, openai.APIError):
                detail = "reply was not valid JSON" if isinstance(root, StopIteration) else f"{type(root).__name__}: {root}"
                status, error = "failed", f"model reply did not match the packet schema: {detail}"[:500]
            else:
                status, error = "failed", f"{type(root).__name__}: {root}"[:500]
            log.warning("ownersask: job %s ended %s: %s", job["id"], status, error)
        try:
            packet = build_packet(
                job_id=job["id"],
                status=status,
                task_type=job["task_type"],
                model=job["model"],
                route_reason=job["route_reason"],
                reply=reply,
                allowed_draft_tools=s.allowed_draft_tools,
                cost_usd=cost,
                elapsed_s=time.time() - started,
                error=error,
                cap=s.packet_cap,
            )
        except Exception as exc:  # a broken reply must not strand the job as running
            log.warning("ownersask: job %s packet build failed: %s", job["id"], type(exc).__name__)
            status, error = "failed", f"packet build failed: {type(exc).__name__}: {exc}"[:500]
            packet = build_packet(
                job_id=job["id"], status=status, task_type=job["task_type"], model=job["model"],
                route_reason=job["route_reason"], cost_usd=cost, elapsed_s=time.time() - started,
                error=error, cap=s.packet_cap,
            )
        span.set_attributes(
            {
                "status": status,
                "confidence": packet["confidence"],
                "cost_usd": cost if cost is not None else -1.0,
                "drafts": len(packet["drafts"]),
                "drafts_blocked": packet["drafts_blocked"],
                "missing_facts": len(packet["missing_facts"]),
            }
        )
    store.finish(job["id"], status=status, packet=packet, error=error, cost_usd=cost, trace_ctx=trace_ctx)
    return packet


def fail_job(store: JobStore, settings: Settings, job: dict[str, Any], error: str) -> dict[str, Any]:
    """End a claimed job as failed without calling the model (e.g. a bad setting)."""
    error = error[:500]
    log.warning("ownersask: job %s failed before the model call: %s", job["id"], error)
    packet = build_packet(
        job_id=job["id"], status="failed", task_type=job["task_type"], model=job["model"],
        route_reason=job["route_reason"], error=error, cap=settings.packet_cap,
    )
    store.finish(job["id"], status="failed", packet=packet, error=error)
    return packet
