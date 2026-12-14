"""RAG chunking: pack document blocks into chunks of about ``chunk_size`` tokens with ``overlap`` tokens.

Token counts are an estimate (no tokenizer dependency): about 4 characters per token for alphabetic
scripts and 1 token per Chinese/Japanese/Korean character - the usual rule of thumb for OpenAI-style
tokenizers. Expect roughly +-15% against a real tokenizer for prose, more for tables and numbers.

Chunks follow the document structure: blocks are never split unless one block alone is larger than a
chunk (then by sentences, then words); long tables are split by rows with the header row repeated; a
heading never ends a chunk; every chunk knows its page span and the section (heading path) it starts in.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

from .document import Block, render_block_markdown, render_block_text

_CJK = re.compile(r"[぀-ヿ㐀-䶿一-鿿가-힯豈-﫿ｦ-ﾟ]")
_SENTENCE_END = re.compile(r"(?<=[.!?…])[\"'”’)\]]*\s+(?=[\"'“‘(\[]?[A-ZÀ-ÖØ-ÞĀ-Ž0-9])")


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = len(_CJK.findall(text))
    return max(1, math.ceil((len(text) - cjk) / 4 + cjk))


@dataclass
class Unit:
    text: str
    page: int
    tokens: int
    joiner: str  # separator before this unit when it follows another unit in the same chunk
    heading: bool = False
    section: str | None = None
    overlap: bool = False


@dataclass
class Chunk:
    index: int
    text: str
    tokens: int
    page_start: int
    page_end: int
    section: str | None

    def as_dict(self) -> dict:
        return {
            "index": self.index,
            "text": self.text,
            "tokens": self.tokens,
            "pageStart": self.page_start,
            "pageEnd": self.page_end,
            "section": self.section,
        }


def _split_words(text: str, max_tokens: int) -> list[str]:
    words = text.split(" ")
    pieces: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}" if current else word
        if current and estimate_tokens(candidate) > max_tokens:
            pieces.append(current)
            current = word
        else:
            current = candidate
        # A single "word" longer than a chunk (e.g. a base64 blob or CJK text without spaces): hard split.
        while estimate_tokens(current) > max_tokens:
            cut = max(1, max_tokens * 4)
            if _CJK.search(current):
                cut = max(1, max_tokens)
            pieces.append(current[:cut])
            current = current[cut:]
    if current:
        pieces.append(current)
    return pieces


def _split_text(text: str, max_tokens: int) -> list[tuple[str, str]]:
    """Split an over-long paragraph into (joiner, piece) parts of at most ``max_tokens`` each.

    Pieces are whole sentences where possible (then words). The joiner restores the original separator:
    a line break between lines of the paragraph, a space between pieces of one line.
    """
    parts: list[tuple[str, str]] = []
    for line_index, line in enumerate(text.split("\n")):
        pieces: list[str] = []
        current = ""
        for sentence in [s for s in _SENTENCE_END.split(line) if s.strip()] or [line]:
            if estimate_tokens(sentence) > max_tokens:
                if current:
                    pieces.append(current)
                    current = ""
                pieces.extend(_split_words(sentence, max_tokens))
                continue
            candidate = f"{current} {sentence}" if current else sentence
            if current and estimate_tokens(candidate) > max_tokens:
                pieces.append(current)
                current = sentence
            else:
                current = candidate
        if current:
            pieces.append(current)
        for piece_index, piece in enumerate(pieces):
            parts.append(("\n" if line_index and piece_index == 0 else " ", piece))
    return parts


def build_units(page_blocks: list[tuple[int, Block]], *, markdown: bool, chunk_size: int) -> list[Unit]:
    render = render_block_markdown if markdown else render_block_text
    units: list[Unit] = []
    path: list[tuple[int, str]] = []
    for page, block in page_blocks:
        if block.kind == "heading":
            level = block.level or 1
            path = [(lvl, txt) for lvl, txt in path if lvl < level]
            path.append((level, " ".join(block.text.split())))
        section = " > ".join(txt for _, txt in path) or None
        text = render(block).strip()
        if not text:
            continue
        tokens = estimate_tokens(text)
        if tokens <= chunk_size:
            units.append(Unit(text, page, tokens, "\n\n", heading=block.kind == "heading", section=section))
            continue
        if block.kind == "table" and block.table is not None:
            table = block.table
            if markdown:
                header = table.header_markdown()
                rows = [table.row_markdown(r) for r in table.rows]
            else:
                lines = table.to_text().split("\n")
                header, rows = lines[0], lines[1:]
            header_tokens = estimate_tokens(header)
            current: list[str] = []
            for row in rows:
                candidate = "\n".join([header, *current, row])
                if current and estimate_tokens(candidate) > chunk_size:
                    body = "\n".join([header, *current])
                    units.append(Unit(body, page, estimate_tokens(body), "\n\n", section=section))
                    current = []
                if header_tokens + estimate_tokens(row) > chunk_size:
                    for piece in _split_words(row, max(1, chunk_size - header_tokens)):
                        body = f"{header}\n{piece}"
                        units.append(Unit(body, page, estimate_tokens(body), "\n\n", section=section))
                    continue
                current.append(row)
            if current:
                body = "\n".join([header, *current])
                units.append(Unit(body, page, estimate_tokens(body), "\n\n", section=section))
            continue
        for index, (joiner, piece) in enumerate(_split_text(text, chunk_size)):
            units.append(Unit(piece, page, estimate_tokens(piece), "\n\n" if index == 0 else joiner, section=section))
    return units


def _tail(units: list[Unit], overlap: int) -> list[Unit]:
    """The last ~``overlap`` tokens of a chunk, to repeat at the start of the next one."""
    if overlap <= 0:
        return []
    picked: list[Unit] = []
    total = 0
    for unit in reversed(units):
        if unit.heading:
            break
        if total + unit.tokens <= overlap:
            picked.insert(0, Unit(unit.text, unit.page, unit.tokens, unit.joiner, section=unit.section, overlap=True))
            total += unit.tokens
            continue
        if not picked:
            # Take the end of a long unit: whole words, about ``overlap`` tokens.
            words = unit.text.split(" ")
            kept: list[str] = []
            for word in reversed(words):
                if estimate_tokens(" ".join([word, *kept])) > overlap:
                    break
                kept.insert(0, word)
            if kept and len(kept) < len(words):
                text = " ".join(kept)
                picked.insert(0, Unit(text, unit.page, estimate_tokens(text), unit.joiner, section=unit.section, overlap=True))
        break
    return picked


def _emit(units: list[Unit], index: int) -> Chunk:
    text = ""
    for unit in units:
        text = unit.text if not text else text + unit.joiner + unit.text
    first_new = next((u for u in units if not u.overlap), units[0])
    return Chunk(
        index=index,
        text=text,
        tokens=estimate_tokens(text),
        page_start=min(u.page for u in units),
        page_end=max(u.page for u in units),
        section=first_new.section,
    )


def chunk_blocks(page_blocks: list[tuple[int, Block]], *, chunk_size: int, overlap: int, markdown: bool = True) -> list[Chunk]:
    if chunk_size <= 0:
        return []
    overlap = max(0, min(overlap, chunk_size // 2))
    units = build_units(page_blocks, markdown=markdown, chunk_size=chunk_size)
    chunks: list[Chunk] = []
    current: list[Unit] = []
    tokens = 0
    for unit in units:
        if current and tokens + unit.tokens > chunk_size:
            carry: list[Unit] = []
            while current and current[-1].heading:
                carry.insert(0, current.pop())  # never end a chunk with a heading
            new_content = [u for u in current if not u.overlap]
            if new_content:
                chunks.append(_emit(current, len(chunks)))
                # A chunk that starts a new section starts clean; otherwise repeat the end of the previous one.
                current = [] if (carry or unit.heading) else _tail(current, overlap)
            else:
                current = []
            current += carry
            tokens = sum(u.tokens for u in current)
            if current and tokens + unit.tokens > chunk_size:
                current = [u for u in current if not u.overlap]  # drop the overlap rather than overflow
                tokens = sum(u.tokens for u in current)
        current.append(unit)
        tokens += unit.tokens
    if current and any(not u.overlap for u in current):
        chunks.append(_emit(current, len(chunks)))
    return chunks
