"""SQLite store: runs and outgoing messages. Migrations by PRAGMA user_version; schema only here."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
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


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version < 1:
            with self._db:
                self._db.executescript(SCHEMA)
                self._db.execute("PRAGMA user_version=1")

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
