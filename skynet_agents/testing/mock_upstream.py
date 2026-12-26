"""Mock OpenAI-compatible upstream for local runs and tests (no real router needed). The навес's
LLM proxy talks to it exactly as to a real router. Endpoints: GET /v1/models, POST
/v1/chat/completions (stream and non-stream, with an OpenAI-style `usage`), GET /mock/calls,
POST /mock/behavior, POST /mock/reset. Model-name suffixes force failures: `*-500`, `*-429`,
`*-hang` (sleeps; for TTFB-timeout tests). The process form: scripts/mock_upstream.py.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI(title="mock-upstream")
STATE: dict[str, Any] = {"calls": [], "behavior": {}, "seq": 0}


def _final_text(model: str, request: dict[str, Any]) -> str:
    msgs = request.get("messages") or []
    last_user = next((m for m in reversed(msgs) if m.get("role") == "user"), {})
    content = last_user.get("content")
    if isinstance(content, list):
        content = " ".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
    snippet = (content or "")[-80:].replace("\n", " ")
    return f"Мок-ответ модели {model}: понял, «{snippet}»."


def _usage(request: dict[str, Any], text: str) -> dict[str, Any]:
    n_msgs = len(request.get("messages") or [])
    completion = max(1, len(text) // 4)
    return {
        "prompt_tokens": 100 * n_msgs + 50,
        "completion_tokens": completion,
        "total_tokens": 100 * n_msgs + 50 + completion,
        "prompt_tokens_details": {"cached_tokens": 10 if n_msgs > 2 else 0},
    }


@app.get("/v1/models")
async def models() -> dict[str, Any]:
    seen = {c["model"] for c in STATE["calls"]} | set(STATE["behavior"]) | {"mock-a", "mock-b"}
    return {
        "object": "list",
        "data": [{"id": n, "object": "model", "owned_by": "mock"} for n in sorted(seen)],
    }


@app.get("/mock/calls")
async def calls() -> dict[str, Any]:
    return {"n": len(STATE["calls"]), "calls": STATE["calls"][-50:]}


@app.post("/mock/behavior")
async def behavior(request: Request) -> dict[str, Any]:
    b = await request.json()
    changes = {k: v for k, v in b.items() if k != "model"}
    STATE["behavior"].setdefault(b["model"], {}).update(changes)
    return {"ok": True, "behavior": STATE["behavior"]}


@app.post("/mock/reset")
async def reset() -> dict[str, Any]:
    STATE["calls"].clear()
    STATE["behavior"].clear()
    return {"ok": True}


def _take_failure(model: str) -> dict[str, Any] | None:
    b = STATE["behavior"].get(model)
    if not b:
        return None
    if b.get("hang"):
        return {"hang": True}
    if b.get("times", 0) > 0 and b.get("status"):
        b["times"] -= 1
        return {"status": int(b["status"])}
    return None


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    model = body.get("model") or "mock-a"
    STATE["seq"] += 1
    msgs = body.get("messages") or []
    STATE["calls"].append(
        {
            "seq": STATE["seq"],
            "ts": time.time(),
            "model": model,
            "stream": bool(body.get("stream")),
            "n_messages": len(msgs),
            "auth": request.headers.get("authorization", "")[:12],
            "stream_options": body.get("stream_options"),
        }
    )
    failure = _take_failure(model) if not model.endswith(("-500", "-429", "-hang")) else None
    if model.endswith("-500") or (failure and failure.get("status") == 500):
        return JSONResponse({"error": {"message": "mock: internal error"}}, status_code=500)
    if model.endswith("-429") or (failure and failure.get("status") == 429):
        return JSONResponse({"error": {"message": "mock: rate limited", "type": "rate_limit"}}, 429)
    if model.endswith("-hang") or (failure and failure.get("hang")):
        await asyncio.sleep(120)

    text = _final_text(model, body)
    usage = _usage(body, text)
    rid = f"chatcmpl-mock{STATE['seq']}"
    created = int(time.time())
    if not body.get("stream"):
        return {
            "id": rid,
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
            "usage": usage,
        }

    async def sse():
        base = {"id": rid, "object": "chat.completion.chunk", "created": created, "model": model}
        include_usage = bool((body.get("stream_options") or {}).get("include_usage"))

        def ev(delta: dict[str, Any]) -> bytes:
            chunk = {**base, "choices": [{"index": 0, "delta": delta}]}
            return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode()

        yield ev({"role": "assistant"})
        for i in range(0, len(text), 12):
            yield ev({"content": text[i : i + 12]})
        stop = {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
        yield f"data: {json.dumps(stop)}\n\n".encode()
        if include_usage:
            yield f"data: {json.dumps({**base, 'choices': [], 'usage': usage})}\n\n".encode()
        yield b"data: [DONE]\n\n"

    return StreamingResponse(sse(), media_type="text/event-stream")
