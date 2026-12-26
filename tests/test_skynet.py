"""Skynet client against the fake: chats, publishing, the contract's retry rules."""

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
