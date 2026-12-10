"""Tests for markdown_to_telegram_html and split_html_message."""

from __future__ import annotations

import pytest


class TestMarkdownToTelegramHTML:
    """Test Markdown -> Telegram HTML conversion."""

    def test_plain_text_is_html_escaped(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        result = markdown_to_telegram_html("Hello <world> & 'friends'")
        assert "&lt;world&gt;" in result
        assert "&amp;" in result

    def test_bold_text(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        result = markdown_to_telegram_html("This is **bold** text")
        assert "<b>bold</b>" in result

    def test_italic_text(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        result = markdown_to_telegram_html("This is *italic* text")
        assert "<i>italic</i>" in result

    def test_strikethrough_text(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        result = markdown_to_telegram_html("This is ~~deleted~~ text")
        assert "<s>deleted</s>" in result

    def test_inline_code(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        result = markdown_to_telegram_html("Use `print()` here")
        assert "<code>print()</code>" in result

    def test_inline_code_html_escaped(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        result = markdown_to_telegram_html("Use `a < b` here")
        assert "<code>a &lt; b</code>" in result

    def test_fenced_code_block_no_lang(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        md = "```\nprint('hello')\n```"
        result = markdown_to_telegram_html(md)
        assert "<pre>" in result
        assert "print(&#x27;hello&#x27;)" in result

    def test_fenced_code_block_with_lang(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        md = "```python\nx = 1\n```"
        result = markdown_to_telegram_html(md)
        assert '<code class="language-python">' in result

    def test_code_block_content_not_double_escaped(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        md = "```\na < b && c > d\n```"
        result = markdown_to_telegram_html(md)
        # Should be escaped once, not double-escaped
        assert "a &lt; b &amp;&amp; c &gt; d" in result
        assert "&amp;lt;" not in result

    def test_heading_becomes_bold(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        result = markdown_to_telegram_html("# Title\n\nBody")
        assert "<b>Title</b>" in result

    def test_h2_heading(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        result = markdown_to_telegram_html("## Subtitle")
        assert "<b>Subtitle</b>" in result

    def test_link(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        result = markdown_to_telegram_html("[Click](https://example.com)")
        assert '<a href="https://example.com">Click</a>' in result

    def test_blockquote(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        result = markdown_to_telegram_html("> quoted text")
        assert "<blockquote>quoted text</blockquote>" in result

    def test_consecutive_blockquote_lines_grouped(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        result = markdown_to_telegram_html("> line1\n> line2")
        assert "<blockquote>line1\nline2</blockquote>" in result

    def test_horizontal_rule(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        result = markdown_to_telegram_html("above\n---\nbelow")
        assert "\u2014\u2014\u2014" in result  # em-dash triple

    def test_list_bullet(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        result = markdown_to_telegram_html("- item one\n- item two")
        assert "\u2022 item one" in result
        assert "\u2022 item two" in result

    def test_table_rendered_as_pre(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        md = "| A | B |\n|---|---|\n| 1 | 2 |"
        result = markdown_to_telegram_html(md)
        assert "<pre>" in result

    def test_nested_bold_inside_heading(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        result = markdown_to_telegram_html("# **Title**")
        # Bold markers should be converted
        assert "<b>" in result

    def test_empty_string(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        result = markdown_to_telegram_html("")
        assert result == ""

    def test_mixed_formatting(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        md = "**bold** and *italic* and `code`"
        result = markdown_to_telegram_html(md)
        assert "<b>bold</b>" in result
        assert "<i>italic</i>" in result
        assert "<code>code</code>" in result

    def test_button_syntax_stripped_from_output(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        md = "Pick one:\n\n[button:Yes] [button:No]"
        result = markdown_to_telegram_html(md)
        assert "[button:" not in result
        assert "Pick one:" in result

    def test_multiple_button_lines_stripped(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        md = "Text\n\n[button:A]\n[button:B]\n[button:C]"
        result = markdown_to_telegram_html(md)
        assert "[button:" not in result
        assert "Text" in result

    def test_button_in_code_block_preserved(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        md = "```\n[button:NotReal]\n```\n\n[button:Real]"
        result = markdown_to_telegram_html(md)
        # The code block content should still have the button syntax (escaped)
        assert "[button:NotReal]" in result or "button:NotReal" in result
        # The real button outside code should be stripped
        assert "[button:Real]" not in result

    def test_button_in_inline_code_preserved(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        md = "Use `[button:syntax]` for buttons\n[button:Actual]"
        result = markdown_to_telegram_html(md)
        assert "button:syntax" in result
        assert "[button:Actual]" not in result

    def test_button_stripping_before_html_escape(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        md = "Choose <option>:\n\n[button:Go]"
        result = markdown_to_telegram_html(md)
        assert "[button:" not in result
        assert "&lt;option&gt;" in result

    def test_surrounding_text_intact_after_button_strip(self) -> None:
        from ductor_bot.messenger.telegram.formatting import markdown_to_telegram_html

        md = "Before text.\n\n[button:Click]\n\nAfter text."
        result = markdown_to_telegram_html(md)
        assert "Before text." in result
        assert "After text." in result
        assert "[button:" not in result


class TestSplitHTMLMessage:
    """Test message splitting for Telegram's 4096 char limit."""

    def test_short_message_returns_single_chunk(self) -> None:
        from ductor_bot.messenger.telegram.formatting import split_html_message

        result = split_html_message("Hello world")
        assert result == ["Hello world"]

    def test_split_on_paragraph_boundary(self) -> None:
        from ductor_bot.messenger.telegram.formatting import split_html_message

        part1 = "A" * 3000
        part2 = "B" * 3000
        text = f"{part1}\n\n{part2}"
        result = split_html_message(text, max_len=4096)
        assert len(result) >= 2

    def test_split_on_newline_when_no_paragraph(self) -> None:
        from ductor_bot.messenger.telegram.formatting import split_html_message

        lines = [f"Line {i}" for i in range(1000)]
        text = "\n".join(lines)
        result = split_html_message(text, max_len=4096)
        assert len(result) >= 2
        for chunk in result:
            assert len(chunk) <= 4096

    def test_hard_split_on_enormous_line(self) -> None:
        from ductor_bot.messenger.telegram.formatting import split_html_message

        text = "X" * 10000
        result = split_html_message(text, max_len=4096)
        assert len(result) >= 3
        for chunk in result:
            assert len(chunk) <= 4096

    def test_empty_string(self) -> None:
        from ductor_bot.messenger.telegram.formatting import split_html_message

        assert split_html_message("") == [""]

    def test_exact_limit(self) -> None:
        from ductor_bot.messenger.telegram.formatting import split_html_message

        text = "X" * 4096
        result = split_html_message(text, max_len=4096)
        assert result == [text]

    def test_custom_max_len(self) -> None:
        from ductor_bot.messenger.telegram.formatting import split_html_message

        text = "A" * 50
        result = split_html_message(text, max_len=20)
        assert len(result) >= 3
        for chunk in result:
            assert len(chunk) <= 20


class TestOrderedHTMLChunks:
    @pytest.mark.parametrize("style", ["list", "code", "table", "quote", "bold"])
    def test_long_markdown_paragraph_stays_in_order(self, style: str) -> None:
        import re

        from ductor_bot.messenger.telegram.formatting import (
            markdown_to_telegram_html,
            split_html_message,
        )

        rows = [f"row-{i:03d} " + "x" * 60 for i in range(80)]
        body = "\n".join(rows)
        if style == "list":
            body = "\n".join("- " + row for row in rows)
        elif style == "code":
            body = f"```python\n{body}\n```"
        elif style == "table":
            body = "| Name | Value |\n| --- | --- |\n" + "\n".join(
                f"| {row} | value |" for row in rows
            )
        elif style == "quote":
            body = "\n".join("> " + row for row in rows)
        elif style == "bold":
            body = f"**{body}**"
        rendered = markdown_to_telegram_html(f"INTRO\n\n{body}\n\n**TAIL**")
        chunks = split_html_message(rendered)
        assert chunks[0] == "INTRO"
        assert chunks[-1] == "<b>TAIL</b>"
        assert all(len(chunk) <= 4096 for chunk in chunks)
        assert re.sub(r"<[^>]+>|\n", "", "".join(chunks)) == re.sub(r"<[^>]+>|\n", "", rendered)

    @pytest.mark.parametrize("position", [0, 1, 2])
    def test_oversized_paragraph_position(self, position: int) -> None:
        from ductor_bot.messenger.telegram.formatting import split_html_message

        parts = ["FIRST", "LAST"]
        parts.insert(position, "\n".join(f"{i:03d}" + "X" * 80 for i in range(80)))
        text = "\n\n".join(parts)
        chunks = split_html_message(text)
        assert all(len(chunk) <= 4096 for chunk in chunks)
        assert "".join(chunks).replace("\n", "") == text.replace("\n", "")

    def test_oversized_line_stays_between_other_lines(self) -> None:
        from ductor_bot.messenger.telegram.formatting import split_html_message

        big = "X" * 9000
        chunks = split_html_message(f"FIRST\n{big}\nLAST")
        assert chunks[0] == "FIRST"
        assert chunks[-1] == "LAST"
        assert "".join(chunks[1:-1]) == big
        assert all(len(chunk) <= 4096 for chunk in chunks)

    @pytest.mark.parametrize(
        ("opening", "closing"),
        [
            ('<pre><code class="language-python">', "</code></pre>"),
            ('<a href="https://example.com?a=1&amp;b=2">', "</a>"),
            ("<blockquote><b><i><s><u>", "</u></s></i></b></blockquote>"),
        ],
    )
    @pytest.mark.parametrize("paragraphs", [False, True])
    def test_independent_balanced_chunks(
        self, opening: str, closing: str, paragraphs: bool
    ) -> None:
        from xml.etree import ElementTree as ET

        from ductor_bot.messenger.telegram.formatting import split_html_message

        body = "X" * (4096 - len(opening)) + "\n\n" + "Y" * 10 if paragraphs else "X" * 9000
        chunks = split_html_message(opening + body + closing)
        assert all(len(chunk) <= 4096 for chunk in chunks)
        assert all(chunk.startswith(opening) and chunk.endswith(closing) for chunk in chunks)
        assert "".join(
            chunk.removeprefix(opening).removesuffix(closing) for chunk in chunks
        ).replace("\n", "") == body.replace("\n", "")
        for chunk in chunks:
            ET.fromstring(f"<root>{chunk}</root>")  # noqa: S314 - fixed test input

    @pytest.mark.parametrize(
        "token",
        [
            "&amp;",
            '<a href="https://example.com">end</a>',
            '<a href="https://example.com/\n\npath">end</a>',
        ],
    )
    def test_entity_and_tag_tokens_stay_intact(self, token: str) -> None:
        from ductor_bot.messenger.telegram.formatting import split_html_message

        text = "X" * 4094 + token + "Y" * 4090
        chunks = split_html_message(text)
        assert "".join(chunks) == text
        assert any(token in chunk for chunk in chunks)
        assert all(len(chunk) <= 4096 for chunk in chunks)

    @pytest.mark.parametrize(
        ("text", "limit"),
        [
            ('<a href="' + "X" * 5000 + '">label</a>', 4096),
            ("<b>" * 10 + "X" * 80 + "</b>" * 10, 50),
        ],
    )
    def test_tag_wrappers_that_exceed_limit_make_progress(self, text: str, limit: int) -> None:
        import re

        from ductor_bot.messenger.telegram.formatting import split_html_message

        chunks = split_html_message(text, max_len=limit)
        assert "".join(chunks) == re.sub(r"<[^>]+>", "", text)
        assert all(len(chunk) <= limit for chunk in chunks)

    def test_malformed_markup_is_not_repaired(self) -> None:
        from ductor_bot.messenger.telegram.formatting import split_html_message

        text = "<b>" + "X" * 5000
        chunks = split_html_message(text)
        assert "".join(chunks) == "X" * 5000
        assert all(len(chunk) <= 4096 for chunk in chunks)

    @pytest.mark.parametrize("size", [0, 1, 4095, 4096])
    def test_short_messages_are_unchanged(self, size: int) -> None:
        from ductor_bot.messenger.telegram.formatting import split_html_message

        text = "X" * size
        assert split_html_message(text) == [text]

    def test_normal_paragraph_grouping_is_unchanged(self) -> None:
        from ductor_bot.messenger.telegram.formatting import split_html_message

        first = "<b>" + "A" * 2493 + "</b>"
        second = "B" * 1400
        third = "C" * 1000
        assert split_html_message(f"{first}\n\n{second}\n\n{third}") == [
            first + "\n\n" + second,
            third,
        ]

    def test_plain_split_keeps_literal_tags(self) -> None:
        from ductor_bot.messenger.telegram.formatting import split_html_message

        text = "<b>" + "X" * 5000 + "</b>"
        chunks = split_html_message(text, html=False)
        assert "".join(chunks) == text
        assert all(len(chunk) <= 4096 for chunk in chunks)


@pytest.mark.parametrize(
    ("body", "visible_body"),
    [
        ("```\n" + "X" * 4091 + "\n```", "X" * 4091),
        ("**outer *inner** after*\n" + "X" * 5000, "outer inner after" + "X" * 5000),
        ("[link](https://example.com/" + "X" * 5000 + ")", "link"),
    ],
    ids=["code-boundary", "malformed-overlap", "oversized-link"],
)
def test_boundary_fallback_preserves_visible_content_and_tail(body: str, visible_body: str) -> None:
    from xml.etree import ElementTree as ET

    from ductor_bot.messenger.telegram.formatting import (
        markdown_to_telegram_html,
        split_html_message,
    )

    text = f"INTRO\n\n{body}\n\n**TAIL**"
    chunks = split_html_message(markdown_to_telegram_html(text))
    visible = [
        "".join(ET.fromstring(f"<root>{chunk}</root>").itertext())  # noqa: S314
        for chunk in chunks
    ]
    assert all(visible)
    assert "".join(visible).replace("\n", "") == "INTRO" + visible_body + "TAIL"
    assert chunks[-1] == "<b>TAIL</b>"
    assert all(len(chunk) <= 4096 for chunk in chunks)


def test_long_code_block_does_not_create_short_intermediate_chunks() -> None:
    from xml.etree import ElementTree as ET

    from ductor_bot.messenger.telegram.formatting import (
        markdown_to_telegram_html,
        split_html_message,
    )

    body = "\n".join(f"result_{i} = calculate_value({i})" for i in range(700)) + "\n"
    rendered = markdown_to_telegram_html(f"```python\n{body}```")
    assert len(rendered) == 23628
    chunks = split_html_message(rendered)
    assert len(chunks) == 6
    assert all(len(chunk) >= 300 for chunk in chunks[:-1])
    assert all(len(chunk) <= 4096 for chunk in chunks)
    visible = [
        "".join(ET.fromstring(f"<root>{chunk}</root>").itertext())  # noqa: S314
        for chunk in chunks
    ]
    assert "".join(visible) == body


def test_code_block_boundary_preserves_whitespace_without_blank_chunk() -> None:
    from xml.etree import ElementTree as ET

    from ductor_bot.messenger.telegram.formatting import split_html_message

    body = '{"a": 1}\n\n\n' + "x" * 4060 + "\nend"
    rendered = f'<pre><code class="language-json">{body}</code></pre>'
    chunks = split_html_message(rendered)
    visible = [
        "".join(ET.fromstring(f"<root>{chunk}</root>").itertext())  # noqa: S314
        for chunk in chunks
    ]
    assert all(part.strip() for part in visible)
    assert "".join(visible) == body
    assert all(len(chunk) <= 4096 for chunk in chunks)
