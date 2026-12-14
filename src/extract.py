"""Turn one downloaded document into pages of Blocks. Synchronous and CPU-bound: runs in a worker thread.

PDF: pdfplumber words and tables -> layout analysis (reading order, headings, lists, tables). A page without a
text layer (or every page with ocr="always") is rendered with pypdfium2 and read by Tesseract.
Images: Tesseract. DOCX / PPTX / HTML: markitdown -> Markdown -> Blocks. XLSX / CSV: one table per sheet.
"""

from __future__ import annotations

import csv
import io
import math
import statistics
from dataclasses import dataclass, field
from typing import Any, Callable

from .document import Block, PageContent, TableData, parse_markdown
from .errors import DocumentError
from .layout import TableItem, layout_page, words_from_plumber
from .ocr import OcrError, TesseractEngine, ocr_to_blocks, prepare_image_for_ocr
from .page_range import PageRanges, select_pages
from .tables import build_table, table_from_rows

MIN_TEXT_CHARS = 20  # fewer characters than this on a page that holds an image = a scan with stray text
MAX_TABLE_COLUMNS = 20  # wider "tables" are figure lines (2026-10-12: arXiv attention plots read as 33 columns)
MIN_TABLE_FILL = 0.3  # share of non-empty cells a real table has at least
OCR_DPI = 300
OCR_MAX_PIXELS = 30_000_000
MAX_SHEET_ROWS = 5_000
# Word gaps relative to the font size. pdfplumber's fixed default (3 pt) glues words together in LaTeX
# papers with tight justification (2026-10-12, arXiv 1706.03762 page 2: 46 glued words; 0 with this).
X_TOLERANCE_RATIO = 0.15


@dataclass
class ExtractOptions:
    ocr_mode: str = "auto"  # auto | always | off
    tesseract_cmd: str | None = None
    ocr_lang: str = "eng"
    tessdata_dir: str | None = None
    ocr_timeout_s: float = 180.0
    page_ranges: PageRanges | None = None
    max_pages: int = 200
    extract_tables: bool = True
    # Asked before each OCR'd page: may this page still be OCR'd (charge budget)? None = always yes.
    may_ocr_page: Callable[[], bool] | None = None
    # Called right after a page was OCR'd successfully (charges the ocr-page event).
    on_ocr_page: Callable[[], None] | None = None


@dataclass
class ExtractResult:
    page_count: int
    pages: list[PageContent]
    metadata: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def ocr_pages(self) -> list[int]:
        return [p.number for p in self.pages if p.ocr]


def _engine(opts: ExtractOptions) -> TesseractEngine | None:
    if opts.ocr_mode == "off" or not opts.tesseract_cmd:
        return None
    return TesseractEngine(opts.tesseract_cmd, opts.ocr_lang, opts.tessdata_dir, opts.ocr_timeout_s)


def _ocr_image(engine: TesseractEngine, image: Any, number: int) -> PageContent:
    result = engine.recognize(prepare_image_for_ocr(image, max_pixels=OCR_MAX_PIXELS))
    confidences = [w.conf for w in result.words if getattr(w, "conf", None) is not None and w.conf >= 0]
    confidence = round(statistics.fmean(confidences), 1) if confidences else None
    return PageContent(number, ocr_to_blocks(result), ocr=True, ocr_confidence=confidence)


def needs_ocr(mode: str, text_chars: int, has_images: bool) -> bool:
    """OCR a PDF page with mode "always", or (auto) a page with no text layer, or a page whose few characters
    sit on an image (a scan with a stray header). A short real text page (W3C dummy.pdf: 14 chars) is not OCR'd."""
    if mode == "always":
        return True
    if mode != "auto":
        return False
    return text_chars == 0 or (text_chars < MIN_TEXT_CHARS and has_images)


def plausible_table(table: TableData) -> bool:
    """Drop grids that are figure lines rather than tables: very wide or mostly empty."""
    columns = len(table.header)
    if columns < 2 or columns > MAX_TABLE_COLUMNS or not table.rows:
        return False
    cells = [*table.header, *(cell for row in table.rows for cell in row)]
    filled = sum(1 for cell in cells if str(cell).strip())
    return filled / max(1, len(cells)) >= MIN_TABLE_FILL


def _pdf_tables(page: Any) -> list[TableItem]:
    items: list[TableItem] = []
    for table in page.find_tables():
        texts = table.extract(x_tolerance_ratio=X_TOLERANCE_RATIO)
        cells = [list(zip(row.cells, row_texts)) for row, row_texts in zip(table.rows, texts)]
        data = build_table(cells)
        if data is not None and plausible_table(data):
            x0, top, x1, bottom = table.bbox
            items.append(TableItem(data, x0, x1, top, bottom))
    return items


def _pdf_metadata(raw: dict[str, Any]) -> dict[str, Any]:
    wanted = {"Title": "title", "Author": "author", "Subject": "subject", "Creator": "creator", "Producer": "producer",
              "CreationDate": "created", "ModDate": "modified"}
    out: dict[str, Any] = {}
    for key, name in wanted.items():
        value = raw.get(key)
        if isinstance(value, bytes):
            value = value.decode("utf-8", "replace")
        if isinstance(value, str) and value.strip():
            out[name] = value.strip()[:500]
    return out


def extract_pdf(data: bytes, opts: ExtractOptions) -> ExtractResult:
    import pdfplumber

    try:
        pdf = pdfplumber.open(io.BytesIO(data))
    except Exception as exc:  # pdfminer raises many types on broken or encrypted files
        raise DocumentError(f"not a readable PDF ({type(exc).__name__})") from exc
    with pdf:
        total = len(pdf.pages)
        numbers, warnings = select_pages(total, opts.page_ranges, opts.max_pages)
        engine = _engine(opts)
        if opts.ocr_mode != "off" and engine is None:
            warnings.append("OCR is not available in this environment; pages without a text layer stay empty")
        rendered = None
        pages: list[PageContent] = []
        for number in numbers:
            page = pdf.pages[number - 1]
            try:
                raw_words = page.extract_words(return_chars=True, keep_blank_chars=False, use_text_flow=False,
                                               x_tolerance_ratio=X_TOLERANCE_RATIO)
            except Exception as exc:
                raise DocumentError(f"page {number} could not be read ({type(exc).__name__})") from exc
            words, _ = words_from_plumber(raw_words)
            text_chars = sum(len(w.text) for w in words)
            wants_ocr = engine is not None and needs_ocr(opts.ocr_mode, text_chars, bool(page.images))
            if wants_ocr and (opts.may_ocr_page is None or opts.may_ocr_page()):
                import pypdfium2

                rendered = rendered or pypdfium2.PdfDocument(data)
                pdf_page = rendered[number - 1]
                width, height = pdf_page.get_size()
                scale = min(OCR_DPI / 72, math.sqrt(OCR_MAX_PIXELS / max(1.0, width * height)))
                image = pdf_page.render(scale=scale).to_pil()
                try:
                    pages.append(_ocr_image(engine, image, number))
                except OcrError as exc:
                    warnings.append(f"page {number}: {exc}")
                else:
                    if opts.on_ocr_page is not None:
                        opts.on_ocr_page()
                    continue
            elif wants_ocr:
                warnings.append(f"page {number}: not OCR'd - the run's maximum charge is reached")
            tables = _pdf_tables(page) if opts.extract_tables else []
            sizes = [w.size for w in words if w.size > 0]
            body = statistics.median(sizes) if sizes else 10.0
            blocks = layout_page(words, tables, page_width=float(page.width), page_height=float(page.height), body_size=body)
            pages.append(PageContent(number, blocks))
        if rendered is not None:
            rendered.close()
        return ExtractResult(total, pages, _pdf_metadata(pdf.metadata or {}), warnings)


def extract_image(data: bytes, opts: ExtractOptions) -> ExtractResult:
    from PIL import Image, ImageSequence

    engine = _engine(opts)
    if engine is None:
        raise DocumentError("images need OCR, which is switched off or not available")
    try:
        image = Image.open(io.BytesIO(data))
    except Exception as exc:
        raise DocumentError(f"not a readable image ({type(exc).__name__})") from exc
    frames = [frame.copy() for frame in ImageSequence.Iterator(image)]  # multi-page TIFF
    numbers, warnings = select_pages(len(frames), opts.page_ranges, opts.max_pages)
    pages: list[PageContent] = []
    for number in numbers:
        if opts.may_ocr_page is not None and not opts.may_ocr_page():
            warnings.append(f"page {number}: not OCR'd - the run's maximum charge is reached")
            break
        try:
            pages.append(_ocr_image(engine, frames[number - 1], number))
        except OcrError as exc:
            warnings.append(f"page {number}: {exc}")
        else:
            if opts.on_ocr_page is not None:
                opts.on_ocr_page()
    return ExtractResult(len(frames), pages, {}, warnings)


def extract_markitdown(data: bytes, extension: str) -> ExtractResult:
    from markitdown import MarkItDown, StreamInfo

    try:
        result = MarkItDown(enable_plugins=False).convert_stream(io.BytesIO(data), stream_info=StreamInfo(extension=extension))
    except Exception as exc:
        raise DocumentError(f"the {extension.lstrip('.').upper()} file could not be converted ({type(exc).__name__})") from exc
    metadata = {"title": result.title.strip()[:500]} if getattr(result, "title", None) else {}
    blocks = parse_markdown(result.markdown or "")
    return ExtractResult(1, [PageContent(1, blocks)], metadata, [])


def _sheet_blocks(name: str | None, rows: list[list[Any]]) -> tuple[list[Block], list[str]]:
    table, skipped = table_from_rows(rows, max_rows=MAX_SHEET_ROWS)
    blocks: list[Block] = []
    warnings: list[str] = []
    if name:
        blocks.append(Block("heading", name, level=2))
    if table is not None:
        blocks.append(Block("table", table=table))
    if skipped:
        warnings.append(f"{name or 'table'}: {skipped} rows beyond {MAX_SHEET_ROWS} were left out")
    return blocks, warnings


def extract_xlsx(data: bytes) -> ExtractResult:
    from openpyxl import load_workbook

    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise DocumentError(f"not a readable XLSX file ({type(exc).__name__})") from exc
    pages: list[PageContent] = []
    warnings: list[str] = []
    for index, sheet in enumerate(workbook.worksheets, start=1):
        rows = [list(row) for row in sheet.iter_rows(values_only=True)]
        blocks, sheet_warnings = _sheet_blocks(sheet.title, rows)
        warnings.extend(sheet_warnings)
        pages.append(PageContent(index, blocks))
    workbook.close()
    return ExtractResult(len(pages), pages, {}, warnings)


def _decode_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def extract_csv(data: bytes) -> ExtractResult:
    text = _decode_text(data)
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows = [row for row in csv.reader(io.StringIO(text), dialect)]
    blocks, warnings = _sheet_blocks(None, rows)
    return ExtractResult(1, [PageContent(1, blocks)], {}, warnings)


def extract_text(data: bytes) -> ExtractResult:
    return ExtractResult(1, [PageContent(1, parse_markdown(_decode_text(data)))], {}, [])


def extract(kind: str, data: bytes, opts: ExtractOptions) -> ExtractResult:
    if kind == "pdf":
        return extract_pdf(data, opts)
    if kind == "image":
        return extract_image(data, opts)
    if kind in ("docx", "pptx", "html"):
        return extract_markitdown(data, "." + kind)
    if kind == "xlsx":
        return extract_xlsx(data)
    if kind == "csv":
        return extract_csv(data)
    if kind == "text":
        return extract_text(data)
    raise DocumentError(f"unsupported document type '{kind}'")


def table_csv(table: TableData) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(table.header)
    writer.writerows(table.rows)
    return buffer.getvalue()
