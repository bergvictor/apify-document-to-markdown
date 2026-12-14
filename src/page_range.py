"""Page selection: ``pageRange`` ("1-5,8,10-") and ``maxPages``."""

from __future__ import annotations

import re

PageRanges = list[tuple[int, int | None]]
_PART = re.compile(r"^(\d+)\s*(?:-\s*(\d*))?$")


class PageRangeError(ValueError):
    pass


def parse_page_range(value: str | None) -> PageRanges | None:
    """'1-5,8,10-' -> [(1, 5), (8, 8), (10, None)]. Empty -> None (all pages). 1-based, inclusive."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    ranges: PageRanges = []
    for raw in re.split(r"[,;]", text):
        part = raw.strip()
        if not part:
            continue
        match = _PART.match(part)
        if not match:
            raise PageRangeError(f"Invalid pageRange part {part!r}: use page numbers and ranges such as '1-5,8,10-'.")
        start = int(match.group(1))
        if start < 1:
            raise PageRangeError("Page numbers in pageRange start at 1.")
        if match.group(2) is None:
            end: int | None = start
        elif match.group(2) == "":
            end = None  # open range: to the last page
        else:
            end = int(match.group(2))
            if end < start:
                raise PageRangeError(f"Invalid pageRange part {part!r}: the end page is before the start page.")
        ranges.append((start, end))
    return ranges or None


def select_pages(total: int, ranges: PageRanges | None, max_pages: int) -> tuple[list[int], list[str]]:
    """1-based page numbers to extract, plus warnings for the item."""
    warnings: list[str] = []
    if ranges:
        selected = [p for p in range(1, total + 1) if any(start <= p <= (end if end is not None else total) for start, end in ranges)]
        beyond = [start for start, _ in ranges if start > total]
        if beyond:
            warnings.append(f"pageRange asks for page {min(beyond)}, but the document has only {total} page(s).")
    else:
        selected = list(range(1, total + 1))
    if len(selected) > max_pages:
        warnings.append(f"Only the first {max_pages} of {len(selected)} selected pages were extracted (maxPages).")
        selected = selected[:max_pages]
    return selected, warnings
