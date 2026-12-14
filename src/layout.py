"""Reading order and structure for the text layer of one PDF page.

Input: the page's words (with font size and boldness) and the tables found on it. Output: blocks
(headings, paragraphs, list items, tables) in reading order.

* Reading order uses a recursive XY-cut: a region is split into columns at a clean vertical gutter, or else
  into horizontal bands at its largest blank gaps. A gutter only counts when both sides look like running
  text (several lines, several words per line), so key/value layouts such as invoices ("Invoice no:   123")
  are never torn apart into a labels column and a values column.
* Lines become paragraphs by vertical spacing; hyphenated line breaks are joined; short lines (addresses)
  keep their line breaks.
* Headings come from font size relative to the document's body text, or a short stand-alone bold line.
* Bullets and numbered items become Markdown list items.
"""

from __future__ import annotations

import re
import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from .document import Block, TableData

_BOLD_FONT = re.compile(r"bold|black|heavy|semibold|demibold|demi\b|extrabold|ultrabold|\bbd\b|,b$|-b$", re.IGNORECASE)
_CID = re.compile(r"\(cid:\d+\)")
_LIGATURES = str.maketrans({"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "st", "ﬆ": "st", " ": " ", " ": " ", " ": " "})
_INVISIBLE = re.compile("[­​‌‍⁠﻿]")
BULLETS = set("•●▪■◦‣○◆◇►▶➢➤✓✔∙·*–—-")
_NUMBERED = re.compile(r"^(\d{1,3})[.)]$")
_PRIVATE_USE = re.compile("^[-]$")


def clean_word(text: str) -> str:
    return _INVISIBLE.sub("", _CID.sub("", text).translate(_LIGATURES))


def is_bold_font(fontname: str | None) -> bool:
    if not fontname:
        return False
    name = fontname.split("+", 1)[-1]  # drop subset prefix "ABCDEF+"
    return bool(_BOLD_FONT.search(name))


@dataclass
class Word:
    text: str
    x0: float
    x1: float
    top: float
    bottom: float
    size: float
    bold: bool = False

    @property
    def height(self) -> float:
        return max(0.1, self.bottom - self.top)

    @property
    def char_width(self) -> float:
        return (self.x1 - self.x0) / max(1, len(self.text))


@dataclass
class TableItem:
    table: TableData
    x0: float
    x1: float
    top: float
    bottom: float


@dataclass
class Line:
    words: list[Word] = field(default_factory=list)

    @property
    def x0(self) -> float:
        return min(w.x0 for w in self.words)

    @property
    def x1(self) -> float:
        return max(w.x1 for w in self.words)

    @property
    def top(self) -> float:
        return min(w.top for w in self.words)

    @property
    def bottom(self) -> float:
        return max(w.bottom for w in self.words)

    @property
    def height(self) -> float:
        return max(0.1, self.bottom - self.top)

    @property
    def size(self) -> float:
        weights = [(w.size, len(w.text)) for w in self.words]
        total = sum(n for _, n in weights) or 1
        return sum(s * n for s, n in weights) / total

    @property
    def bold(self) -> bool:
        total = sum(len(w.text) for w in self.words) or 1
        return sum(len(w.text) for w in self.words if w.bold) / total >= 0.6

    @property
    def text(self) -> str:
        out = ""
        previous: Word | None = None
        for word in sorted(self.words, key=lambda w: w.x0):
            if previous is None:
                out = word.text
            else:
                gap = word.x0 - previous.x1
                size = max(previous.size, word.size, 1.0)
                if gap <= 0.08 * size:
                    out += word.text
                elif gap > max(1.2 * size, 4 * previous.char_width):
                    out += "   " + word.text  # wide gap: keep columns of key/value lines apart
                else:
                    out += " " + word.text
            previous = word
        return out


def words_from_plumber(raw_words: Iterable[dict]) -> tuple[list[Word], int]:
    """Convert pdfplumber words (extract_words(return_chars=True)) into Words.

    Returns (upright words, number of rotated words). Rotated words are usually margin stamps.
    """
    words: list[Word] = []
    rotated = 0
    for raw in raw_words:
        text = clean_word(str(raw.get("text", "")))
        if not text.strip():
            continue
        chars = raw.get("chars") or []
        if chars and not chars[0].get("upright", True):
            rotated += 1
            continue
        sizes = [float(c.get("size") or 0) for c in chars if c.get("text", "").strip()]
        size = statistics.median(sizes) if sizes else float(raw.get("bottom", 0) - raw.get("top", 0))
        bold_chars = sum(1 for c in chars if is_bold_font(c.get("fontname")))
        bold = bool(chars) and bold_chars / len(chars) >= 0.6
        words.append(Word(text, float(raw["x0"]), float(raw["x1"]), float(raw["top"]), float(raw["bottom"]), size, bold))
    return words, rotated


# -- reading order -------------------------------------------------------------------------------------

Item = Word | TableItem


def _gaps(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Blank gaps between the union of intervals."""
    gaps: list[tuple[float, float]] = []
    intervals = sorted(intervals)
    end = intervals[0][1]
    for start, stop in intervals[1:]:
        if start > end:
            gaps.append((end, start))
        end = max(end, stop)
    return gaps


def _quick_lines(words: list[Word]) -> list[list[Word]]:
    rows: list[list[Word]] = []
    for word in sorted(words, key=lambda w: (w.top, w.x0)):
        if rows:
            last = rows[-1]
            top = min(w.top for w in last)
            bottom = max(w.bottom for w in last)
            if min(bottom, word.bottom) - max(top, word.top) >= 0.5 * min(word.height, bottom - top):
                last.append(word)
                continue
        rows.append([word])
    return rows


def _looks_like_text_column(items: list[Item]) -> bool:
    words = [i for i in items if isinstance(i, Word)]
    tables = [i for i in items if isinstance(i, TableItem)]
    if tables and len(words) < 6:
        return True  # a table (with maybe a caption) beside a text column
    lines = _quick_lines(words)
    if len(lines) < 3:
        return False
    words_per_line = sum(len(line) for line in lines) / len(lines)
    return words_per_line >= 3.0


def _column_split(items: list[Item], min_gutter: float) -> tuple[list[Item], list[Item]] | None:
    if len(items) < 8:
        return None
    x0 = min(i.x0 for i in items)
    x1 = max(i.x1 for i in items)
    width = x1 - x0
    if width <= 0:
        return None
    gaps = [g for g in _gaps([(i.x0, i.x1) for i in items]) if g[1] - g[0] >= min_gutter]
    for g0, g1 in sorted(gaps, key=lambda g: g[1] - g[0], reverse=True):
        middle = (g0 + g1) / 2
        left = [i for i in items if i.x1 <= middle]
        right = [i for i in items if i.x0 >= middle]
        if not left or not right:
            continue
        left_width = max(i.x1 for i in left) - min(i.x0 for i in left)
        right_width = max(i.x1 for i in right) - min(i.x0 for i in right)
        if min(left_width, right_width) < 0.18 * width:
            continue
        if _looks_like_text_column(left) and _looks_like_text_column(right):
            return left, right
    return None


def _row_split(items: list[Item], min_gap: float) -> list[list[Item]] | None:
    if len(items) < 2:
        return None
    gaps = [g for g in _gaps([(i.top, i.bottom) for i in items]) if g[1] - g[0] >= min_gap]
    if not gaps:
        return None
    largest = max(g[1] - g[0] for g in gaps)
    cuts = sorted((g0 + g1) / 2 for g0, g1 in gaps if g1 - g0 >= 0.8 * largest)
    bands: list[list[Item]] = [[] for _ in range(len(cuts) + 1)]
    for item in items:
        center = (item.top + item.bottom) / 2
        index = sum(1 for cut in cuts if center > cut)
        bands[index].append(item)
    bands = [b for b in bands if b]
    return bands if len(bands) > 1 else None


def reading_order(items: list[Item], *, min_gutter: float, min_row_gap: float, max_items: int = 6000) -> list[list[Item]]:
    """Recursive XY-cut. Returns regions in reading order."""
    if len(items) > max_items:
        return [items]
    out: list[list[Item]] = []
    stack: list[tuple[list[Item], int]] = [(items, 0)]
    while stack:
        region, depth = stack.pop()
        if len(region) <= 1 or depth > 60:
            out.append(region)
            continue
        columns = _column_split(region, min_gutter)
        if columns:
            left, right = columns
            stack.append((right, depth + 1))
            stack.append((left, depth + 1))
            continue
        bands = _row_split(region, min_row_gap)
        if bands:
            for band in reversed(bands):
                stack.append((band, depth + 1))
            continue
        out.append(region)
    return out


# -- lines, paragraphs, headings --------------------------------------------------------------------------


def group_lines(words: Sequence[Word]) -> list[Line]:
    lines: list[Line] = []
    for word in sorted(words, key=lambda w: (w.top, w.x0)):
        target = None
        for line in reversed(lines[-4:]):
            overlap = min(line.bottom, word.bottom) - max(line.top, word.top)
            if overlap >= 0.5 * min(word.height, line.height):
                target = line
                break
        if target is None:
            lines.append(Line([word]))
        else:
            target.words.append(word)
    lines.sort(key=lambda line: (line.top, line.x0))
    return lines


def _bullet(line: Line) -> tuple[str, str] | None:
    """(marker, text) when the line starts a list item."""
    first = sorted(line.words, key=lambda w: w.x0)[0].text
    text = line.text
    head = first[:1]
    if len(first) == 1 and (first in BULLETS or _PRIVATE_USE.match(first)):
        rest = text[len(first):].strip()
        if rest and not (first in "-–—" and not rest[:1].isalnum()):
            return "-", rest
    elif head in "•●▪■◦‣○◆◇►▶➢➤✓✔" and len(first) > 1:
        return "-", text[1:].strip()
    numbered = _NUMBERED.match(first)
    if numbered and len(line.words) > 1:
        return f"{numbered.group(1)}.", text[len(first):].strip()
    return None


def _ends_like_sentence(text: str) -> bool:
    return text.rstrip().endswith((".", ",", ";")) and len(text.split()) > 3


def _heading_level(line: Line, body_size: float, region_width: float) -> int | None:
    text = line.text.strip()
    if not text or not any(ch.isalpha() for ch in text):
        return None
    n_words = len(text.split())
    if n_words > 20 or len(text) > 160 or _ends_like_sentence(text):
        return None
    ratio = line.size / body_size if body_size > 0 else 1.0
    if ratio >= 1.15:
        return 1 if ratio >= 1.6 else 2 if ratio >= 1.3 else 3
    if line.bold and ratio >= 0.9 and n_words <= 10 and not text.endswith((":", ",", ";")):
        if region_width <= 0 or (line.x1 - line.x0) < 0.8 * region_width or n_words <= 6:
            return 3
    return None


@dataclass
class _Para:
    kind: str  # paragraph | list_item
    lines: list[Line]
    marker: str = "-"
    level: int = 0
    text: str = ""


def _join_line_text(current: str, previous: Line, line_text: str, region_x1: float, region_width: float) -> str:
    if current.endswith("-") and len(current) > 1 and current[-2].isalpha() and line_text[:1].islower():
        return current[:-1] + line_text
    full_width = region_width <= 0 or previous.x1 >= region_x1 - 0.2 * region_width
    return current + (" " if full_width else "\n") + line_text


def layout_region(items: list[Item], body_size: float, page_height: float) -> list[Block]:
    words = [i for i in items if isinstance(i, Word)]
    tables = [i for i in items if isinstance(i, TableItem)]
    lines = group_lines(words)
    units: list[Line | TableItem] = sorted([*lines, *tables], key=lambda u: (u.top, u.x0))
    if lines:
        region_x0 = min(line.x0 for line in lines)
        region_x1 = max(line.x1 for line in lines)
    else:
        region_x0 = region_x1 = 0.0
    region_width = region_x1 - region_x0
    heights = [line.height for line in lines] or [body_size]
    typical_height = statistics.median(heights)
    line_gaps = [b.top - a.bottom for a, b in zip(lines, lines[1:]) if 0 <= b.top - a.bottom < 3 * typical_height]
    typical_gap = statistics.median(line_gaps) if line_gaps else 0.2 * typical_height

    blocks: list[Block] = []
    current: _Para | None = None
    previous_line: Line | None = None
    list_left: float | None = None  # x of the leftmost bullet of the current list (for nesting depth)
    height = page_height or 1.0

    def full_width(line: Line) -> bool:
        return region_width <= 0 or line.x1 >= region_x1 - 0.2 * region_width

    def flush() -> None:
        nonlocal current
        if current is not None and current.text.strip():
            top = min(ln.top for ln in current.lines) / height
            bottom = max(ln.bottom for ln in current.lines) / height
            if current.kind == "list_item":
                blocks.append(Block("list_item", current.text.strip(), level=current.level, marker=current.marker, top=top, bottom=bottom))
            else:
                blocks.append(Block("paragraph", current.text.strip(), top=top, bottom=bottom))
        current = None

    for unit in units:
        if isinstance(unit, TableItem):
            flush()
            previous_line = None
            list_left = None
            blocks.append(Block("table", table=unit.table, top=unit.top / height, bottom=unit.bottom / height))
            continue
        line = unit
        text = line.text.strip()
        if not text:
            continue
        gap = line.top - previous_line.bottom if previous_line is not None else None

        level = _heading_level(line, body_size, region_width)
        if level is not None:
            last = blocks[-1] if blocks else None
            if (
                current is None
                and last is not None
                and last.kind == "heading"
                and last.level == level
                and previous_line is not None
                and gap is not None
                and gap < 0.9 * line.height
                and abs(previous_line.size - line.size) < 0.5
            ):
                last.text = f"{last.text} {text}"  # a heading wrapped over two lines
                last.bottom = line.bottom / height
            else:
                flush()
                blocks.append(Block("heading", text, level=level, top=line.top / height, bottom=line.bottom / height))
            previous_line = line
            list_left = None
            continue

        bullet = _bullet(line)
        if bullet is not None:
            flush()
            marker, body = bullet
            if list_left is None or line.x0 < list_left:
                list_left = line.x0
            depth = min(3, int(max(0.0, line.x0 - list_left) // max(8.0, 1.5 * body_size)))
            current = _Para("list_item", [line], marker=marker, level=depth, text=body)
            previous_line = line
            continue

        continues = (
            current is not None
            and previous_line is not None
            and gap is not None
            and gap <= typical_gap + max(2.0, 0.45 * line.height)
            and abs(line.size - previous_line.size) <= 0.15 * max(previous_line.size, 1.0)
        )
        if continues and current is not None and previous_line is not None:
            if current.kind == "list_item":
                first = current.lines[0]
                ordered = sorted(first.words, key=lambda w: w.x0)
                text_start = ordered[1].x0 if len(ordered) > 1 else first.x0
                # Wrapped item text is indented to the item text, or the item filled the whole line.
                continues = line.x0 >= text_start - 2.0 or full_width(previous_line)
            else:
                indent = line.x0 - region_x0
                if indent >= 0.9 * max(line.size, 1.0) and previous_line.x0 - region_x0 < 0.5 * max(line.size, 1.0):
                    continues = False  # a first-line indent starts a new paragraph
        if continues and current is not None and previous_line is not None:
            current.text = _join_line_text(current.text, previous_line, text, region_x1, region_width)
            current.lines.append(line)
        else:
            flush()
            current = _Para("paragraph", [line], text=text)
            list_left = None
        previous_line = line
    flush()
    return blocks


def layout_page(
    words: list[Word],
    tables: list[TableItem],
    *,
    page_width: float,
    page_height: float,
    body_size: float,
) -> list[Block]:
    """Blocks of one page in reading order."""
    table_boxes = [(t.x0 - 1, t.top - 1, t.x1 + 1, t.bottom + 1) for t in tables]

    def in_table(word: Word) -> bool:
        cx = (word.x0 + word.x1) / 2
        cy = (word.top + word.bottom) / 2
        return any(x0 <= cx <= x1 and top <= cy <= bottom for x0, top, x1, bottom in table_boxes)

    flow_words = [w for w in words if not in_table(w)]
    items: list[Item] = [*flow_words, *tables]
    if not items:
        return []
    sizes = [w.height for w in flow_words] or [body_size]
    typical = statistics.median(sizes)
    regions = reading_order(items, min_gutter=max(7.0, 0.7 * body_size), min_row_gap=max(3.0, 0.6 * typical))
    blocks: list[Block] = []
    for region in regions:
        blocks.extend(layout_region(region, body_size, page_height))
    return blocks
