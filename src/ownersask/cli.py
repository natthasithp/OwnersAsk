"""Command line: ``ownersask submit | status | rate | report | worker | budget | key | mcp``."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import asdict
from typing import Any, Optional, Sequence

import logfire

from . import __version__
from .budget import create_key
from .config import Settings
from .core import OwnersAsk


def setup_logfire() -> None:
    """Send traces to Logfire only when LOGFIRE_TOKEN is set; stay quiet otherwise."""
    logfire.configure(send_to_logfire="if-token-present", service_name="ownersask", console=False)


def _print(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _read(arg: Optional[str]) -> str:
    if not arg:
        return ""
    if arg == "-":
        return sys.stdin.read()
    with open(arg, encoding="utf-8") as f:
        return f.read()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ownersask", description=__doc__)
    p.add_argument("--version", action="version", version=f"ownersask {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("submit", help="hand a task to the cheap model and print its packet")
    s.add_argument("ask", help="the task, or - to read it from stdin")
    s.add_argument("--type", default="answer", dest="task_type")
    s.add_argument("--context-file", help="file with the facts the worker may use (- = stdin)")
    s.add_argument("--model", help="override the route table")
    s.add_argument("--queue", action="store_true", help="only queue it; run with `ownersask worker`")

    st = sub.add_parser("status", help="print a job's packet")
    st.add_argument("job_id")
    st.add_argument("--wait", type=float, default=0.0)

    r = sub.add_parser("rate", help="rate a result good or poor")
    r.add_argument("job_id")
    r.add_argument("verdict", choices=["good", "poor"])
    r.add_argument("--reason", default="")

    rp = sub.add_parser("report", help="gap report")
    rp.add_argument("--days", type=int, default=7)
    rp.add_argument("--line", action="store_true", help="print the one-line summary only")

    w = sub.add_parser("worker", help="run queued jobs")
    w.add_argument("--once", action="store_true", help="drain the queue and exit")
    w.add_argument("--poll", type=float, default=2.0)

    sub.add_parser("budget", help="spend and daily budget of the worker key (from LiteLLM)")

    k = sub.add_parser("key", help="create a LiteLLM virtual key with a daily budget")
    k.add_argument("--daily-usd", type=float, required=True)
    k.add_argument("--models", help="comma-separated model aliases the key may call")
    k.add_argument("--alias", default="ownersask-worker")
    k.add_argument("--master-key-env", default="LITELLM_MASTER_KEY",
                   help="environment variable that holds the proxy master key")

    sub.add_parser("mcp", help="serve the MCP stdio tools (needs ownersask[mcp])")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    settings = Settings.from_env()

    if args.cmd == "key":
        master = os.environ.get(args.master_key_env, "")
        if not master:
            print(f"set {args.master_key_env} to the LiteLLM master key", file=sys.stderr)
            return 2
        models = [m.strip() for m in args.models.split(",")] if args.models else None
        out = create_key(settings.base_url, master, daily_usd=args.daily_usd, models=models, alias=args.alias)
        _print({k: out.get(k) for k in ("key", "key_alias", "max_budget", "budget_duration", "models", "expires")})
        return 0

    setup_logfire()
    if args.cmd == "mcp":
        from .mcp_server import main as mcp_main

        mcp_main()
        return 0

    oa = OwnersAsk(settings, inline_worker=False)
    if args.cmd == "submit":
        ask = _read("-") if args.ask == "-" else args.ask
        packet = oa.submit(ask, task_type=args.task_type, context=_read(args.context_file),
                           model=args.model, wait_s=0)
        if packet["status"] == "queued" and not args.queue:
            packet = oa.run(packet["job_id"]) or oa.status(packet["job_id"])
        _print(packet)
        return 0 if packet["status"] in ("ok", "queued") else 1
    if args.cmd in ("status", "rate"):
        try:
            if args.cmd == "status":
                _print(oa.status(args.job_id, wait_s=args.wait))
            else:
                _print(oa.rate(args.job_id, args.verdict, args.reason))
        except KeyError:
            print(f"ownersask: no job {args.job_id!r}", file=sys.stderr)
            return 2
        return 0
    if args.cmd == "report":
        rep = oa.report(args.days)
        if args.line:
            from .gaps import summary_line

            print(summary_line(rep, args.days) or "no jobs")
        else:
            _print(rep)
        return 0
    if args.cmd == "worker":
        while True:
            packet = oa.run_next()
            if packet is not None:
                print(f"{packet['job_id']} {packet['status']}", flush=True)
                continue
            if args.once:
                return 0
            time.sleep(args.poll)
    if args.cmd == "budget":
        b = oa.budget()
        _print({**asdict(b), "remaining": b.remaining})
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
