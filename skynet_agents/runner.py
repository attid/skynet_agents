"""One run: task -> inbox -> task.md -> harness -> parts -> publish sequentially (retries per the
contract) -> outbox -> status. The reply guarantee lives here (docs/spec.md §4.4): the final text
is always published; when the harness fails, times out or returns nothing, the agent's error_reply
is published instead. With tools (M3) a run may have sent messages itself: an empty final after
that is fine, a short one is dropped, nothing sent at all is still an error. Nothing in a run
escapes without a recorded status."""

from __future__ import annotations

import asyncio
import logging
import mimetypes
from typing import Any

from .agents import AgentRegistry
from .config import Settings
from .dispatcher import RunTask
from .git_sync import GitSync
from .harness import (
    Harness,
    HarnessInput,
    HarnessLimit,
    InboxFile,
    Part,
    escape_text,
    format_task,
    render_parts,
)
from .publish import Target, publish_file, publish_parts
from .sandbox import SANDBOX_INBOX
from .skynet import (
    MAX_FILE_BYTES,
    ChatCache,
    SkynetApiError,
    SkynetClient,
    SkynetTransportError,
    file_kind,
    guess_mime,
)
from .store import Store

log = logging.getLogger("skynet_agents.runner")


def _error_parts(text: str, limit: int) -> list[Part]:
    text = (text or "").strip()[:limit]
    return [Part(html=escape_text(text), plain=text)]


def _inbox_name(a: dict[str, Any], file_id: str, mime: str | None) -> str:
    """A file name for the inbox: the attachment's own name, else its id with an extension."""
    raw = str(a.get("name") or "").strip()
    name = raw.replace("\\", "_").split("/")[-1] or file_id
    if "." not in name and mime:  # photos and voice come unnamed: give them their extension
        ext = mimetypes.guess_extension(mime)
        if ext:
            name += ext
    return name[:120]


async def fetch_inbox(
    client: SkynetClient,
    inp: HarnessInput,
    inbox_dir: Any,
    *,
    max_files: int,
) -> list[InboxFile]:
    """Download the task's attachments (the whole album when the task carries a media_group_id)
    into the run's inbox. A file that cannot be fetched is listed as such, never a failed run."""
    wanted: list[dict[str, Any]] = [
        (a if isinstance(a, dict) else vars(a)) for a in inp.attachments
    ]
    if inp.media_group_id:
        try:
            page = await client.history(
                agent=inp.agent.agent_id,
                chat_id=inp.chat_id,
                media_group_id=inp.media_group_id,
                limit=50,
            )
            known = {a.get("file_id") for a in wanted}
            for m in page.get("messages") or []:
                for a in m.get("attachments") or []:
                    if isinstance(a, dict) and a.get("file_id") not in known:
                        wanted.append(a)
                        known.add(a.get("file_id"))
        except (SkynetApiError, SkynetTransportError) as e:
            log.warning(
                "agent=%s album %s: history unavailable (%s)",
                inp.agent.agent_id,
                inp.media_group_id,
                getattr(e, "code", e),
            )
    files: list[InboxFile] = []
    for a in wanted[:max_files]:
        file_id = str(a.get("file_id") or "")
        name = _inbox_name(a, file_id or "file", a.get("mime_type"))
        if not file_id:
            files.append(InboxFile(name=name, error="no file_id"))
            continue
        try:
            data, mime = await client.download_file(
                agent=inp.agent.agent_id, chat_id=inp.chat_id, file_id=file_id
            )
        except (SkynetApiError, SkynetTransportError) as e:
            code = str(getattr(e, "code", None) or e)[:120]
            log.info(
                "agent=%s exec=%s inbox: %s not fetched (%s)",
                inp.agent.agent_id,
                inp.exec_id[:8],
                name,
                code,
            )
            files.append(InboxFile(name=name, error=code))
            continue
        safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in name) or "file"
        (inbox_dir / safe).write_bytes(data)
        files.append(
            InboxFile(
                name=name,
                path=f"{SANDBOX_INBOX}/{safe}",
                size=len(data),
                mime_type=mime or a.get("mime_type"),
            )
        )
    return files


def _is_short_final(reply: str, limit: int) -> bool:
    """«Готово» after a sent message is noise: a short final without links is dropped."""
    return len(reply) <= limit and "http" not in reply and "![" not in reply


def _outbox_files(outbox: Any) -> list[Any]:
    if outbox is None:
        return []
    return sorted(p for p in outbox.iterdir() if p.is_file())


async def run_task(
    task: RunTask,
    *,
    client: SkynetClient,
    store: Store,
    settings: Settings,
    registry: AgentRegistry,
    harness: Harness,
    chats: ChatCache,
    git: GitSync | None = None,
    extra_notes: list[str] | None = None,
) -> str:
    registry.refresh()  # the agent may have edited its config.json in the sandbox (M4)
    agent = registry.get(task.agent)
    if agent is None:  # removed between intake and run
        store.finish_run(task.exec_id, status="error", error="agent_unknown")
        return "error"
    run_dir = settings.data_dir / "runs" / task.exec_id
    workdir = run_dir / "work"
    inbox = run_dir / "inbox"
    outbox = run_dir / "outbox"
    for d in (workdir, inbox, outbox):
        d.mkdir(parents=True, exist_ok=True)
    status, error = "posted", None
    target = Target(
        agent=task.agent, chat_id=task.chat_id, thread_id=task.thread_id, request_id=task.request_id
    )
    try:
        titles = await chats.titles(task.agent)  # never raises: a missing title is not a failure
        await _git_step(git, "before_run", agent)  # the owner's edits come down first (M4)
        inp = HarnessInput(
            agent=agent,
            request_id=task.request_id,
            chat_id=task.chat_id,
            thread_id=task.thread_id,
            reply_to_message_id=task.reply_to_message_id,
            author=task.author,
            text=task.text,
            context=task.context,
            attachments=[a if isinstance(a, dict) else vars(a) for a in task.attachments],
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
            inbox=inbox,
            outbox=outbox,
            notes=[*(extra_notes or []), *memory_notes(git, agent)],
        )
        try:
            inp.files = await fetch_inbox(client, inp, inbox, max_files=settings.max_inbox_files)
        except Exception:  # noqa: BLE001 — the files are a courtesy, the reply is not
            log.exception("agent=%s exec=%s inbox failed", task.agent, task.exec_id[:8])
        (run_dir / "task.md").write_text(format_task(inp), encoding="utf-8")
        sent_messages = sent_files = 0
        session_id = ""
        try:
            out = await asyncio.wait_for(harness.run(inp), timeout=settings.run_timeout)
            sent_messages, sent_files = out.sent_messages, out.sent_files
            session_id = out.session_id
            reply = (out.text or "").strip()
            if not reply:
                if not sent_messages and not sent_files and not _outbox_files(outbox):
                    raise RuntimeError("harness returned an empty reply")
                parts = []  # the agent already answered through a tool or the outbox
            elif sent_messages and _is_short_final(reply, settings.short_final_chars):
                parts = []  # a short final after a sent message would only repeat it
            else:
                parts = render_parts(reply, settings.max_text_chars)
        except TimeoutError:
            parts = _error_parts(agent.error_reply, settings.max_text_chars)
            status, error = "error", f"timeout after {settings.run_timeout:.0f}s"
        except HarnessLimit as e:
            parts = _error_parts(agent.error_reply, settings.max_text_chars)
            status, error = "limit", f"limit: {e}"[:500]
        except Exception as e:  # noqa: BLE001
            log.exception("agent=%s exec=%s harness failed", task.agent, task.exec_id[:8])
            parts = _error_parts(agent.error_reply, settings.max_text_chars)
            status, error = "error", f"{type(e).__name__}: {e}"[:500]
        if session_id:
            store.set_run_session(task.exec_id, session_id)
    except Exception as e:  # noqa: BLE001 — preparation failed: the chat still gets an answer
        log.exception("agent=%s exec=%s run preparation failed", task.agent, task.exec_id[:8])
        parts = _error_parts(agent.error_reply, settings.max_text_chars)
        status, error = "error", f"{type(e).__name__}: {e}"[:500]
        sent_messages = sent_files = 0

    # The reply anchor goes with the first message of the run, whoever sent it.
    reply_to = task.reply_to_message_id if not (sent_messages or sent_files) else None
    results = await publish_parts(client, store, target, parts, reply_to_message_id=reply_to)
    if "failed" not in results:  # files follow the text, in name order
        for path in _outbox_files(outbox):
            data = path.read_bytes()
            if len(data) > MAX_FILE_BYTES:
                log.warning("agent=%s %s is too large to send", task.agent, path.name)
                continue
            results.append(
                await publish_file(
                    client,
                    store,
                    target,
                    name=path.name,
                    data=data,
                    kind=file_kind(path.name),
                    caption=path.name,
                    content_type=guess_mime(path.name),
                )
            )
    if "failed" in results:
        status = "publish_failed"
    elif status == "posted" and results and all(r == "duplicate" for r in results):
        status = "duplicate"
    elif status == "posted" and not results and not (sent_messages or sent_files):
        # nothing reached the chat (e.g. only an oversized file was left): the guarantee holds
        parts = _error_parts(agent.error_reply, settings.max_text_chars)
        results = await publish_parts(client, store, target, parts, reply_to_message_id=reply_to)
        status, error = "error", "nothing was published"
        if "failed" in results:
            status = "publish_failed"
    store.finish_run(task.exec_id, status=status, error=error)
    log.info(
        "agent=%s exec=%s request=%s -> %s (%s)",
        task.agent,
        task.exec_id[:8],
        task.request_id,
        status,
        ",".join(results) or "nothing",
    )
    await _git_step(git, "after_run", agent, task.request_id)  # memory goes up last (M4)
    return status


async def _git_step(git: GitSync | None, method: str, agent: Any, *args: Any) -> None:
    """Git never fails a run: the chat already has its answer by the time memory is committed."""
    if git is None or not git.enabled:
        return
    try:
        await getattr(git, method)(agent, *args)
    except Exception as e:  # noqa: BLE001
        log.error("agent=%s git %s: %r", getattr(agent, "agent_id", "?"), method, e)


def memory_notes(git: GitSync | None, agent: Any) -> list[str]:
    """What the agent should know about its memory before it starts (spec §4.10)."""
    if git is None or not git.enabled:
        return []
    st = git.memory_status(agent)
    if not st["oversized"]:
        return []
    return [
        f"- `MEMORY.md` — {st['lines']} строк при лимите {st['limit']}: "
        "сократи его до лимита в этом прогоне (индекс — короткий, детали — в `memory/`)."
    ]
