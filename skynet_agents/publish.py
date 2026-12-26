"""Publishing to the chat (docs/spec.md §4.3, §4.6): the one code path the runner and the tools
bridge share. Text goes as parts under the contract's 16 000 characters, Markdown -> Telegram
HTML with a plain retry on 400; files go one per multipart request. Every publication gets its
own message_id, is recorded in `messages_out`, and follows the contract's repeat rules (the same
message_id again on transport errors and 5xx; `duplicate` is a result, not an error)."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any

from .harness import Part, md_to_telegram_html, plainify
from .skynet import MAX_CAPTION_CHARS, SkynetApiError, SkynetClient, SkynetTransportError
from .store import Store

log = logging.getLogger("skynet_agents.publish")


@dataclass(frozen=True)
class Target:
    """Where a publication goes. `agent` always comes from the навес's own records, never from
    a model or a request body (docs/spec.md §4.5)."""

    agent: str
    chat_id: int
    thread_id: int | None = None
    request_id: str | None = None  # None for scheduled runs and tool-sent messages alike


def _failed(store: Store, target: Target, message_id: str, kind: str, e: Exception) -> str:
    store.record_message(
        message_id=message_id,
        request_id=target.request_id,
        agent=target.agent,
        chat_id=target.chat_id,
        kind=kind,
        status="failed",
        error=getattr(e, "code", None) or str(e)[:200],
    )
    return "failed"


async def publish_parts(
    client: SkynetClient,
    store: Store,
    target: Target,
    parts: list[Part],
    *,
    reply_to_message_id: int | None = None,
) -> list[str]:
    """Publish the parts one after another (the contract leaves ordering to the Harness). Each part
    gets its own message_id; a 400 on the HTML part is retried as plain text under the same id
    (nothing was reserved on 400). Returns a status per part; stops at the first failure."""
    results: list[str] = []
    for i, part in enumerate(parts):
        message_id = str(uuid.uuid4())
        common: dict[str, Any] = {
            "agent": target.agent,
            "message_id": message_id,
            "chat_id": target.chat_id,
            "request_id": target.request_id,
            "thread_id": target.thread_id,
            "reply_to_message_id": reply_to_message_id if i == 0 else None,
        }
        try:
            res = await client.publish_text(text=part.html, parse_mode="html", **common)
            kind = "html"
        except SkynetApiError as e:
            if e.status != 400:
                results.append(_failed(store, target, message_id, "html", e))
                break
            log.warning("agent=%s html rejected (%s): plain retry", target.agent, e.code)
            try:
                res = await client.publish_text(text=part.plain, parse_mode=None, **common)
                kind = "plain"
            except (SkynetApiError, SkynetTransportError) as e2:
                results.append(_failed(store, target, message_id, "plain", e2))
                break
        except SkynetTransportError as e:  # no answer after retries: nothing more to do here
            results.append(_failed(store, target, message_id, "html", e))
            break
        store.record_message(
            message_id=message_id,
            request_id=target.request_id,
            agent=target.agent,
            chat_id=target.chat_id,
            kind=kind,
            status=res.status,
            telegram_message_id=res.telegram_message_id,
        )
        results.append(res.status)
    return results


def caption_variants(caption: str) -> list[tuple[str, str | None]]:
    """(caption, parse_mode) to try in order: HTML when it fits 1023 characters, then plain.
    The contract caps the caption after markup is parsed; an over-long caption is cut with an
    ellipsis rather than refused — the file must reach the chat."""
    out: list[tuple[str, str | None]] = []
    html = md_to_telegram_html(caption)
    if html and len(html) <= MAX_CAPTION_CHARS:
        out.append((html, "html"))
    plain = plainify(caption) or caption
    if len(plain) > MAX_CAPTION_CHARS:
        plain = plain[: MAX_CAPTION_CHARS - 1] + "…"
    out.append((plain, None))
    return out


async def publish_file(
    client: SkynetClient,
    store: Store,
    target: Target,
    *,
    name: str,
    data: bytes,
    kind: str,
    caption: str,
    content_type: str | None = None,
    reply_to_message_id: int | None = None,
) -> str:
    """One file, one multipart request; the same message_id for the plain retry. Returns
    posted | duplicate | failed."""
    message_id = str(uuid.uuid4())
    common: dict[str, Any] = {
        "agent": target.agent,
        "message_id": message_id,
        "chat_id": target.chat_id,
        "filename": name,
        "data": data,
        "kind": kind,
        "content_type": content_type,
        "request_id": target.request_id,
        "thread_id": target.thread_id,
        "reply_to_message_id": reply_to_message_id,
    }
    variants = caption_variants(caption)
    for i, (text, parse_mode) in enumerate(variants):
        try:
            res = await client.publish_file(caption=text, parse_mode=parse_mode, **common)
        except SkynetApiError as e:
            retry_plain = e.status == 400 and i + 1 < len(variants)
            if not retry_plain:
                return _failed(store, target, message_id, "file", e)
            log.warning("agent=%s file caption rejected (%s): plain retry", target.agent, e.code)
        except (SkynetTransportError, ValueError) as e:
            return _failed(store, target, message_id, "file", e)
        else:
            store.record_message(
                message_id=message_id,
                request_id=target.request_id,
                agent=target.agent,
                chat_id=target.chat_id,
                kind="file",
                status=res.status,
                telegram_message_id=res.telegram_message_id,
            )
            return res.status
    return "failed"
