"""The mock Skynet itself, in process: it must behave as the contract says, otherwise the tests
built on it prove nothing. Text, multipart, history (filters, cursor), files, fault injection."""

from __future__ import annotations

import httpx
import pytest

from skynet_agents.testing.mock_skynet import MockSkynet, parse_multipart

from .conftest import TOKEN, run_async

CHAT = -1001800264199
OTHER = -1002000264199
AUTH = {"Authorization": f"Bearer {TOKEN}"}
HISTORY = {
    CHAT: [
        {
            "message_id": 501,
            "date": "2026-12-26T15:32:00Z",
            "edited_at": None,
            "thread_id": None,
            "author": {"user_id": 123, "username": "ivan", "full_name": "Иван"},
            "text": "Реестр за декабрь",
            "reply_to_message_id": None,
            "media_group_id": "987654321",
            "attachments": [
                {
                    "type": "document",
                    "file_id": "BQACAg_example",
                    "file_unique_id": "AgAD_example",
                    "name": "register.xlsx",
                    "mime_type": None,
                    "size": 11,
                }
            ],
        },
        {
            "message_id": 502,
            "date": "2026-12-27T08:00:00Z",
            "edited_at": None,
            "thread_id": None,
            "author": {"user_id": 5, "username": "petr", "full_name": "Пётр"},
            "text": "второй альбом",
            "reply_to_message_id": None,
            "media_group_id": "987654321",
            "attachments": [{"type": "photo", "file_id": "PHOTO1", "file_unique_id": "p1"}],
        },
        {
            "message_id": 503,
            "date": "2026-12-27T09:00:00Z",
            "edited_at": None,
            "thread_id": 7,
            "author": {"user_id": 123, "username": "ivan", "full_name": "Иван"},
            "text": "просто текст",
            "reply_to_message_id": 501,
            "media_group_id": None,
            "attachments": [],
        },
    ],
    OTHER: [
        {
            "message_id": 1,
            "date": "2026-12-26T10:00:00Z",
            "edited_at": None,
            "thread_id": None,
            "author": {"user_id": 9, "username": "x", "full_name": "X"},
            "text": "чужой чат",
            "reply_to_message_id": None,
            "media_group_id": None,
            "attachments": [],
        }
    ],
}


def make() -> tuple[MockSkynet, httpx.AsyncClient]:
    mock = MockSkynet(
        token=TOKEN,
        chats={"vasya": [{"chat_id": CHAT, "title": "USDM"}]},
        history=HISTORY,
        files={"BQACAg_example": {"chat_id": CHAT, "data": b"hello files", "mime": "text/plain"}},
    )
    return mock, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mock.app()), base_url="http://mock"
    )


@run_async
async def test_chats_auth_and_forbidden() -> None:
    _, c = make()
    r = await c.get("/agent/v1/chats", params={"agent": "vasya"})
    assert r.status_code == 401 and r.json()["error"] == "unauthorized"
    r = await c.get("/agent/v1/chats", params={"agent": "vasya"}, headers=AUTH)
    assert r.json() == {"chats": [{"chat_id": CHAT, "title": "USDM"}]}
    r = await c.get("/agent/v1/chats", params={"agent": "nope"}, headers=AUTH)
    assert r.status_code == 403 and r.json()["error"] == "agent_forbidden"
    await c.aclose()


@run_async
async def test_publish_text_rules() -> None:
    mock, c = make()
    r = await c.post(
        "/agent/v1/messages",
        json={"agent": "vasya", "message_id": "m1", "chat_id": CHAT, "text": "<b>hi</b>"},
        headers=AUTH,
    )
    assert r.json() == {"ok": True, "message_id": 700, "chat_id": CHAT}
    # repeat: the key is reserved -> duplicate, nothing published again
    r = await c.post(
        "/agent/v1/messages",
        json={"agent": "vasya", "message_id": "m1", "chat_id": CHAT, "text": "<b>hi</b>"},
        headers=AUTH,
    )
    assert r.json() == {"ok": False, "duplicate": True}
    assert len(mock.published) == 1
    # refusals before reservation: 403 chat, 400 markdown, 400 too long, 400 empty
    base = {"agent": "vasya", "message_id": "m2", "chat_id": OTHER, "text": "x"}
    assert (await c.post("/agent/v1/messages", json=base, headers=AUTH)).json()[
        "error"
    ] == "chat_forbidden"
    base["chat_id"] = CHAT
    base["parse_mode"] = "markdown"
    assert (await c.post("/agent/v1/messages", json=base, headers=AUTH)).status_code == 400
    base["parse_mode"] = None
    base["text"] = "x" * 16_001
    r = await c.post("/agent/v1/messages", json=base, headers=AUTH)
    assert r.status_code == 400 and r.json()["error"] == "text_too_long"
    base["text"] = ""
    assert (await c.post("/agent/v1/messages", json=base, headers=AUTH)).status_code == 400
    assert len(mock.published) == 1 and len(mock._reserved) == 1  # nothing reserved on a refusal
    # the publication landed in the archive
    r = await c.get("/__mock/archive", params={"chat_id": CHAT})
    assert (
        r.json()["messages"][-1]["message_id"] == 700
        and r.json()["messages"][-1]["text"] == "<b>hi</b>"
    )
    await c.aclose()


@run_async
async def test_fault_injection() -> None:
    mock, c = make()
    mock.reject_html = True
    r = await c.post(
        "/agent/v1/messages",
        json={
            "agent": "vasya",
            "message_id": "h",
            "chat_id": CHAT,
            "text": "<b>x</b>",
            "parse_mode": "html",
        },
        headers=AUTH,
    )
    assert r.status_code == 400 and len(mock._reserved) == 0
    mock.reject_html = False
    mock.fail_first = 1
    body = {"agent": "vasya", "message_id": "f", "chat_id": CHAT, "text": "x"}
    assert (await c.post("/agent/v1/messages", json=body, headers=AUTH)).status_code == 500
    assert (await c.post("/agent/v1/messages", json=body, headers=AUTH)).json()["duplicate"] is True
    assert mock.published == []
    r = await c.post("/__mock/script", json={"fail_first": 0, "clear_reserved": True})
    assert r.json()["fail_first"] == 0
    assert (await c.post("/agent/v1/messages", json=body, headers=AUTH)).json()["ok"] is True
    await c.aclose()


@run_async
async def test_history_filters_and_cursor() -> None:
    _, c = make()
    url = "/agent/v1/history"
    q = {"agent": "vasya", "chat_id": CHAT}
    assert (
        await c.get(url, params={"agent": "vasya", "chat_id": OTHER}, headers=AUTH)
    ).status_code == 403
    assert (await c.get(url, params={**q, "limit": "501"}, headers=AUTH)).status_code == 400
    assert (
        await c.get(url, params={**q, "date": "2026-12-26", "from": "2026-12-20"}, headers=AUTH)
    ).status_code == 400

    async def ids(params: dict) -> list[int]:
        r = await c.get(url, params={**q, **params}, headers=AUTH)
        assert r.status_code == 200
        return [m["message_id"] for m in r.json()["messages"]]

    assert await ids({}) == [501, 502, 503]
    assert await ids({"date": "2026-12-26"}) == [501]
    assert await ids({"from": "2026-12-27"}) == [502, 503]
    assert await ids({"from": "2026-12-26", "to": "2026-12-27"}) == [501]
    assert await ids({"user_id": "5"}) == [502]
    assert await ids({"files_only": "true"}) == [501, 502]
    assert await ids({"media_group_id": "987654321"}) == [501, 502]
    assert await ids({"media_group_id": "987654321", "user_id": "123"}) == [501]
    # pages of two: no gaps, no repeats
    r = await c.get(url, params={**q, "limit": "2"}, headers=AUTH)
    page1 = [m["message_id"] for m in r.json()["messages"]]
    r = await c.get(
        url, params={**q, "limit": "2", "cursor": r.json()["next_cursor"]}, headers=AUTH
    )
    page2 = [m["message_id"] for m in r.json()["messages"]]
    assert page1 == [501, 502] and page2 == [503] and r.json()["next_cursor"] is None
    r = await c.get(url, params={"agent": "vasya", "chat_id": -1}, headers=AUTH)
    assert r.status_code == 403
    await c.aclose()


@run_async
async def test_files() -> None:
    _, c = make()
    url = "/agent/v1/files/BQACAg_example"
    r = await c.get(url, params={"agent": "vasya", "chat_id": CHAT}, headers=AUTH)
    assert r.status_code == 200 and r.content == b"hello files"
    assert r.headers["content-type"].startswith("text/plain")
    assert (
        await c.get(url, params={"agent": "vasya", "chat_id": OTHER}, headers=AUTH)
    ).status_code == 403
    r = await c.get(
        "/agent/v1/files/unknown", params={"agent": "vasya", "chat_id": CHAT}, headers=AUTH
    )
    assert r.status_code == 403 and r.json()["error"] == "file_forbidden"
    await c.aclose()


@run_async
async def test_multipart_publish_registers_the_file() -> None:
    mock, c = make()
    meta = {
        "agent": "vasya",
        "message_id": "3333",
        "request_id": None,
        "chat_id": CHAT,
        "thread_id": None,
        "reply_to_message_id": None,
        "kind": "document",
        "caption": "Отчёт",
    }
    r = await c.post(
        "/agent/v1/messages",
        files={"file": ("report.pdf", b"%PDF-1.4 fake", "application/pdf")},
        data={"metadata": __import__("json").dumps(meta)},
        headers=AUTH,
    )
    assert r.status_code == 200 and r.json()["ok"] is True
    file_id = "mockfile1"
    assert (
        mock.files[file_id]["data"] == b"%PDF-1.4 fake" and mock.files[file_id]["chat_id"] == CHAT
    )
    r = await c.get(
        f"/agent/v1/files/{file_id}", params={"agent": "vasya", "chat_id": CHAT}, headers=AUTH
    )
    assert r.content == b"%PDF-1.4 fake" and r.headers["content-type"] == "application/pdf"
    r = await c.get(
        "/agent/v1/history",
        params={"agent": "vasya", "chat_id": CHAT, "files_only": "true"},
        headers=AUTH,
    )
    sent = [
        m
        for m in r.json()["messages"]
        if m["attachments"] and m["attachments"][0]["file_id"] == file_id
    ]
    assert sent and sent[0]["attachments"][0]["name"] == "report.pdf" and sent[0]["text"] == "Отчёт"
    # refusals: empty caption, no file, other chat
    bad = {**meta, "message_id": "3334", "caption": "  "}
    r = await c.post(
        "/agent/v1/messages",
        files={"file": ("x.pdf", b"x", "application/pdf")},
        data={"metadata": __import__("json").dumps(bad)},
        headers=AUTH,
    )
    assert r.status_code == 400
    bad = {**meta, "message_id": "3335", "chat_id": OTHER}
    r = await c.post(
        "/agent/v1/messages",
        files={"file": ("x.pdf", b"x", "application/pdf")},
        data={"metadata": __import__("json").dumps(bad)},
        headers=AUTH,
    )
    assert r.status_code == 403 and r.json()["error"] == "chat_forbidden"
    await c.aclose()


def test_parse_multipart_keeps_binary_bytes() -> None:
    body = (
        b'--B\r\nContent-Disposition: form-data; name="metadata"\r\n'
        b"Content-Type: application/json\r\n"
        b'\r\n{"a":1}\r\n--B\r\nContent-Disposition: form-data; name="file"; filename="x.bin"\r\n'
        b"Content-Type: application/octet-stream\r\n\r\n\x00\x01\r\n--\r\n--B--\r\n"
    )
    parts = parse_multipart(body, "multipart/form-data; boundary=B")
    assert parts["metadata"].data == b'{"a":1}' and parts["file"].data == b"\x00\x01\r\n--"
    assert parts["file"].filename == "x.bin"
    assert parse_multipart(b"", "text/plain") == {}


@pytest.mark.parametrize("value", [True, "1", 1.0, None])
def test_is_int_rejects_non_ints(value: object) -> None:
    from skynet_agents.testing.mock_skynet import _is_int

    assert not _is_int(value)
    assert _is_int(-100)
