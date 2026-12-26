"""Skynet client against the fake: chats, text and file publishing, history, downloads — the
contract's shapes and retry rules."""

from __future__ import annotations

import httpx
import pytest

from skynet_agents.skynet import ChatCache, SkynetApiError, SkynetClient, SkynetTransportError

from .conftest import TOKEN, FakeSkynet, run_async


def client_for(
    fake: FakeSkynet, retries: int = 2, token: str = TOKEN
) -> tuple[SkynetClient, httpx.AsyncClient]:
    fake.chats.setdefault("alpha", [{"chat_id": -1, "title": "T"}])  # the agent's allowed group
    http = httpx.AsyncClient(transport=fake.transport())
    return SkynetClient("http://skynet.test", token, http, retries=retries), http


def err(status: int, code: str) -> httpx.Response:
    return httpx.Response(status, json={"ok": False, "error": code})


@run_async
async def test_chats() -> None:
    fake = FakeSkynet()
    fake.chats["alpha"] = [{"chat_id": -1, "title": "USDM"}]
    client, http = client_for(fake)
    assert await client.chats("alpha") == [{"chat_id": -1, "title": "USDM"}]
    with pytest.raises(SkynetApiError) as e:
        await client.chats("nope")
    assert e.value.status == 403 and e.value.code == "agent_forbidden"
    assert fake.requests[0].url.params["agent"] == "alpha"
    await http.aclose()


@run_async
async def test_publish_posts_with_agent_and_ids() -> None:
    fake = FakeSkynet()
    client, http = client_for(fake)
    res = await client.publish_text(
        agent="alpha",
        message_id="m1",
        chat_id=-1,
        text="<b>x</b>",
        request_id="r1",
        thread_id=None,
        reply_to_message_id=456,
        parse_mode="html",  # noqa: E231
    )
    assert res.status == "posted" and res.telegram_message_id == 700
    body = fake.published[0]
    assert body["agent"] == "alpha" and body["message_id"] == "m1" and body["parse_mode"] == "html"
    assert body["request_id"] == "r1" and body["reply_to_message_id"] == 456
    assert "thread_id" not in body  # null fields are omitted, not sent as null
    await http.aclose()


@run_async
async def test_duplicate_is_returned_as_such() -> None:
    fake = FakeSkynet()
    client, http = client_for(fake)
    await client.publish_text(agent="alpha", message_id="m1", chat_id=-1, text="a")
    res = await client.publish_text(agent="alpha", message_id="m1", chat_id=-1, text="a")
    assert res.status == "duplicate"
    assert len(fake.published) == 1
    await http.aclose()


@run_async
async def test_5xx_retries_the_same_message_id_and_lands_on_duplicate() -> None:
    fake = FakeSkynet()
    fake.next_responses = [err(500, "delivery_failed")]
    client, http = client_for(fake)
    res = await client.publish_text(agent="alpha", message_id="m1", chat_id=-1, text="a")
    assert res.status == "duplicate"  # the key was reserved before the failed delivery
    bodies = fake.bodies()
    assert [b["message_id"] for b in bodies] == ["m1", "m1"]
    await http.aclose()


@run_async
async def test_transport_error_that_never_arrived_retries_to_posted() -> None:
    fake = FakeSkynet()
    fake.next_responses = [httpx.ConnectError("down")]
    client, http = client_for(fake)
    res = await client.publish_text(agent="alpha", message_id="m1", chat_id=-1, text="a")
    assert res.status == "posted"
    assert [b["message_id"] for b in fake.bodies()] == ["m1", "m1"]
    await http.aclose()


@run_async
async def test_retries_exhausted() -> None:
    fake = FakeSkynet()
    fake.next_responses = [httpx.ConnectError("down")] * 3
    client, http = client_for(fake, retries=2)
    with pytest.raises(SkynetTransportError):
        await client.publish_text(agent="alpha", message_id="m1", chat_id=-1, text="a")
    assert len(fake.bodies()) == 3
    await http.aclose()


@run_async
@pytest.mark.parametrize(
    ("response", "status", "code"),
    [
        (err(400, "text_too_long"), 400, "text_too_long"),
        (err(400, "invalid_request"), 400, "invalid_request"),
        (err(403, "chat_forbidden"), 403, "chat_forbidden"),
    ],
)
async def test_client_errors_are_not_retried(
    response: httpx.Response, status: int, code: str
) -> None:
    fake = FakeSkynet()
    fake.next_responses = [response]
    client, http = client_for(fake)
    with pytest.raises(SkynetApiError) as e:
        await client.publish_text(agent="alpha", message_id="m1", chat_id=-1, text="a")
    assert (e.value.status, e.value.code) == (status, code)
    assert len(fake.bodies()) == 1
    await http.aclose()


@run_async
async def test_wrong_token() -> None:
    fake = FakeSkynet()
    client, http = client_for(fake, token="wrong")
    with pytest.raises(SkynetApiError) as e:
        await client.chats("alpha")
    assert e.value.status == 401
    await http.aclose()


@run_async
async def test_chat_cache_tolerates_failures() -> None:
    fake = FakeSkynet()
    fake.chats["alpha"] = [{"chat_id": -1, "title": "USDM"}]
    client, http = client_for(fake)
    cache = ChatCache(client)
    assert await cache.titles("alpha") == {-1: "USDM"}
    assert await cache.titles("nope") == {}  # 403 is not an exception for the caller
    await http.aclose()


# -- Этап 2 и 3: history and files ------------------------------------------------------


@run_async
async def test_history_params_and_cursor() -> None:
    fake = FakeSkynet()
    client, http = client_for(fake)
    fake.mock.archive[-1] = [
        {
            "message_id": i,
            "date": f"2026-12-2{i % 9}T10:00:00Z",
            "author": {"user_id": 7},
            "media_group_id": "987",
            "attachments": [{"type": "photo"}],
        }
        for i in range(3)
    ]
    page = await client.history(
        agent="alpha",
        chat_id=-1,
        from_date="2026-12-20",
        to_date="2026-12-27",
        user_id=7,
        files_only=True,
        media_group_id="987",
        limit=2,
    )
    assert [m["message_id"] for m in page["messages"]] == [0, 1] and page["next_cursor"]
    q = fake.requests[-1].url.params
    assert q["from"] == "2026-12-20" and q["to"] == "2026-12-27" and q["files_only"] == "true"
    assert q["media_group_id"] == "987" and q["limit"] == "2" and q["user_id"] == "7"
    assert "date" not in q and "cursor" not in q
    page2 = await client.history(agent="alpha", chat_id=-1, limit=2, cursor=page["next_cursor"])
    assert [m["message_id"] for m in page2["messages"]] == [2] and page2["next_cursor"] is None
    with pytest.raises(SkynetApiError) as e:
        await client.history(agent="alpha", chat_id=-2)
    assert (e.value.status, e.value.code) == (403, "chat_forbidden")
    await http.aclose()


@run_async
async def test_download_file() -> None:
    fake = FakeSkynet()
    client, http = client_for(fake)
    fake.mock.files["BQACAg_x"] = {"chat_id": -1, "data": b"%PDF-1.4", "mime": "application/pdf"}
    data, mime = await client.download_file(agent="alpha", chat_id=-1, file_id="BQACAg_x")
    assert (data, mime) == (b"%PDF-1.4", "application/pdf")
    assert fake.requests[-1].url.path == "/agent/v1/files/BQACAg_x"
    with pytest.raises(SkynetApiError) as e:
        await client.download_file(agent="alpha", chat_id=-1, file_id="unknown")
    assert (e.value.status, e.value.code) == (403, "file_forbidden")
    # a file id with a slash is still one path segment
    with pytest.raises(SkynetApiError):  # unknown id: 403, but the path is one encoded segment
        await client.download_file(agent="alpha", chat_id=-1, file_id="a b?c")
    assert fake.requests[-1].url.raw_path.decode().startswith("/agent/v1/files/a%20b%3Fc")
    # the size limit is enforced here too
    with pytest.raises(SkynetApiError) as e2:
        await client.download_file(agent="alpha", chat_id=-1, file_id="BQACAg_x", max_bytes=3)
    assert (e2.value.status, e2.value.code) == (413, "file_too_large")
    await http.aclose()


@run_async
async def test_publish_file_multipart() -> None:
    fake = FakeSkynet()
    client, http = client_for(fake)
    res = await client.publish_file(
        agent="alpha",
        message_id="f1",
        chat_id=-1,
        filename="../../report.pdf",
        data=b"%PDF-1.4",
        kind="document",
        caption="Отчёт за декабрь",
        request_id="r1",
        reply_to_message_id=456,
    )
    assert res.status == "posted" and res.telegram_message_id == 700
    body = fake.published[0]
    assert body["kind"] == "document" and body["caption"] == "Отчёт за декабрь"
    assert body["message_id"] == "f1" and body["reply_to_message_id"] == 456
    sent = fake.mock.files["mockfile1"]
    assert sent["data"] == b"%PDF-1.4" and sent["chat_id"] == -1
    # the same message_id again is a duplicate, 5xx retries under the same id
    res = await client.publish_file(
        agent="alpha",
        message_id="f1",
        chat_id=-1,
        filename="x.pdf",
        data=b"1",
        kind="document",
        caption="c",  # noqa: E231
    )
    assert res.status == "duplicate"
    with pytest.raises(ValueError):
        await client.publish_file(
            agent="alpha",
            message_id="f2",
            chat_id=-1,
            filename="x.pdf",
            data=b"1",
            kind="document",
            caption="   ",  # noqa: E231
        )
    await http.aclose()


@run_async
async def test_file_helpers() -> None:
    from skynet_agents.skynet import file_kind, guess_mime

    assert file_kind("a.JPG") == "photo" and file_kind("a.pdf") == "document"
    assert guess_mime("a.pdf") == "application/pdf" and guess_mime("a.unknownext") is None
