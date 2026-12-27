"""Settings: plain values the host passes in. Nothing is read from the environment.

Spending limits live in the LiteLLM proxy (a virtual key with a daily budget), not here.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

DEFAULT_SYSTEM_PROMPT = """You are a worker model. A more expensive agent handed you one whole task.

Rules:
- Do the task with the facts you were given. Do not invent facts.
- If a fact you need is missing, say so in missing_facts instead of guessing.
- You cannot act on anything. If the task needs a write (send a message,
  create or change a record, pay, delete), put it in drafts as a tool name
  plus arguments. The caller decides whether to run it.
- Rate your own confidence honestly: high, medium or low.
- Keep the answer short and complete."""


@dataclass
class Settings:
    """``base_url`` and ``api_key`` = a LiteLLM proxy and one of its virtual keys.

    Only the built-in worker uses ``base_url``, ``api_key``, ``db_path``,
    ``timeout_s``, ``max_retries``, ``allowed_draft_tools`` and
    ``system_prompt``. A host with its own store and runner needs the caps and
    the waiting times only.
    """

    base_url: str = "http://localhost:4000"
    api_key: str = ""
    db_path: str = str(Path.home() / ".ownersask" / "jobs.sqlite3")
    max_retries: int = 1  # retries inside instructor when a reply does not fit the schema
    timeout_s: float = 120.0
    wait_max_s: float = 50.0
    ask_cap: int = 4000
    context_cap: int = 12000
    packet_cap: int = 3500
    allowed_draft_tools: Optional[frozenset[str]] = None
    system_prompt: str = DEFAULT_SYSTEM_PROMPT
    poll_s: float = 0.1  # pause between two looks at the store while waiting
