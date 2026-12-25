"""SQLite job store (standard library only).

One row per job. A worker claims a queued job with a single conditional
UPDATE, so two workers never run the same job.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional, Protocol, Union

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id            TEXT PRIMARY KEY,
    created_at    REAL NOT NULL,
    task_type     TEXT NOT NULL,
    ask           TEXT NOT NULL,
    context       TEXT NOT NULL DEFAULT '',
    model         TEXT NOT NULL,
    route_reason  TEXT NOT NULL,
    status        TEXT NOT NULL,
    started_at    REAL,
    finished_at   REAL,
    packet        TEXT,
    error         TEXT NOT NULL DEFAULT '',
    cost_usd      REAL,
    trace_ctx     TEXT,
    rating        TEXT,
    rating_reason TEXT,
    rated_at      REAL
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, created_at);
CREATE INDEX IF NOT EXISTS jobs_created ON jobs(created_at);
"""

FINAL = ("ok", "failed", "timed_out", "refused")

#: SQLite jobs have string ids; a host's own store may use integers.
JobId = Union[str, int]


class JobStore(Protocol):
    """What a host's own store must offer. ``Store`` (SQLite) is the default.

    A job is a dict with at least ``id``, ``status``, ``task_type``, ``ask``,
    ``model``, ``route_reason``, ``error``, ``cost_usd``, ``packet`` (JSON text
    or a dict), ``rating`` and ``rating_reason``. The built-in worker also needs
    ``claim`` and ``reap_stale``; a host that passes its own ``runner`` does not.
    """

    def add(
        self, *, task_type: str, ask: str, context: str, model: str,
        route_reason: str, status: str = "queued", error: str = "",
    ) -> Any: ...

    def get(self, job_id: Any) -> Optional[dict[str, Any]]: ...

    def finish(
        self, job_id: Any, *, status: str, packet: dict[str, Any], error: str = "",
        cost_usd: Optional[float] = None, trace_ctx: Optional[dict[str, str]] = None,
    ) -> None: ...

    def rate(self, job_id: Any, verdict: str, reason: str) -> bool: ...

    def since(self, since_ts: float, until_ts: Optional[float] = None) -> list[dict[str, Any]]: ...


class Store:
    def __init__(self, path: str) -> None:
        self.path = path
        if path != ":memory:":
            Path(path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(Path(self.path).expanduser()), timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def add(
        self,
        *,
        task_type: str,
        ask: str,
        context: str,
        model: str,
        route_reason: str,
        status: str = "queued",
        error: str = "",
    ) -> str:
        job_id = uuid.uuid4().hex[:12]
        now = time.time()
        finished = now if status in FINAL else None
        with self._conn() as c:
            c.execute(
                "INSERT INTO jobs (id, created_at, task_type, ask, context, model, route_reason,"
                " status, error, finished_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (job_id, now, task_type, ask, context, model, route_reason, status, error, finished),
            )
        return job_id

    def get(self, job_id: str) -> Optional[dict[str, Any]]:
        with self._conn() as c:
            row = c.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row) if row else None

    def claim(self, job_id: Optional[str] = None) -> Optional[dict[str, Any]]:
        """Atomically move one queued job to running and return it."""
        with self._conn() as c:
            if job_id is None:
                row = c.execute(
                    "SELECT id FROM jobs WHERE status = 'queued' ORDER BY created_at LIMIT 1"
                ).fetchone()
                if row is None:
                    return None
                job_id = row["id"]
            cur = c.execute(
                "UPDATE jobs SET status = 'running', started_at = ? WHERE id = ? AND status = 'queued'",
                (time.time(), job_id),
            )
            if cur.rowcount != 1:
                return None
            row = c.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row)

    def finish(
        self,
        job_id: str,
        *,
        status: str,
        packet: dict[str, Any],
        error: str = "",
        cost_usd: Optional[float] = None,
        trace_ctx: Optional[dict[str, str]] = None,
    ) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE jobs SET status = ?, finished_at = ?, packet = ?, error = ?, cost_usd = ?,"
                " trace_ctx = ? WHERE id = ?",
                (
                    status,
                    time.time(),
                    json.dumps(packet, ensure_ascii=False, default=str),
                    error,
                    cost_usd,
                    json.dumps(trace_ctx) if trace_ctx else None,
                    job_id,
                ),
            )

    def rate(self, job_id: str, verdict: str, reason: str) -> bool:
        with self._conn() as c:
            cur = c.execute(
                "UPDATE jobs SET rating = ?, rating_reason = ?, rated_at = ? WHERE id = ?",
                (verdict, reason, time.time(), job_id),
            )
        return cur.rowcount == 1

    def reap_stale(self, older_than_s: float) -> int:
        """Mark jobs stuck in running (worker died) as timed out."""
        cutoff = time.time() - older_than_s
        with self._conn() as c:
            cur = c.execute(
                "UPDATE jobs SET status = 'timed_out', finished_at = ?,"
                " error = 'worker stopped before the job finished'"
                " WHERE status = 'running' AND started_at < ?",
                (time.time(), cutoff),
            )
        return cur.rowcount

    def since(self, since_ts: float, until_ts: Optional[float] = None) -> list[dict[str, Any]]:
        until_ts = until_ts if until_ts is not None else time.time() + 1
        with self._conn() as c:
            rows = c.execute(
                "SELECT * FROM jobs WHERE created_at >= ? AND created_at < ? ORDER BY created_at",
                (since_ts, until_ts),
            ).fetchall()
        return [dict(r) for r in rows]
