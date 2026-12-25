"""Settings and the routing decision.

The routing decision is the one piece of policy OwnersAsk owns: which model
alias a task type goes to. Spending limits live in the LiteLLM proxy (a
virtual key with a daily budget), not here.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional

TASK_TYPES = ("answer", "draft_reply", "report", "research", "other")

DEFAULT_ROUTES: dict[str, str] = {
    "answer": "cheap",
    "draft_reply": "cheap",
    "report": "cheap",
    "research": "cheap",
    "other": "cheap",
}

DEFAULT_SYSTEM_PROMPT = """You are a worker model. A more expensive agent handed you one whole task.

Rules:
- Do the task with the facts you were given. Do not invent facts.
- If a fact you need is missing, say so in missing_facts instead of guessing.
- You cannot act on anything. If the task needs a write (send a message,
  create or change a record, pay, delete), put it in drafts as a tool name
  plus arguments. The caller decides whether to run it.
- Rate your own confidence honestly: high, medium or low.
- Keep the answer short and complete."""


@dataclass(frozen=True)
class Route:
    """The routing decision for one job."""

    model: str
    reason: str


def route(
    task_type: str,
    routes: Mapping[str, str],
    default_model: str,
    model_override: Optional[str] = None,
) -> Route:
    """Pick the model alias for a task.

    An explicit override wins, then the route table, then the default.
    The reason is stored on the job so the weekly report can show why a
    model was used.
    """
    if model_override:
        return Route(model_override, "override")
    if task_type in routes:
        return Route(routes[task_type], f"route table: {task_type}")
    return Route(default_model, f"default (no route for {task_type!r})")


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    return float(raw) if raw else default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw else default


@dataclass
class Settings:
    """Everything OwnersAsk needs to run. Build with ``Settings.from_env()``.

    ``api_key`` is a LiteLLM virtual key. Give it a daily budget on the
    proxy (``max_budget`` + ``budget_duration="1d"``); over budget, the proxy
    refuses the call and the job comes back with status ``refused``.
    """

    base_url: str = "http://localhost:4000"
    api_key: str = ""
    db_path: str = str(Path.home() / ".ownersask" / "jobs.sqlite3")
    routes: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_ROUTES))
    default_model: str = "cheap"
    instructor_mode: str = "tools"  # "tools" or "json"
    max_retries: int = 1  # schema-validation retries inside instructor
    timeout_s: float = 120.0
    wait_max_s: float = 50.0
    ask_cap: int = 4000
    context_cap: int = 12000
    packet_cap: int = 3500
    allowed_draft_tools: Optional[frozenset[str]] = None
    system_prompt: str = DEFAULT_SYSTEM_PROMPT
    instrument_openai: bool = False
    tracing: bool = True  # False: never import logfire (no spans, no rating logs)
    poll_s: float = 0.1  # pause between two looks at the store while waiting

    @classmethod
    def from_env(cls, **overrides: object) -> "Settings":
        """Read ``OWNERSASK_*`` environment variables, then apply overrides."""
        s = cls()
        s.base_url = os.environ.get("OWNERSASK_BASE_URL", s.base_url)
        s.api_key = os.environ.get("OWNERSASK_API_KEY", s.api_key)
        s.db_path = os.environ.get("OWNERSASK_DB", s.db_path)
        s.default_model = os.environ.get("OWNERSASK_DEFAULT_MODEL", s.default_model)
        s.instructor_mode = os.environ.get("OWNERSASK_MODE", s.instructor_mode)
        s.timeout_s = _env_float("OWNERSASK_TIMEOUT_S", s.timeout_s)
        s.wait_max_s = _env_float("OWNERSASK_WAIT_MAX_S", s.wait_max_s)
        s.ask_cap = _env_int("OWNERSASK_ASK_CAP", s.ask_cap)
        s.context_cap = _env_int("OWNERSASK_CONTEXT_CAP", s.context_cap)
        s.packet_cap = _env_int("OWNERSASK_PACKET_CAP", s.packet_cap)
        routes = os.environ.get("OWNERSASK_ROUTES")
        if routes:
            s.routes = {str(k): str(v) for k, v in json.loads(routes).items()}
        tools = os.environ.get("OWNERSASK_ALLOWED_DRAFT_TOOLS")
        if tools:
            s.allowed_draft_tools = frozenset(t.strip() for t in tools.split(",") if t.strip())
        for key, value in overrides.items():
            if not hasattr(s, key):
                raise TypeError(f"unknown setting: {key}")
            setattr(s, key, value)
        return s
