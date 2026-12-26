"""One run: task -> task.md -> harness -> parts -> publish sequentially (retries per the contract)
-> status. The reply guarantee lives here (docs/spec.md §4.4): the final text is always
published; when the harness fails, times out or returns nothing, the agent's error_reply is
published instead. Nothing in a run escapes without a recorded status."""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from .agents import AgentRegistry
from .config import Settings
from .dispatcher import RunTask
from .harness import (
    Attachment,
    Harness,
    HarnessInput,
    Part,
    escape_text,
    format_task,
    render_parts,
)
from .skynet import ChatCache, SkynetApiError, SkynetClient, SkynetTransportError
from .store import Store

log = logging.getLogger("skynet_agents.runner")


def _error_parts(text: str, limit: int) -> list[Part]:
    text = (text or "").strip()[:limit]
    return [Part(html=escape_text(text), plain=text)]


async def run_task(
    task: RunTask,
    *,
    client: SkynetClient,
    store: Store,
    settings: Settings,
    registry: AgentRegistry,
    harness: Harness,
    chats: ChatCache,
) -> str:
    agent = registry.get(task.agent)
    if agent is None:  # removed between intake and run
        store.finish_run(task.exec_id, status="error", error="agent_unknown")
        return "error"
    run_dir = settings.data_dir / "runs" / task.exec_id
    workdir = run_dir / "work"
    workdir.mkdir(parents=True, exist_ok=True)
    status, error = "posted", None
    try:
        titles = await chats.titles(task.agent)  # never raises: a missing title is not a failure
        inp = HarnessInput(
            agent=agent,
            request_id=task.request_id,
            chat_id=task.chat_id,
            thread_id=task.thread_id,
            reply_to_message_id=task.reply_to_message_id,
            author=task.author,
            text=task.text,
            context=task.context,
            attachments=[
                a if isinstance(a, Attachment) else Attachment(**a) for a in task.attachments
            ],
            media_group_id=task.media_group_id,
            chat_title=titles.get(task.chat_id),
            source=task.source,
            workdir=workdir,
            run_dir=run_dir,
            exec_id=task.exec_id,
            user=str(
                (task.author or {}).get("user_id")
                or ("schedule" if task.source == "schedule" else "unknown")
            ),
        )
        (run_dir / "task.md").write_text(format_task(inp), encoding="utf-8")
        try:
            out = await asyncio.wait_for(harness.run(inp), timeout=settings.run_timeout)
            reply = (out.text or "").strip()
            if not reply:
                raise RuntimeError("harness returned an empty reply")
            parts = render_parts(reply, settings.max_text_chars)
        except TimeoutError:
            parts = _error_parts(agent.error_reply, settings.max_text_chars)
            status, error = "error", f"timeout after {settings.run_timeout:.0f}s"
        except Exception as e:  # noqa: BLE001
            log.exception("agent=%s exec=%s harness failed", task.agent, task.exec_id[:8])
            parts = _error_parts(agent.error_reply, settings.max_text_chars)
            status, error = "error", f"{type(e).__name__}: {e}"[:500]
    except Exception as e:  # noqa: BLE001 — preparation failed: the chat still gets an answer
        log.exception("agent=%s exec=%s run preparation failed", task.agent, task.exec_id[:8])
        parts = _error_parts(agent.error_reply, settings.max_text_chars)
        status, error = "error", f"{type(e).__name__}: {e}"[:500]

    results = await _publish(client, store, task, parts, settings)
    if "failed" in results:
        status = "publish_failed"
    elif status != "error" and results and all(r == "duplicate" for r in results):
        status = "duplicate"
    store.finish_run(task.exec_id, status=status, error=error)
    log.info(
        "agent=%s exec=%s request=%s -> %s (%s)",
        task.agent,
        task.exec_id[:8],
        task.request_id,
        status,
        ",".join(results) or "nothing",
    )
    return status


async def _publish(
    client: SkynetClient,
    store: Store,
    task: RunTask,
    parts: list[Part],
    settings: Settings,
) -> list[str]:
    """Publish the parts one after another (the contract leaves ordering to the Harness). Each part
    gets its own message_id; a 400 on the HTML part is retried as plain text under the same id
    (nothing was reserved on 400)."""
    results: list[str] = []
    for i, part in enumerate(parts):
        message_id = str(uuid.uuid4())
        common: dict[str, Any] = {
            "agent": task.agent,
            "message_id": message_id,
            "chat_id": task.chat_id,
            "request_id": task.request_id,
            "thread_id": task.thread_id,
            "reply_to_message_id": task.reply_to_message_id if i == 0 else None,
        }

        def failed(kind: str, e: Exception, message_id: str = message_id) -> None:
            store.record_message(
                message_id=message_id,
                request_id=task.request_id,
                agent=task.agent,
                chat_id=task.chat_id,
                kind=kind,
                status="failed",
                error=getattr(e, "code", None) or str(e)[:200],
            )
            results.append("failed")

        try:
            res = await client.publish_text(text=part.html, parse_mode="html", **common)
            kind = "html"
        except SkynetApiError as e:
            if e.status != 400:
                failed("html", e)
                break
            log.warning("agent=%s html rejected (%s): plain retry", task.agent, e.code)
            try:
                res = await client.publish_text(text=part.plain, parse_mode=None, **common)
                kind = "plain"
            except (SkynetApiError, SkynetTransportError) as e2:
                failed("plain", e2)
                break
        except SkynetTransportError as e:  # no answer after retries: nothing more to do here
            failed("html", e)
            break
        store.record_message(
            message_id=message_id,
            request_id=task.request_id,
            agent=task.agent,
            chat_id=task.chat_id,
            kind=kind,
            status=res.status,
            telegram_message_id=res.telegram_message_id,
        )
        results.append(res.status)
    return results
