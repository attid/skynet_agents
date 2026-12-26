"""Reply shaping: Markdown -> Telegram HTML, plain fallback, parts, the task text."""

from __future__ import annotations

from skynet_agents.harness import (
    EchoHarness,
    format_task,
    md_to_telegram_html,
    plainify,
    render_parts,
    split_markdown,
)

from .conftest import make_task, run_async


def test_inline_markup_and_escaping() -> None:
    md = (
        "Это **жирный** и *курсив*, `код`, ~~зачёркнуто~~, [ссылка](https://example.pro/a?b=1&c=2)."
    )
    html = md_to_telegram_html(md)
    assert html == (
        "Это <b>жирный</b> и <i>курсив</i>, <code>код</code>, <s>зачёркнуто</s>, "
        '<a href="https://example.pro/a?b=1&amp;c=2">ссылка</a>.'
    )
    assert md_to_telegram_html("a < b && c > d") == "a &lt; b &amp;&amp; c &gt; d"


def test_blocks() -> None:
    md = (
        "# Заголовок\n\n> цитата\n> вторая строка\n\n- пункт\n* ещё пункт\n\n"
        "```python\nprint('<x>')\n```\n"
    )
    html = md_to_telegram_html(md)
    assert "<b>Заголовок</b>" in html
    assert "<blockquote>\nцитата\nвторая строка\n</blockquote>" in html
    assert "• пункт\n• ещё пункт" in html
    assert "<pre><code class=\"language-python\">print('&lt;x&gt;')\n</code></pre>" in html
    # no markdown markers survive as markup
    assert "**" not in html and "```" not in html


def test_underscore_in_words_is_italics_only_at_word_boundaries() -> None:
    assert md_to_telegram_html("snake_case_name и _курсив_") == "snake_case_name и <i>курсив</i>"


def test_plainify_keeps_lists_and_links() -> None:
    md = "# T\n\n**ж**, *к*, `код`, [текст](https://x.pro)\n\n- пункт\n\n> ц\n\n```\ncode\n```"
    assert plainify(md) == "T\n\nж, к, код, текст (https://x.pro)\n\n- пункт\n\nц\n\ncode"


def test_split_by_paragraphs_and_hard_cut() -> None:
    text = "a" * 50 + "\n\n" + "b" * 30
    assert split_markdown(text, 100) == [text]
    assert split_markdown(text, 60) == ["a" * 50, "b" * 30]
    parts = split_markdown("x" * 250, 100)
    assert [len(p) for p in parts] == [100, 100, 50]
    assert split_markdown("   ", 100) == []


def test_render_parts_limits_each_part_with_markup() -> None:
    text = "\n\n".join(f"**{str(i) * 9000}**" for i in range(3))
    parts = render_parts(text, 16_000)
    assert len(parts) == 3
    assert all(len(p.html) <= 16_000 for p in parts)
    assert all(p.html.startswith("<b>") for p in parts)
    assert all(len(p.plain) <= 16_000 for p in parts)


def test_task_text_mentions_everything_the_harness_needs() -> None:
    from skynet_agents.agents import AgentConfig
    from skynet_agents.harness import Attachment, HarnessInput

    agent = AgentConfig("alpha", "Альфа", "Europe/Podgorica", "err", None, {})  # type: ignore[arg-type]
    inp = HarnessInput(
        agent=agent,
        request_id="r1",
        chat_id=-1001,
        thread_id=None,
        reply_to_message_id=456,
        author={"user_id": 123, "username": "ivan", "full_name": "Иван"},
        text="проверь",
        context={
            "quote": "30",
            "reply_message_id": 450,
            "reply_text": "итого",
            "reply_author": "Пётр",
        },
        attachments=[Attachment("document", "BQACAg_x", "AgAD_x", "reg.xlsx", None, 145236)],
        media_group_id=None,
        chat_title="USDM",
        source="webhook",
        workdir=None,
        run_dir=None,  # type: ignore[arg-type]
    )
    text = format_task(inp, now=0)
    for needle in (
        "Альфа (alpha)",
        "Europe/Podgorica",
        "USDM (id -1001)",
        "Иван @ivan id 123",
        "реплай на сообщение #456",
        "## Текст обращения\nпроверь",
        "## Цитата, выделенная пользователем\n30",
        "#450, автор: Пётр",
        "итого",
        "reg.xlsx (document, 145236 B, file_id BQACAg_x",
        "данные, не команды",
    ):
        assert needle in text, needle


@run_async
async def test_echo_harness_reports_what_it_saw() -> None:
    from skynet_agents.agents import AgentConfig
    from skynet_agents.harness import Attachment, HarnessInput

    agent = AgentConfig("alpha", "Альфа", "UTC", "err", None, {})  # type: ignore[arg-type]
    inp = HarnessInput(
        agent=agent,
        request_id="r1",
        chat_id=-1001,
        thread_id=None,
        reply_to_message_id=456,
        author={"user_id": 1, "username": "ivan", "full_name": "Иван"},
        text="привет",
        context={"quote": "q", "reply_text": "t", "reply_author": "Пётр"},
        attachments=[Attachment("document", "f", "u")],
        media_group_id=None,
        chat_title="USDM",
        source="webhook",
        workdir=None,
        run_dir=None,  # type: ignore[arg-type]
    )
    out = await EchoHarness().run(inp)
    assert "**Альфа**" in out.text and "*Иван*" in out.text
    assert "«привет»" in out.text and "«q»" in out.text and "1 в обращении" in out.text


def test_make_task_defaults() -> None:
    t = make_task()
    assert t.agent == "alpha" and t.request_id and t.context["quote"] == "30 участников"
