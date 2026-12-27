"""SQLite store: one claim per request_id, run statuses, outgoing messages."""

from __future__ import annotations

from pathlib import Path

from skynet_agents.store import Store


def test_claim_once_per_request(tmp_path: Path) -> None:
    store = Store(tmp_path / "db.sqlite")
    assert store.claim_request(
        request_id="r1", exec_id="e1", agent="alpha", chat_id=-1, thread_id=None, source="webhook"
    )
    assert not store.claim_request(
        request_id="r1", exec_id="e2", agent="alpha", chat_id=-1, thread_id=None, source="webhook"
    )
    assert store.get_run("r1")["exec_id"] == "e1"
    assert store.get_run("r1")["status"] == "running"
    assert store.get_run("r2") is None
    store.close()


def test_finish_and_counts(tmp_path: Path) -> None:
    store = Store(tmp_path / "db.sqlite")
    for i, status in enumerate(("posted", "error", "posted")):
        store.claim_request(
            request_id=f"r{i}",
            exec_id=f"e{i}",
            agent="a",
            chat_id=-1,
            thread_id=None,
            source="webhook",
        )
        store.finish_run(f"e{i}", status=status, error="boom" if status == "error" else None)
    assert store.runs_by_status() == {"posted": 2, "error": 1}
    errors = store.recent_errors()
    assert len(errors) == 1 and errors[0]["request_id"] == "r1" and errors[0]["error"] == "boom"
    store.close()


def test_messages(tmp_path: Path) -> None:
    store = Store(tmp_path / "db.sqlite")
    store.record_message(
        message_id="m1",
        request_id="r1",
        agent="a",
        chat_id=-1,
        kind="html",
        status="posted",
        telegram_message_id=789,  # noqa: E231
    )
    store.record_message(
        message_id="m2",
        request_id="r1",
        agent="a",
        chat_id=-1,
        kind="plain",
        status="failed",
        error="x",
    )
    assert [m["message_id"] for m in store.messages_for("r1")] == ["m1", "m2"]
    assert store.messages_by_status() == {"posted": 1, "failed": 1}
    store.close()


def test_schema_migrates_once(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    Store(path).close()
    store = Store(path)  # second open: version 1 already, nothing to do
    assert store.get_run("x") is None
    store.close()


def test_session_column(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    store = Store(path)
    store.claim_request(
        request_id="r1", exec_id="e1", agent="alpha", chat_id=-1, thread_id=None, source="webhook"
    )
    assert store.get_run("r1")["session"] is None
    store.set_run_session("e1", "c-1")
    assert store.get_run("r1")["session"] == "c-1"
    import sqlite3

    assert sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0] == 3
    store.close()


def test_scheduled_run_is_claimed_by_its_key(tmp_path: Path) -> None:
    store = Store(tmp_path / "db.sqlite")
    key = "schedule:alpha:1:2026-12-26T09:58"
    assert store.claim_request(
        request_id=key, exec_id="e1", agent="alpha", chat_id=-1, thread_id=None, source="schedule"
    )  # noqa: E501
    assert not store.claim_request(
        request_id=key, exec_id="e2", agent="alpha", chat_id=-1, thread_id=None, source="schedule"
    )  # noqa: E501
    assert store.get_run(key)["source"] == "schedule"
    store.close()
