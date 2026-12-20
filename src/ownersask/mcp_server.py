"""Optional MCP stdio server: ``pip install "ownersask[mcp]"``, then ``ownersask mcp``.

Exposes four tools to an MCP client (for example a coding agent):
``ask``, ``status``, ``rate`` and ``report``. None of them can perform a
write on the caller's systems; writes come back as drafts in the packet.
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

from .core import OwnersAsk

INSTRUCTIONS = (
    "Hand a whole, self-contained task to a cheaper model. You get back a capped packet: "
    "status, answer, missing_facts, confidence, model and cost. Any write the worker "
    "proposes comes back as a draft that was NOT executed; re-issue it through your own "
    "tools if you want it. Rate each result good or poor so the weekly gap report can "
    "show which task types the cheap model handles badly."
)


def _server_class() -> Any:
    try:  # mcp >= 2
        from mcp.server.mcpserver import MCPServer

        return MCPServer
    except ImportError:  # mcp 1.x
        from mcp.server.fastmcp import FastMCP

        return FastMCP


def build_server(instance: Optional[OwnersAsk] = None) -> Any:
    oa = instance or OwnersAsk()
    server = _server_class()(name="ownersask", instructions=INSTRUCTIONS)

    @server.tool()
    async def ask(
        task: str,
        task_type: str = "answer",
        context: str = "",
        model: Optional[str] = None,
    ) -> dict[str, Any]:
        """Hand a whole task to the cheaper model and wait (bounded) for its packet.

        task_type picks the model from the route table: answer, draft_reply,
        report, research or other. Put every fact the worker needs in context.
        """
        return await asyncio.to_thread(oa.submit, task, task_type=task_type, context=context, model=model)

    @server.tool()
    async def status(job_id: str, wait_s: float = 0.0) -> dict[str, Any]:
        """Get the packet of a job that was still running, waiting up to wait_s seconds."""
        return await asyncio.to_thread(oa.status, job_id, wait_s=wait_s)

    @server.tool()
    async def rate(job_id: str, verdict: str, reason: str = "") -> dict[str, Any]:
        """Rate a result 'good' or 'poor' (with a short reason). Feeds the gap report."""
        return await asyncio.to_thread(oa.rate, job_id, verdict, reason)  # type: ignore[arg-type]

    @server.tool()
    async def report(days: int = 7) -> dict[str, Any]:
        """Gap report for the last N days: gaps by task type, reason and model, plus cost."""
        return await asyncio.to_thread(oa.report, days)

    return server


def main() -> None:
    build_server().run("stdio")
