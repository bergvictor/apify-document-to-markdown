"""Turn the raw cell grid of a PDF table (pdfplumber) into a clean table with one header row.

pdfplumber reports every drawn cell. Real-world tables often draw extra padding cells and merged header
cells, so the raw grid can be 18 columns wide for a 6-column table, with header text offset from the data
columns. We rebuild the logical columns from the row with the most text cells (usually a data row), assign
every text cell to the column it overlaps most (a merged cell goes to the first column it covers), and
collapse multi-row headers into one header row.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from math import ceil

from .document import TableData

Bbox = tuple[float, float, float, float]


def clean_cell(text: str | None) -> str:
    if not text:
        return ""
    lines = [" ".join(line.split()) for line in str(text).replace("\r", "\n").split("\n")]
    return "\n".join(line for line in lines if line)


def join_fragments(parts: Sequence[str]) -> str:
    """Join stacked header fragments: 'Incomplete/' + 'Terminated' -> 'Incomplete/Terminated'."""
    out = ""
    for part in parts:
        part = " ".join(part.split())
        if not part:
            continue
        if not out:
            out = part
        elif out.endswith("/"):
            out += part
        elif out.endswith("-") and len(out) > 1 and out[-2].isalpha() and part[:1].islower():
            out = out[:-1] + part
        else:
            out += " " + part
    return out


def _overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def _best_column(x0: float, x1: float, anchors: list[tuple[float, float]]) -> int:
    covered = [i for i, (a0, a1) in enumerate(anchors) if a1 > a0 and _overlap(x0, x1, a0, a1) >= 0.6 * (a1 - a0)]
    if covered:
        return covered[0]  # a merged cell belongs to the first column it spans
    overlaps = [_overlap(x0, x1, a0, a1) for a0, a1 in anchors]
    best = max(range(len(anchors)), key=lambda i: overlaps[i])
    if overlaps[best] > 0:
        return best
    center = (x0 + x1) / 2
    return min(range(len(anchors)), key=lambda i: abs((anchors[i][0] + anchors[i][1]) / 2 - center))


def build_table(cells: Sequence[Sequence[tuple[Bbox | None, str | None]]]) -> TableData | None:
    """``cells[row][col] = (bbox, text)`` as reported by pdfplumber (bbox None = covered by a merged cell).

    Returns None when the grid is not a real table (fewer than 2 columns or no data row), so the caller can
    keep its text in the normal text flow.
    """
    per_row: dict[int, list[tuple[float, float, str]]] = defaultdict(list)
    for r, row in enumerate(cells):
        for bbox, text in row:
            if bbox is None:
                continue
            value = clean_cell(text)
            if value:
                per_row[r].append((float(bbox[0]), float(bbox[2]), value))
    if not per_row:
        return None
    anchor_row = max(per_row, key=lambda r: (len(per_row[r]), r))
    anchors = sorted((x0, x1) for x0, x1, _ in per_row[anchor_row])
    n_cols = len(anchors)
    if n_cols < 2:
        return None

    grid: list[list[str]] = []
    for r in sorted(per_row):
        row = [""] * n_cols
        for x0, x1, value in sorted(per_row[r]):
            col = _best_column(x0, x1, anchors)
            row[col] = f"{row[col]}\n{value}" if row[col] else value
        grid.append(row)
    if len(grid) < 2:
        return None

    full = max(2, ceil(n_cols * 0.75))
    first_full = next((i for i, row in enumerate(grid) if sum(1 for c in row if c) >= full), None)
    if first_full is None or first_full == 0:
        header, body = grid[0], grid[1:]
    else:
        block = grid[:first_full]
        header = [join_fragments([r[c] for r in block if r[c]]) for c in range(n_cols)]
        body = grid[first_full:]
    if not body:
        return None
    keep = [c for c in range(n_cols) if header[c] or any(r[c] for r in body)]
    if len(keep) < 2:
        return None
    return TableData(header=[header[c] for c in keep], rows=[[r[c] for c in keep] for r in body])


def table_from_rows(rows: Sequence[Sequence[object]], *, max_rows: int | None = None) -> tuple[TableData | None, int]:
    """Build a table from plain rows (spreadsheets, CSV): first non-empty row is the header.

    Trailing empty columns and empty rows are dropped. Returns (table, rows_dropped_by_max_rows).
    """
    text_rows = [["" if v is None else str(v).strip() for v in row] for row in rows]
    text_rows = [row for row in text_rows if any(row)]
    if not text_rows:
        return None, 0
    width = max(max((i + 1 for i, v in enumerate(row) if v), default=0) for row in text_rows)
    if width == 0:
        return None, 0
    text_rows = [row[:width] + [""] * (width - len(row)) for row in text_rows]
    header, body = text_rows[0], text_rows[1:]
    dropped = 0
    if max_rows is not None and len(body) > max_rows:
        dropped = len(body) - max_rows
        body = body[:max_rows]
    if width == 1 and not body:
        return None, dropped
    return TableData(header=header, rows=body), dropped
