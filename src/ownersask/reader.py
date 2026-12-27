"""A cheap model reads first: failed logs, which files to open, first drafts.

The expensive agent gets a short packet instead of the whole text. Standard
library only, so it can run where the model client is not installed: ``call``
carries a small request to a process that has it, and ``serve`` answers there.

    oa = OwnersAsk(Settings(...))
    reader = Reader(call=lambda request: serve(oa, request), clean=my_mask, ...)
    sys.exit(reader.main(sys.argv[1:]))

What may leave is the host's decision, and it has to be made: ``clean`` has no
default. Raise ``Refused`` in ``clean``, ``closed`` or ``may_draft`` and
nothing is sent.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Sequence

from .core import OwnersAsk
from .gaps import switched_off

log = logging.getLogger("ownersask")

HELP = """log FILE ["QUESTION"]           what broke and the likely cause, from the lines around each failure
find "QUESTION"                 which files matter for a job; only paths that exist
draft tests|docs|release FILE.. a first draft, for the caller to check
rate ID good|poor ["why"]       after every use, together with your next command; poor = you had to do it again
report                          per kind: calls, good, poor, no answer; a kind with too many poor ones is off by itself
Exit code 0 = packet, 2 = refused, 4 = no model answered: read it yourself"""

LOG_ASK = (
    "This is output of a failed test or deploy run. Name each separate failure: the line number, what failed, "
    "the likely cause, and the first file to open. Quote only what is there. "
)
FIND_ASK = (
    "Which of these files must someone open first for this job, at most 8, most important first, one line each: "
    "path, why. Use only paths from the list. Job: "
)
DRAFT_ASK = {
    "tests": "Write Python tests for this code: what it promises, its limits, bad input. No network, made-up data.",
    "docs": "Write the documentation of this code in plain English: what it does, how to use it, limits. "
    "Only what the code shows.",
    "release": "Write release notes for these changes, for users. Only what the text shows.",
}


class Refused(Exception):
    """This text or file is not sent; the caller reads it."""


def serve(oa: OwnersAsk, request: Mapping[str, Any]) -> Any:
    """Answer one request of a ``Reader``, in the process that has the model client."""
    if request["do"] == "rate":
        return oa.rate(request["id"], request["verdict"], request.get("why", ""))
    if request["do"] == "rows":
        keys = ("id", "task_type", "model", "status", "rating", "created_at")
        return [{k: r.get(k) for k in keys} for r in oa.store.since(time.time() - 60 * 86400)]
    return oa.submit(request["ask"], task_type=request["kind"], context=request["context"], model=request["models"])


@dataclass
class Reader:
    """``call``       carries a request to ``serve`` and returns its answer
    ``clean``      masks what must not leave; the only way out for a question and its context
    ``models``     aliases on your proxy, tried in turn
    ``roots``      name -> folder of each git repository ``find`` may search
    ``closed``     (root name, path) -> why the content of this file stays here, or "";
                   the root name is "" for a file or test named in a log
    ``may_log``    full path -> may this log be sent at all
    ``may_draft``  full path -> why no draft is made from this file, or ""
    ``command``    how the caller starts this program, shown in the line about rating
    """

    call: Callable[..., Any]
    clean: Callable[[str], str]
    models: Sequence[str]
    roots: Mapping[str, str]
    closed: Callable[[str, str], str] = lambda _root, _path: ""
    may_log: Callable[[str], bool] = lambda _path: True
    may_draft: Callable[[str], str] = lambda _path: ""
    command: str = "ownersask"
    failure: str = r"FAIL|Error|error:|Traceback|assert|refused|timed? ?out|❌|✗"
    no_failure: str = r"\b0 failed|FAIL=0"
    file_types: Sequence[str] = ("*.py", "*.sh", "*.md")
    cap: int = 40000  # characters of context in one request
    find_cap: int = 16000  # the same for `find`, best matches first: small enough for a spare model with a short window
    keep: int = 10
    poor_stop: int = 3

    # -- the request ----------------------------------------------------
    def ask(
        self, kind: str, ask: str, context: str, models: Optional[Sequence[str]] = None, ready: bool = False
    ) -> Optional[dict[str, Any]]:
        """One question to the cheap model: its packet, or None when none answered.

        ``ready=True`` sends the text as it is: only for text that is public already.
        """
        if not ready:
            ask, context = self.clean(ask), self.clean(context)
        if kind in self.off():
            raise Refused(f"{kind} is off: {self.poor_stop} of its last {self.keep} answers were poor")
        r = self.call(
            {"do": "ask", "kind": kind, "ask": ask, "context": context[:60000], "models": list(models or self.models)}
        )
        return r if r.get("status") == "ok" else None

    def rows(self) -> list[dict[str, Any]]:
        return self.call({"do": "rows"})

    def off(self, jobs: Optional[list[dict[str, Any]]] = None) -> set[str]:
        return switched_off(self.rows() if jobs is None else jobs, self.keep, self.poor_stop)

    # -- the three kinds of reading --------------------------------------
    def boil(self, text: str) -> tuple[str, list[str]]:
        """(what may be sent, the lines kept here): only the lines around a failure, and
        nothing of a failure that names a closed file or test."""
        lines = text.splitlines()
        bad, fine = re.compile(self.failure, re.I), re.compile(self.no_failure)
        hits = [i for i, ln in enumerate(lines) if bad.search(ln) and not fine.search(ln)]
        near = sorted({j for i in hits for j in range(max(0, i - 3), min(len(lines), i + 9))})
        out: list[str] = []
        held: list[str] = []
        size, last, shut = 0, None, False
        for j in near:
            if last is not None and j != last + 1:
                shut = False
            found = re.findall(r"[\w/.-]*?([\w-]+\.(?:py|rego|sh))|test_module\[([\w-]+)\]|\b(test_\w+)", lines[j])
            words = [x for t in found for x in t if x]
            if words:
                shut = any(self.closed("", w if "." in w else w + ".py") for w in words)
            last = j
            if shut:
                held.append(lines[j][:200])
            elif size < self.cap:
                out.append(f"{j + 1}: {lines[j][:600]}")
                size += len(out[-1])
        return "\n".join(out), held

    def log(self, path: str, question: str = "") -> int:
        real = os.path.realpath(path)
        if not self.may_log(real):
            raise Refused(f"this log may not be sent: {os.path.basename(real)}")
        with open(real, encoding="utf-8", errors="replace") as fh:
            body, held = self.boil(fh.read())
        extra = "NOT SENT, read these yourself (closed areas):\n" + "\n".join(held[:20]) if held else ""
        if not body:
            print("no failure lines that may be sent" if held else "no failure lines in this log")
            print(extra)
            return 0
        return self.show(self.ask("log", LOG_ASK + question, body), extra)

    def find(self, question: str) -> int:
        words = list(dict.fromkeys(re.findall(r"[A-Za-z_][\w-]{3,}", question)))[:12]
        hits: dict[tuple[str, str], dict[str, int]] = {}
        for root, folder in self.roots.items():
            for w in words:
                p = subprocess.run(
                    ["git", "-C", folder, "grep", "-ciI", "-e", w, "--", *self.file_types],
                    capture_output=True, text=True, timeout=60,
                )
                for ln in p.stdout.splitlines():
                    f, n = ln.rsplit(":", 1)
                    hits.setdefault((root, f), {})[w] = int(n)
        top = sorted(hits, key=lambda k: (-len(hits[k]), -sum(min(n, 20) for n in hits[k].values())))[:60]
        if not top:
            print("no file mentions these words")
            return 0
        ctx = []
        for root, f in top:
            head = ""
            if not self.closed(root, f):
                with open(os.path.join(self.roots[root], f), encoding="utf-8", errors="replace") as fh:
                    head = " ".join(fh.read(500).split())
            ctx.append(f"{root}/{f} · words {hits[(root, f)]} · {head or '(content closed)'}")
        r = self.ask("find", FIND_ASK + question, "\n".join(ctx)[: self.find_cap])
        known = {f"{root}/{f}" for root, f in top}
        paths = r"(?:%s)/[\w./-]+\w" % "|".join(map(re.escape, self.roots))
        wrong = [x for x in dict.fromkeys(re.findall(paths, r["answer"])) if x not in known] if r else []
        return self.show(r, "⚠️ named but not on the list, ignore: " + ", ".join(wrong) if wrong else "")

    def draft(self, what: str, files: Sequence[str]) -> int:
        if what not in DRAFT_ASK or not files:
            raise Refused("draft tests|docs|release FILE...")
        parts = []
        for f in files:
            real = os.path.realpath(f)
            why = self.may_draft(real)
            if why:
                raise Refused(f"{os.path.basename(real)}: {why}")
            with open(real, encoding="utf-8") as fh:
                parts.append(f"### {os.path.basename(real)}\n{fh.read()}")
        ctx = "\n".join(parts)
        if len(ctx) > self.cap:
            raise Refused(f"{len(ctx)} characters, the limit is {self.cap}: give fewer files")
        return self.show(self.ask("draft", DRAFT_ASK[what], ctx))

    # -- the command -----------------------------------------------------
    def show(self, r: Optional[dict[str, Any]], extra: str = "") -> int:
        if r is None:
            print("no model answered: read it yourself")
            return 4
        missing = "; ".join(r.get("missing_facts") or []) or "none"
        print(f"{r['answer']}\nconfidence: {r.get('confidence')} · missing: {missing}")
        # a turn of its own reads the caller's whole context again: that costs more than most logs
        print(f"add to your next command: {self.command} rate {r['job_id']} good|poor")
        if extra:
            print(extra)
        return 0

    def report(self) -> int:
        jobs = self.rows()
        off = self.off(jobs)
        for k in sorted({r["task_type"] for r in jobs}):
            mine = [r for r in jobs if r["task_type"] == k]
            n = {v: sum(r["rating"] == v for r in mine) for v in ("good", "poor")}
            silent = sum(r["status"] != "ok" for r in mine)
            print(f"{k:<8} {len(mine):3d} calls · {n['good']} good · {n['poor']} poor · {silent} without an answer"
                  + (" · OFF" if k in off else ""))
        return 0

    def main(self, argv: Sequence[str]) -> int:
        argv = [a for i, a in enumerate(argv) if (i, a) != (2, "--ask")]
        try:
            if argv[:1] == ["log"] and len(argv) in (2, 3):
                return self.log(*argv[1:])
            if argv[:1] == ["find"] and len(argv) == 2:
                return self.find(argv[1])
            if argv[:1] == ["draft"]:
                return self.draft(argv[1] if len(argv) > 1 else "", argv[2:])
            if argv[:1] == ["rate"] and len(argv) in (3, 4) and argv[2] in ("good", "poor"):
                print(self.call({"do": "rate", "id": argv[1], "verdict": argv[2], "why": (argv[3:] or [""])[0]})["rating"])
                return 0
            if argv == ["report"]:
                return self.report()
        except Refused as e:
            print(f"refused: {e}")
            return 2
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as e:
            print(f"could not run ({type(e).__name__}: {str(e)[:160]}): read it yourself")
            return 4
        print(HELP)
        return 2
