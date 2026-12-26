"""The LLM proxy against a scripted upstream (httpx.MockTransport): token, fallback, usage."""

from __future__ import annotations

import json
from typing import Any

import httpx

from skynet_agents.config import Settings
from skynet_agents.proxy import (
    SYSTEM_USER,
    Pricing,
    TokenMinter,
    create_proxy_app,
    make_upstream_client,
)
from skynet_agents.store import Store

from .conftest import run_async

USAGE = {"prompt_tokens": 150, "completion_tokens": 10, "total_tokens": 160}


def ok(model: str = "mock-a", text: str = "ответ") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "x",
            "object": "chat.completion",
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}}],
            "usage": USAGE,
        },
    )


def sse(model: str = "mock-a", text: str = "stream-ok") -> httpx.Response:
    def chunk(delta: dict[str, Any], **extra: Any) -> str:
        event = {
            "object": "chat.completion.chunk",
            "model": model,
            "choices": [{"index": 0, "delta": delta}],
            **extra,
        }
        return f"data: {json.dumps(event)}\n\n"

    body = (
        chunk({"role": "assistant"})
        + chunk({"content": text})
        + chunk({}, finish_reason="stop")
        + chunk({}, usage=USAGE)
        + "data: [DONE]\n\n"
    )
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {
        "agents_auth_token": "t",
        "llm_base_url": "http://up.test/v1",
        "llm_api_key": "UPSTREAM-KEY",
        "llm_models": ("mock-a", "mock-b"),
        "price_in_per_m": 1.0,
        "price_cached_in_per_m": 0.1,
        "price_out_per_m": 5.0,
        "limit_usd_per_hour": 10.0,
        "limit_usd_per_day": 100.0,
        "limit_usd_per_week": 500.0,
        "exec_max_calls": 40,
        "exec_max_usd": 3.0,
    }
    base.update(kw)
    return Settings(**base)


def wired(tmp_path, responses: list[httpx.Response | Exception] | None = None, **kw: Any):  # type: ignore[no-untyped-def]
    """(client, store, seen upstream requests, the minter that signs our tokens)"""
    store = Store(tmp_path / "db.sqlite")
    seen: list[httpx.Request] = []
    queue = list(responses or [])

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        r = queue.pop(0) if queue else ok()
        if isinstance(r, Exception):
            raise r
        return r

    s = settings(**kw)
    minter = TokenMinter()
    upstream = make_upstream_client(s, httpx.MockTransport(handler))
    app = create_proxy_app(s, store, minter, upstream)
    return (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy"),
        store,
        seen,
        minter,
    )


def token(minter: TokenMinter, user: str = "123", exec_id: str = "e1") -> str:
    return minter.mint(agent="alpha", user=user, exec_id=exec_id, ttl=60)


BODY = {"model": "mock-a", "messages": [{"role": "user", "content": "привет"}]}


def test_token_minter() -> None:
    m = TokenMinter()
    t = m.mint(agent="a", user="1", exec_id="e", ttl=60)
    assert t.startswith("v1.") and m.verify(t) == {
        "agent": "a",
        "user": "1",
        "exec": "e",
        "exp": m.verify(t)["exp"],
    }  # type: ignore[index]
    assert m.verify(t + "x") is None and m.verify("v1.bad.bad") is None
    expired = m.mint(agent="a", user="1", exec_id="e", ttl=-1)
    assert m.verify(expired) is None
    assert TokenMinter(b"other").verify(t) is None  # another навес, another secret


def test_pricing() -> None:
    p = Pricing(settings(model_price_multipliers=(("big", 2.0),)))
    assert p.cost_micro("mock-a", 1_000_000, 0, 0) == 1_000_000
    assert p.cost_micro("mock-a", 0, 1_000_000, 0) == 5_000_000
    assert p.cost_micro("mock-a", 1_000_000, 0, 400_000) == 600_000 + 40_000
    assert p.cost_micro("big", 1_000_000, 0, 0) == 2_000_000


@run_async
async def test_requires_a_valid_token(tmp_path) -> None:  # type: ignore[no-untyped-def]
    c, store, seen, _ = wired(tmp_path)
    r = await c.post("/v1/chat/completions", json=BODY)
    assert r.status_code == 401 and r.json()["error"]["type"] == "invalid_token"
    r = await c.post("/v1/chat/completions", json=BODY, headers={"Authorization": "Bearer v1.x.y"})
    assert r.status_code == 401
    assert seen == [] and store.usage_totals() == []
    await c.aclose()


@run_async
async def test_non_stream_records_reported_usage(tmp_path) -> None:  # type: ignore[no-untyped-def]
    c, store, seen, minter = wired(tmp_path, [ok(text="ответ")])
    r = await c.post(
        "/v1/chat/completions",
        json={**BODY, "stream": False},
        headers={"Authorization": f"Bearer {token(minter)}"},
    )
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "ответ"
    assert seen[0].headers["authorization"] == "Bearer UPSTREAM-KEY"  # the key lives in the proxy
    assert seen[0].url.path == "/v1/chat/completions"
    totals = store.usage_totals()
    assert totals == [
        {
            "model": "mock-a",
            "status": "ok",
            "calls": 1,
            "prompt_tokens": 150,
            "completion_tokens": 10,
            "cost_micro": 150 + 50,
        }
    ]
    spent, _ = store.user_cost_since("123", 0)
    assert spent == 200
    await c.aclose()


@run_async
async def test_stream_passthrough_and_usage_from_sse(tmp_path) -> None:  # type: ignore[no-untyped-def]
    c, store, _, minter = wired(tmp_path, [sse()])
    r = await c.post(
        "/v1/chat/completions",
        json={**BODY, "stream": True, "stream_options": {"include_usage": True}},
        headers={"Authorization": f"Bearer {token(minter)}"},
    )
    text = r.text
    assert r.status_code == 200 and "stream-ok" in text and "[DONE]" in text
    totals = store.usage_totals()
    assert totals[0]["status"] == "ok" and totals[0]["prompt_tokens"] == 150
    await c.aclose()


@run_async
async def test_fallback_to_the_next_model(tmp_path) -> None:  # type: ignore[no-untyped-def]
    c, store, seen, minter = wired(
        tmp_path, [httpx.Response(500, json={"error": "x"}), ok(model="mock-b")]
    )
    r = await c.post(
        "/v1/chat/completions", json=BODY, headers={"Authorization": f"Bearer {token(minter)}"}
    )
    assert r.status_code == 200 and r.json()["model"] == "mock-b"
    assert [json.loads(q.content)["model"] for q in seen] == ["mock-a", "mock-b"]
    assert [u["model"] for u in store.usage_totals()] == ["mock-b"]
    await c.aclose()


@run_async
async def test_connect_error_switches_and_4xx_does_not(tmp_path) -> None:  # type: ignore[no-untyped-def]
    c, _, seen, minter = wired(tmp_path, [httpx.ConnectError("down"), ok(model="mock-b")])
    r = await c.post(
        "/v1/chat/completions",
        json=BODY,
        headers={"Authorization": f"Bearer {token(minter, exec_id='e1')}"},
    )
    assert r.status_code == 200 and r.json()["model"] == "mock-b"
    await c.aclose()
    c, store, seen, minter = wired(tmp_path / "b", [httpx.Response(401, text="bad key")])
    r = await c.post(
        "/v1/chat/completions", json=BODY, headers={"Authorization": f"Bearer {token(minter)}"}
    )
    assert r.status_code == 401 and r.json()["error"]["type"] == "upstream_error"
    assert len(seen) == 1  # no fallback on a plain 4xx
    assert store.usage_totals() == []
    await c.aclose()


@run_async
async def test_chain_exhausted_is_502_and_recorded(tmp_path) -> None:  # type: ignore[no-untyped-def]
    c, store, seen, minter = wired(
        tmp_path, [httpx.Response(503, text="a"), httpx.Response(503, text="b")]
    )
    r = await c.post(
        "/v1/chat/completions", json=BODY, headers={"Authorization": f"Bearer {token(minter)}"}
    )
    assert r.status_code == 502 and r.json()["error"]["type"] == "upstream_unavailable"
    assert len(seen) == 2 and store.usage_totals()[0]["status"] == "upstream_503"
    await c.aclose()


@run_async
async def test_model_outside_the_chain_is_refused(tmp_path) -> None:  # type: ignore[no-untyped-def]
    c, _, seen, minter = wired(tmp_path)
    r = await c.post(
        "/v1/chat/completions",
        json={**BODY, "model": "gpt-x"},
        headers={"Authorization": f"Bearer {token(minter)}"},
    )
    assert r.status_code == 400 and r.json()["error"]["type"] == "model_not_found" and seen == []
    r = await c.get("/v1/models")
    assert [m["id"] for m in r.json()["data"]] == ["mock-a", "mock-b"]
    await c.aclose()


@run_async
async def test_user_window_limit(tmp_path) -> None:  # type: ignore[no-untyped-def]
    # one call costs 200 micro-USD; the hour window allows 100 -> the second call is refused
    c, _, seen, minter = wired(tmp_path, limit_usd_per_hour=0.0001)
    h = {"Authorization": f"Bearer {token(minter, exec_id='e1')}"}
    assert (await c.post("/v1/chat/completions", json=BODY, headers=h)).status_code == 200
    h2 = {"Authorization": f"Bearer {token(minter, exec_id='e2')}"}
    r = await c.post("/v1/chat/completions", json=BODY, headers=h2)
    assert r.status_code == 429
    assert r.json()["error"]["type"] == "limit_reached" and r.json()["error"]["window"] == "hour"
    assert len(seen) == 1  # refused before any upstream call
    await c.aclose()


@run_async
async def test_run_budget(tmp_path) -> None:  # type: ignore[no-untyped-def]
    c, _, seen, minter = wired(tmp_path, exec_max_calls=1)
    h = {"Authorization": f"Bearer {token(minter, exec_id='same')}"}
    assert (await c.post("/v1/chat/completions", json=BODY, headers=h)).status_code == 200
    r = await c.post("/v1/chat/completions", json=BODY, headers=h)
    assert r.status_code == 429 and r.json()["error"]["type"] == "execution_budget_exhausted"
    assert len(seen) == 1
    await c.aclose()


@run_async
async def test_system_user_is_outside_the_windows_not_the_budget(tmp_path) -> None:  # type: ignore[no-untyped-def]
    c, _, seen, minter = wired(tmp_path, limit_usd_per_hour=0.0001, exec_max_calls=2)
    for i in range(2):
        h = {"Authorization": f"Bearer {token(minter, user=SYSTEM_USER, exec_id=f'sys{i}')}"}
        assert (await c.post("/v1/chat/completions", json=BODY, headers=h)).status_code == 200
    assert len(seen) == 2
    await c.aclose()
