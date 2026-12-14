"""Format-independent document model: pages of blocks, rendered to Markdown or plain text.

Every extractor (PDF, OCR, Office, HTML, text) produces ``PageContent`` objects. Markdown, plain text,
per-page text, the tables list and the RAG chunks are all rendered from the same blocks, so they agree.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field

BLOCK_KINDS = ("heading", "paragraph", "list_item", "table", "code", "quote")
_WS = re.compile(r"[ \t ]+")


def clean_inline(text: str) -> str:
    """Collapse runs of spaces/tabs inside a line and strip each line (line breaks are kept)."""
    lines = [_WS.sub(" ", line).strip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return "\n".join(line for line in lines if line)


def one_line(text: str) -> str:
    return " ".join(text.split())


@dataclass
class TableData:
    """A table with one header row. Cells are plain text; a cell may contain line breaks."""

    header: list[str]
    rows: list[list[str]]

    @property
    def n_cols(self) -> int:
        return len(self.header)

    @property
    def n_rows(self) -> int:
        return len(self.rows)

    def _all_rows(self) -> list[list[str]]:
        width = self.n_cols
        out = [list(self.header)]
        for row in self.rows:
            padded = list(row[:width]) + [""] * max(0, width - len(row))
            out.append(padded)
        return out

    def to_markdown(self) -> str:
        def cell(value: str) -> str:
            return one_line(value).replace("|", "\\|")

        rows = self._all_rows()
        lines = ["| " + " | ".join(cell(c) for c in rows[0]) + " |", "| " + " | ".join("---" for _ in rows[0]) + " |"]
        lines += ["| " + " | ".join(cell(c) for c in row) + " |" for row in rows[1:]]
        return "\n".join(lines)

    def to_csv(self) -> str:
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerows(self._all_rows())
        return buffer.getvalue().rstrip("\n")

    def to_text(self) -> str:
        return "\n".join("\t".join(one_line(c) for c in row) for row in self._all_rows())

    def row_markdown(self, row: list[str]) -> str:
        """One data row as a Markdown table row (used when chunking long tables)."""
        width = self.n_cols
        padded = list(row[:width]) + [""] * max(0, width - len(row))
        return "| " + " | ".join(one_line(c).replace("|", "\\|") for c in padded) + " |"

    def header_markdown(self) -> str:
        return "\n".join(self.to_markdown().split("\n")[:2])


@dataclass
class Block:
    kind: str
    text: str = ""
    level: int = 0  # heading level (1-6) or list nesting depth (0-3)
    marker: str = "-"  # list marker: "-" or "1." style
    table: TableData | None = None
    # Vertical position on the page as a fraction of its height (PDF text layer only), used to spot running
    # headers/footers and page numbers.
    top: float | None = None
    bottom: float | None = None


@dataclass
class PageContent:
    number: int
    blocks: list[Block] = field(default_factory=list)
    ocr: bool = False
    ocr_confidence: float | None = None


def render_block_markdown(block: Block) -> str:
    if block.kind == "heading":
        return "#" * min(6, max(1, block.level or 1)) + " " + one_line(block.text)
    if block.kind == "list_item":
        indent = "  " * max(0, block.level)
        lines = block.text.split("\n")
        rest = "".join("\n" + indent + "  " + line for line in lines[1:])
        return f"{indent}{block.marker} {lines[0]}{rest}"
    if block.kind == "table" and block.table is not None:
        return block.table.to_markdown()
    if block.kind == "code":
        return "```\n" + block.text + "\n```"
    if block.kind == "quote":
        return "\n".join("> " + line for line in block.text.split("\n"))
    return block.text


def render_block_text(block: Block) -> str:
    if block.kind == "list_item":
        indent = "  " * max(0, block.level)
        lines = block.text.split("\n")
        rest = "".join("\n" + indent + "  " + line for line in lines[1:])
        return f"{indent}{block.marker} {lines[0]}{rest}"
    if block.kind == "table" and block.table is not None:
        return block.table.to_text()
    if block.kind == "heading":
        return one_line(block.text)
    return block.text


def _join(blocks: list[Block], render) -> str:
    parts: list[str] = []
    previous: Block | None = None
    for block in blocks:
        rendered = render(block)
        if not rendered.strip():
            continue
        if parts:
            tight = previous is not None and previous.kind == "list_item" and block.kind == "list_item"
            parts.append("\n" if tight else "\n\n")
        parts.append(rendered)
        previous = block
    return "".join(parts)


def render_markdown(blocks: list[Block]) -> str:
    return _join(blocks, render_block_markdown)


def render_text(blocks: list[Block]) -> str:
    return _join(blocks, render_block_text)


# -- Markdown parsing (for converters that produce Markdown: DOCX, PPTX, HTML, .md files) ------------------

_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_LIST = re.compile(r"^(\s*)([-*+]|\d{1,3}[.)])\s+(.*)$")
_RULE = re.compile(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$")
_TABLE_SEPARATOR_CELL = re.compile(r"^:?-{1,}:?$")
_FENCE = re.compile(r"^\s{0,3}(```|~~~)")
_PIPE_SPLIT = re.compile(r"(?<!\\)\|")


def split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|") and not stripped.endswith("\\|"):
        stripped = stripped[:-1]
    return [cell.strip().replace("\\|", "|") for cell in _PIPE_SPLIT.split(stripped)]


def _is_separator_row(cells: list[str]) -> bool:
    return bool(cells) and all(_TABLE_SEPARATOR_CELL.match(c.replace(" ", "")) for c in cells if c) and any(cells)


def parse_markdown_table(lines: list[str]) -> TableData | None:
    """Parse a pipe table (header, separator, rows). Returns None if the lines are not a table."""
    if len(lines) < 2:
        return None
    header = split_table_row(lines[0])
    if not _is_separator_row(split_table_row(lines[1])):
        return None
    rows = [split_table_row(line) for line in lines[2:]]
    width = max([len(header)] + [len(r) for r in rows])
    header = header + [""] * (width - len(header))
    rows = [r + [""] * (width - len(r)) for r in rows]
    # Converters sometimes emit an empty header row and put the real header in the first data row.
    if not any(header) and rows:
        header, rows = rows[0], rows[1:]
    keep = [i for i in range(width) if header[i] or any(r[i] for r in rows)]
    if not keep:
        return None
    return TableData(header=[header[i] for i in keep], rows=[[r[i] for i in keep] for r in rows])


def parse_markdown(markdown: str) -> list[Block]:
    """Split Markdown into blocks. Good enough for converter output; not a full CommonMark parser."""
    text = re.sub(r"<!--.*?-->", "", markdown.replace("\r\n", "\n").replace("\r", "\n"), flags=re.DOTALL)
    lines = text.split("\n")
    blocks: list[Block] = []
    paragraph: list[str] = []

    def flush() -> None:
        if paragraph:
            body = clean_inline("\n".join(paragraph))
            if body:
                blocks.append(Block("paragraph", body))
            paragraph.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            flush()
            i += 1
            continue
        if _FENCE.match(line):
            flush()
            fence = _FENCE.match(line).group(1)  # type: ignore[union-attr]
            code: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith(fence):
                code.append(lines[i])
                i += 1
            i += 1  # closing fence
            if any(c.strip() for c in code):
                blocks.append(Block("code", "\n".join(code).strip("\n")))
            continue
        heading = _HEADING.match(line)
        if heading:
            flush()
            title = heading.group(2).strip()
            if title:
                blocks.append(Block("heading", title, level=len(heading.group(1))))
            i += 1
            continue
        if line.lstrip().startswith("|"):
            table_lines: list[str] = []
            j = i
            while j < len(lines) and lines[j].lstrip().startswith("|"):
                table_lines.append(lines[j])
                j += 1
            table = parse_markdown_table(table_lines)
            if table is not None:
                flush()
                blocks.append(Block("table", table=table))
                i = j
                continue
        if _RULE.match(line):
            flush()
            i += 1
            continue
        item = _LIST.match(line)
        if item:
            flush()
            indent = len(item.group(1).replace("\t", "    "))
            marker = item.group(2)
            marker = "-" if marker in "-*+" else marker[:-1] + "."
            body = [item.group(3).strip()]
            i += 1
            # Continuation lines: indented, not a new item/heading/table.
            while i < len(lines) and lines[i].strip() and lines[i].startswith((" ", "\t")) and not _LIST.match(lines[i]):
                body.append(lines[i].strip())
                i += 1
            blocks.append(Block("list_item", clean_inline(" ".join(body)), level=min(3, indent // 2), marker=marker))
            continue
        if line.lstrip().startswith(">"):
            flush()
            quote: list[str] = []
            while i < len(lines) and lines[i].lstrip().startswith(">"):
                quote.append(lines[i].lstrip()[1:].strip())
                i += 1
            body = clean_inline("\n".join(quote))
            if body:
                blocks.append(Block("quote", body))
            continue
        paragraph.append(line)
        i += 1
    flush()
    return blocks
