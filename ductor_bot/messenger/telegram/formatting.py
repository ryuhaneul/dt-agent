"""Convert standard Markdown to Telegram-compatible HTML.

Telegram HTML supports: <b>, <i>, <s>, <u>, <code>, <pre>, <a href>,
<blockquote>, <tg-spoiler>.  This module converts Claude's Markdown output
into that subset so messages render properly in Telegram clients.
"""

from __future__ import annotations

import html
import re

from ductor_bot.messenger.telegram.buttons import strip_button_syntax

TELEGRAM_MSG_LIMIT = 4096
"""Maximum characters per Telegram message."""

_SENTINEL = "\x00"


def _placeholder(kind: str, idx: int) -> str:
    return f"{_SENTINEL}{kind}{idx}{_SENTINEL}"


def _parse_table_row(line: str) -> list[str]:
    """Split a Markdown table row into stripped cell values."""
    stripped = line.strip().removeprefix("|").removesuffix("|")
    return [cell.strip() for cell in stripped.split("|")]


def _is_separator_row(line: str) -> bool:
    """Check if a line is a Markdown table separator (e.g. |---|---|)."""
    return bool(re.match(r"^\s*\|?[\s:]*-{2,}[\s:]*(\|[\s:]*-{2,}[\s:]*)*\|?\s*$", line))


def _format_table(lines: list[str]) -> str:
    """Convert parsed Markdown table lines into a column-aligned monospace block."""
    rows: list[list[str]] = []
    for line in lines:
        if _is_separator_row(line):
            continue
        rows.append(_parse_table_row(line))

    if not rows:
        return "\n".join(lines)

    n_cols = max(len(r) for r in rows)
    for row in rows:
        row.extend("" for _ in range(n_cols - len(row)))

    widths = [max(len(row[c]) for row in rows) for c in range(n_cols)]

    out: list[str] = []
    for i, row in enumerate(rows):
        cells = [cell.ljust(widths[c]) for c, cell in enumerate(row)]
        out.append("  ".join(cells))
        if i == 0 and len(rows) > 1:
            out.append("  ".join("\u2500" * w for w in widths))
    return "\n".join(out)


def _convert_blockquotes(text: str) -> str:
    """Wrap consecutive ``> `` lines in ``<blockquote>`` tags."""
    lines = text.split("\n")
    result: list[str] = []
    quote_buf: list[str] = []
    escaped_gt = "&gt; "

    for line in lines:
        if line.startswith(escaped_gt):
            quote_buf.append(line[len(escaped_gt) :])
        else:
            if quote_buf:
                result.append("<blockquote>" + "\n".join(quote_buf) + "</blockquote>")
                quote_buf = []
            result.append(line)
    if quote_buf:
        result.append("<blockquote>" + "\n".join(quote_buf) + "</blockquote>")
    return "\n".join(result)


def _extract_tables(src: str) -> tuple[str, list[str]]:
    """Find consecutive Markdown table rows and replace with placeholders."""
    table_blocks: list[str] = []
    out_lines: list[str] = []
    table_buf: list[str] = []

    def _flush() -> None:
        if len(table_buf) >= 2:
            idx = len(table_blocks)
            table_blocks.append(_format_table(table_buf))
            out_lines.append(_placeholder("TB", idx))
        else:
            out_lines.extend(table_buf)
        table_buf.clear()

    for line in src.split("\n"):
        if "|" in line and re.search(r"\|.*\|", line.strip()):
            table_buf.append(line)
        else:
            if table_buf:
                _flush()
            out_lines.append(line)
    if table_buf:
        _flush()
    return "\n".join(out_lines), table_blocks


def markdown_to_telegram_html(text: str) -> str:
    """Convert Markdown text to Telegram-compatible HTML.

    Handles: code blocks, inline code, bold, italic, strikethrough,
    links, headings, blockquotes, horizontal rules, tables, and list bullets.
    """
    text = strip_button_syntax(text)

    code_blocks: list[tuple[str, str]] = []
    inline_codes: list[str] = []

    def _save_code_block(m: re.Match[str]) -> str:
        lang = m.group(1) or ""
        code = m.group(2)
        idx = len(code_blocks)
        code_blocks.append((lang, code))
        return _placeholder("CB", idx)

    text = re.sub(r"```(\w*)\n(.*?)```", _save_code_block, text, flags=re.DOTALL)
    text, table_blocks = _extract_tables(text)

    def _save_inline_code(m: re.Match[str]) -> str:
        idx = len(inline_codes)
        inline_codes.append(m.group(1))
        return _placeholder("IC", idx)

    text = re.sub(r"`([^`\n]+)`", _save_inline_code, text)
    text = html.escape(text)

    text = re.sub(r"^#{1,6}\s+(.+)$", r"<b>\1</b>", text, flags=re.MULTILINE)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.DOTALL)
    text = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"<i>\1</i>", text)
    text = re.sub(r"(?<!\w)_(?!_)(.+?)(?<!_)_(?!\w)", r"<i>\1</i>", text)
    text = re.sub(r"~~(.+?)~~", r"<s>\1</s>", text)
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', text)
    text = _convert_blockquotes(text)
    text = re.sub(r"^[-*]{3,}$", "\u2014\u2014\u2014", text, flags=re.MULTILINE)
    text = re.sub(r"^- ", "\u2022 ", text, flags=re.MULTILINE)

    for i, code in enumerate(inline_codes):
        text = text.replace(_placeholder("IC", i), f"<code>{html.escape(code)}</code>")

    for i, table_text in enumerate(table_blocks):
        text = text.replace(_placeholder("TB", i), f"<pre>{html.escape(table_text)}</pre>")

    for i, (lang, code) in enumerate(code_blocks):
        escaped = html.escape(code)
        if lang:
            block = f'<pre><code class="language-{html.escape(lang)}">{escaped}</code></pre>'
        else:
            block = f"<pre>{escaped}</pre>"
        text = text.replace(_placeholder("CB", i), block)

    return text


def _accumulate_parts(text: str, separator: str, max_len: int, *, html: bool) -> list[str]:
    """Accumulate parts in order, leaving long single lines for hard splitting."""
    parts: list[str] = []
    start = 0
    pattern = r"</?[a-zA-Z][^>]*>|" + separator if html else separator
    for match in re.finditer(pattern, text):
        if match.group() == separator:
            parts.append(text[start : match.start()])
            start = match.end()
    parts.append(text[start:])

    chunks: list[str] = []
    current = ""

    for part in parts:
        candidate = f"{current}{separator}{part}" if current else part
        if len(candidate) <= max_len:
            current = candidate
            continue
        if current:
            chunks.append(current)
            current = ""
        if len(part) <= max_len:
            current = part
        elif separator == "\n\n":
            chunks.extend(_accumulate_parts(part, "\n", max_len, html=html))
        else:
            chunks.append(part)

    if current:
        chunks.append(current)
    return chunks


def _join_spanning_chunks(text: str, chunks: list[str]) -> list[str]:
    """Keep adjoining raw chunks together while markup spans their boundary."""
    joined: list[str] = []
    depth = 0
    start = end = 0
    for chunk in chunks:
        offset = text.index(chunk, end)
        if not depth:
            start = offset
        end = offset + len(chunk)
        for tag in re.findall(r"</?[a-zA-Z][^>]*>", chunk):
            depth = max(0, depth + (-1 if tag.startswith("</") else 1))
        if not depth:
            joined.append(text[start:end])
    if depth:
        joined.append(text[start:end])
    return joined


def _append_visible_chunk(
    result: list[str], rendered: str, original: str = "", *, max_len: int
) -> None:
    """Skip synthetic markup-only chunks and attach whitespace where possible."""
    visible = re.sub(r"<[^>]+>", "", rendered)
    if rendered == original or visible.strip():
        result.append(rendered)
    elif visible:
        if result and len(result[-1]) + len(rendered) <= max_len:
            result[-1] += rendered
        else:
            # A whitespace run may itself exceed the available message space.
            # Preserve it rather than silently losing source characters.
            result.append(rendered)


def _choose_split(
    current: str,
    piece: str,
    budget: int,
    hard: tuple[int, str, str],
    alternatives: tuple[tuple[int, str, str] | None, tuple[int, str, str] | None],
) -> tuple[int, str, str]:
    """Prefer a line break without leaving either side whitespace-only."""
    for boundary in (alternatives[0], hard, alternatives[1]):
        if boundary is None:
            continue
        index, reopen, close_at_break = boundary
        tail = reopen + current[index:]
        if (
            len(tail) <= budget
            and re.sub(r"<[^>]+>", "", current[:index]).strip()
            and re.sub(r"<[^>]+>", "", tail + piece).strip()
        ):
            return index, tail, close_at_break
    index, reopen, close_at_break = hard
    return index, reopen, close_at_break


def _balance_chunks(chunks: list[str], max_len: int) -> list[str] | None:
    """Split at HTML token boundaries, closing and reopening spanning tags.

    Return None for malformed markup or wrappers that cannot fit the limit.
    """
    result: list[str] = []
    opened: list[tuple[str, str]] = []
    closing = ""
    for chunk in chunks:
        current = "".join(tag for tag, _ in opened)
        last_break: tuple[int, str, str] | None = None
        last_text: tuple[int, str, str] | None = None
        for piece in re.findall(
            r"</?[a-zA-Z][^>]*>|&(?:\w+|#\d+|#x[\da-fA-F]+);|.", chunk, re.DOTALL
        ):
            prefix = "".join(tag for tag, _ in opened)
            previous_closing = closing
            if piece.startswith("</"):
                if not opened or opened[-1][1] != piece:
                    return None
                opened.pop()
                closing = closing[len(piece) :]
            elif piece.startswith("<") and piece.endswith(">"):
                name = piece[1:-1].split()[0]
                end = f"</{name}>"
                opened.append((piece, end))
                closing = end + closing

            if len(current) + len(piece) + len(closing) > max_len:
                if len(prefix) + len(piece) + len(closing) > max_len:
                    return None
                index, tail, close_at_break = _choose_split(
                    current,
                    piece,
                    max_len - len(piece) - len(closing),
                    (len(current), prefix, previous_closing),
                    (last_break, last_text),
                )
                _append_visible_chunk(result, current[:index] + close_at_break, max_len=max_len)
                last_text = (
                    (last_text[0] + len(tail) - len(current), last_text[1], last_text[2])
                    if last_text is not None and last_text[0] >= index
                    else None
                )
                current = tail
                last_break = None
            if piece.strip() and not piece.startswith("<"):
                last_text = (len(current), prefix, closing)
            current += piece
            if piece == "\n":
                last_break = (len(current), prefix, closing)
        _append_visible_chunk(result, current + closing, chunk, max_len=max_len)

    return None if opened else result


def _strip_unbalanceable_tags(chunks: list[str], max_len: int) -> list[str]:
    """Remove tags only from malformed or oversized top-level markup spans."""
    tokenized = [
        re.findall(r"</?[a-zA-Z][^>]*>|&(?:\w+|#\d+|#x[\da-fA-F]+);|.", chunk, re.DOTALL)
        for chunk in chunks
    ]
    opened: list[tuple[str, int]] = []
    span: list[tuple[list[str], int]] = []
    wrapper_len = 0
    invalid = False
    for pieces in tokenized:
        for index, piece in enumerate(pieces):
            if piece.startswith("</"):
                span.append((pieces, index))
                if opened:
                    end, size = opened.pop()
                    wrapper_len -= size
                    invalid |= piece != end
                else:
                    invalid = True
            elif piece.startswith("<") and piece.endswith(">"):
                span.append((pieces, index))
                end = f"</{piece[1:-1].split()[0]}>"
                size = len(piece) + len(end)
                opened.append((end, size))
                wrapper_len += size
                invalid |= wrapper_len > max_len
            else:
                invalid |= wrapper_len + len(piece) > max_len

            if not opened:
                if invalid:
                    for tagged, tag_index in span:
                        tagged[tag_index] = ""
                span.clear()
                invalid = False

    # An unclosed span cannot be balanced without changing its markup.
    for tagged, tag_index in span:
        tagged[tag_index] = ""
    return [chunk for pieces in tokenized if (chunk := "".join(pieces))]


def split_html_message(
    text: str, max_len: int = TELEGRAM_MSG_LIMIT, *, html: bool = True
) -> list[str]:
    """Split a message on paragraph, line, then character boundaries."""
    if len(text) <= max_len:
        return [text]

    chunks = _accumulate_parts(text, "\n\n", max_len, html=html)
    if html:
        chunks = _join_spanning_chunks(text, chunks)
        balanced = _balance_chunks(chunks, max_len)
        if balanced is not None:
            return balanced
        chunks = _strip_unbalanceable_tags(chunks, max_len)
        balanced = _balance_chunks(chunks, max_len)
        if balanced is not None:
            return balanced
    return [
        chunk[offset : offset + max_len]
        for chunk in chunks
        for offset in range(0, len(chunk), max_len)
    ]
