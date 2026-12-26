"""SQLite store: runs, outgoing messages, LLM usage. Migrations by PRAGMA user_version; no schema
outside this file."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA_1 = """
CREATE TABLE runs (
    request_id TEXT PRIMARY KEY,
    exec_id TEXT NOT NULL UNIQUE,
    agent TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    thread_id INTEGER,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    started REAL NOT NULL,
    finished REAL,
    error TEXT
);
CREATE INDEX runs_status ON runs(status, started);
CREATE TABLE messages_out (
    message_id TEXT PRIMARY KEY,
    request_id TEXT,
    agent TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    telegram_message_id INTEGER,
    error TEXT,
    created REAL NOT NULL
);
"""

SCHEMA_2 = """
CREATE TABLE usage (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    agent TEXT NOT NULL,
    user TEXT NOT NULL,
    exec_id TEXT NOT NULL,
    model TEXT,
    status TEXT NOT NULL,
    latency_ms INTEGER,
    ttfb_ms INTEGER,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    cached_tokens INTEGER,
    cost_micro INTEGER,
    usage_source TEXT,
    raw_json TEXT
);
CREATE INDEX usage_user_ts ON usage(user, ts);
CREATE INDEX usage_exec ON usage(exec_id);
"""

SCHEMA_3 = """
ALTER TABLE runs ADD COLUMN session TEXT;
"""

MIGRATIONS = ((1, SCHEMA_1), (2, SCHEMA_2), (3, SCHEMA_3))


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        for target, schema in MIGRATIONS:
            if version < target:
                with self._db:
                    self._db.executescript(schema)
                    self._db.execute(f"PRAGMA user_version={target}")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # -- runs -----------------------------------------------------------------------
    def claim_request(
        self,
        *,
        request_id: str,
        exec_id: str,
        agent: str,
        chat_id: int,
        thread_id: int | None,
        source: str,
        started: float | None = None,
    ) -> bool:
        """Reserve the task once; False when this request_id was already accepted (no re-run)."""
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO runs (request_id, exec_id, agent, chat_id, thread_id, "
                "source, status, started) VALUES (?, ?, ?, ?, ?, ?, 'running', ?)",
                (request_id, exec_id, agent, chat_id, thread_id, source, started or time.time()),
            )
            return cur.rowcount == 1

    def finish_run(
        self, exec_id: str, *, status: str, finished: float | None = None, error: str | None = None
    ) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE runs SET status = ?, finished = ?, error = ? WHERE exec_id = ?",
                (status, finished or time.time(), error, exec_id),
            )

    def set_run_session(self, exec_id: str, session_id: str) -> None:
        """Which pi session (per agent + chat) the run continued."""
        with self._lock, self._db:
            self._db.execute("UPDATE runs SET session = ? WHERE exec_id = ?", (session_id, exec_id))

    def runs_by_status(self) -> dict[str, int]:
        with self._lock:
            rows = self._db.execute(
                "SELECT status, COUNT(*) AS n FROM runs GROUP BY status"
            ).fetchall()
        return {r["status"]: r["n"] for r in rows}

    def recent_errors(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT request_id, agent, chat_id, status, started, finished, error FROM runs "
                "WHERE error IS NOT NULL ORDER BY started DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_run(self, request_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM runs WHERE request_id = ?", (request_id,)
            ).fetchone()
        return dict(row) if row else None

    # -- messages -------------------------------------------------------------------
    def record_message(
        self,
        *,
        message_id: str,
        request_id: str | None,
        agent: str,
        chat_id: int,
        kind: str,
        status: str,
        telegram_message_id: int | None = None,
        error: str | None = None,
    ) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO messages_out (message_id, request_id, agent, chat_id, "
                "kind, status, telegram_message_id, error, created) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    message_id,
                    request_id,
                    agent,
                    chat_id,
                    kind,
                    status,
                    telegram_message_id,
                    error,
                    time.time(),
                ),
            )

    def messages_for(self, request_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM messages_out WHERE request_id = ? ORDER BY created", (request_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def messages_by_status(self) -> dict[str, int]:
        with self._lock:
            rows = self._db.execute(
                "SELECT status, COUNT(*) AS n FROM messages_out GROUP BY status"
            ).fetchall()
        return {r["status"]: r["n"] for r in rows}

    # -- usage (the LLM proxy writes here) -------------------------------------------
    def record_usage(self, row: dict[str, Any]) -> None:
        keys = (
            "ts",
            "agent",
            "user",
            "exec_id",
            "model",
            "status",
            "latency_ms",
            "ttfb_ms",
            "prompt_tokens",
            "completion_tokens",
            "cached_tokens",
            "cost_micro",
            "usage_source",
            "raw_json",
        )
        with self._lock, self._db:
            self._db.execute(
                f"INSERT INTO usage ({', '.join(keys)}) VALUES ({', '.join('?' * len(keys))})",
                tuple(row.get(k) for k in keys),
            )

    def user_cost_since(self, user: str, since: float) -> tuple[int, float | None]:
        """(micro-USD spent by the user since `since`, ts of their oldest call in the window)."""
        with self._lock:
            row = self._db.execute(
                "SELECT COALESCE(SUM(cost_micro), 0) AS spent, MIN(ts) AS oldest FROM usage "
                "WHERE user = ? AND ts >= ?",
                (user, since),
            ).fetchone()
        return int(row["spent"] or 0), row["oldest"]

    def exec_spend(self, exec_id: str) -> tuple[int, int]:
        """(calls, micro-USD) of one run."""
        with self._lock:
            row = self._db.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(cost_micro), 0) AS spent FROM usage "
                "WHERE exec_id = ?",
                (exec_id,),
            ).fetchone()
        return int(row["n"] or 0), int(row["spent"] or 0)

    def usage_totals(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT model, status, COUNT(*) AS calls, SUM(prompt_tokens) AS prompt_tokens, "
                "SUM(completion_tokens) AS completion_tokens, SUM(cost_micro) AS cost_micro "
                "FROM usage GROUP BY model, status ORDER BY calls DESC"
            ).fetchall()
        return [dict(r) for r in rows]
