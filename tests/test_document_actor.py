"""Offline tests: SSRF guard, type sniffing, extraction (generated PDF, CSV, XLSX, text), input validation,
the dataset item, and pay-per-event behaviour (only successes charged, OCR pages within the user's limit)."""

from __future__ import annotations

import asyncio
import io
import types

import pytest

from src import main as actor_main
from src.errors import DocumentError
from src.extract import ExtractOptions, extract, extract_csv, extract_xlsx
from src.fetch import Downloaded, check_public_url, sniff_kind
from src.page_range import parse_page_range, select_pages


def make_pdf(lines: list[str]) -> bytes:
    """A minimal one-page PDF with real text in the standard Helvetica font."""
    escaped = [line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") for line in lines]
    content = "BT /F1 12 Tf 72 720 Td " + " ".join(f"({line}) Tj 0 -18 Td" for line in escaped) + " ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(content)} >>\nstream\n{content}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    return out


PDF_LINES = ["Quarterly report", "Revenue grew in every region this quarter.",
             "The team shipped three new products and hired two engineers."]


# --- SSRF guard and type sniffing ----------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "http://127.0.0.1/x.pdf", "http://localhost/x.pdf", "http://10.0.0.5/a", "http://192.168.1.1/a",
    "http://172.16.0.1/a", "http://169.254.169.254/latest/meta-data", "http://[::1]/a", "http://[fd00::1]/a",
    "http://0.0.0.0/a", "file:///etc/passwd", "ftp://example.com/a.pdf", "http://service.internal/a",
])
def test_private_and_non_http_urls_are_refused(url: str) -> None:
    with pytest.raises(DocumentError):
        asyncio.run(check_public_url(url))


def test_public_ip_literal_is_allowed() -> None:
    asyncio.run(check_public_url("https://8.8.8.8/file.pdf"))


@pytest.mark.parametrize(("data", "mime", "url", "kind"), [
    (b"%PDF-1.7 ...", None, "https://x/doc", "pdf"),
    (b"\x89PNG\r\n\x1a\n....", None, "https://x/a", "image"),
    (b"\xff\xd8\xff\xe0....", "application/octet-stream", "https://x/a", "image"),
    (b"PK\x03\x04....word/document.xml", None, "https://x/a", "docx"),
    (b"PK\x03\x04....ppt/slides/slide1.xml", None, "https://x/a", "pptx"),
    (b"PK\x03\x04....xl/workbook.xml", None, "https://x/a", "xlsx"),
    (b"a,b\n1,2\n", "text/csv; charset=utf-8", "https://x/a", "csv"),
    (b"  <!DOCTYPE html><html>", None, "https://x/page", "html"),
    (b"plain words", None, "https://x/readme.md", "text"),
    (b"\x00\x01\x02", "application/octet-stream", "https://x/blob", None),
])
def test_sniff_kind(data: bytes, mime: str | None, url: str, kind: str | None) -> None:
    assert sniff_kind(data, mime, url) == kind


# --- Extraction ----------------------------------------------------------------------------------------------

def test_pdf_text_is_extracted_without_ocr() -> None:
    result = extract("pdf", make_pdf(PDF_LINES), ExtractOptions(ocr_mode="off"))
    assert result.page_count == 1 and result.ocr_pages == []
    text = " ".join(b.text for p in result.pages for b in p.blocks)
    assert "Revenue grew in every region" in text
    assert "three new products" in text


def test_pdf_page_range_and_max_pages() -> None:
    assert select_pages(10, parse_page_range("2-3,9-"), 200)[0] == [2, 3, 9, 10]
    assert select_pages(10, None, 4)[0] == [1, 2, 3, 4]


def test_broken_pdf_is_a_document_error() -> None:
    with pytest.raises(DocumentError):
        extract("pdf", b"%PDF-1.4 this is not a pdf", ExtractOptions(ocr_mode="off"))


def test_images_without_ocr_are_a_document_error() -> None:
    with pytest.raises(DocumentError):
        extract("image", b"\x89PNG\r\n\x1a\n", ExtractOptions(ocr_mode="off"))


def test_csv_becomes_a_table() -> None:
    result = extract_csv("name;city\nAda;Oslo\nBo;Bergen\n".encode("utf-8"))
    table = result.pages[0].blocks[-1].table
    assert table.header == ["name", "city"] and table.rows == [["Ada", "Oslo"], ["Bo", "Bergen"]]


def test_xlsx_sheets_become_tables() -> None:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Sales"
    for row in (["Region", "Amount"], ["North", 120], ["South", 80]):
        sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    result = extract_xlsx(buffer.getvalue())
    blocks = result.pages[0].blocks
    assert blocks[0].kind == "heading" and blocks[0].text == "Sales"
    assert blocks[1].table.header == ["Region", "Amount"] and blocks[1].table.rows[0] == ["North", "120"]


def test_text_and_markdown_keep_structure() -> None:
    result = extract("text", "# Title\n\nSome text.\n\n- one\n- two\n".encode(), ExtractOptions())
    kinds = [b.kind for b in result.pages[0].blocks]
    assert kinds[0] == "heading" and "list_item" in kinds


# --- Input and output ----------------------------------------------------------------------------------------

def test_input_needs_urls() -> None:
    with pytest.raises(actor_main.InputError, match="'files'"):
        actor_main.parse_input({})


@pytest.mark.parametrize("raw", [
    {"urls": ["https://x/a.pdf"], "ocr": "sometimes"},
    {"urls": ["https://x/a.pdf"], "outputFormat": "docx"},
    {"urls": ["https://x/a.pdf"], "chunkSize": 100, "chunkOverlap": 100},
    {"urls": ["https://x/a.pdf"], "pageRange": "abc"},
    {"urls": ["https://x/a.pdf"], "maxPages": 0},
])
def test_invalid_input_is_refused(raw: dict) -> None:
    with pytest.raises(actor_main.InputError):
        actor_main.parse_input(raw)


def test_input_merges_and_dedupes_urls() -> None:
    cfg = actor_main.parse_input({"urls": ["https://x/a.pdf", " https://x/a.pdf "], "startUrls": [{"url": "https://x/b.pdf"}]})
    assert cfg.urls == ["https://x/a.pdf", "https://x/b.pdf"]


def test_dataset_item_fields() -> None:
    cfg = actor_main.parse_input({"urls": ["https://x/a.pdf"], "outputFormat": "both", "chunkSize": 50, "chunkOverlap": 10})
    data = make_pdf(PDF_LINES)
    result = extract("pdf", data, ExtractOptions(ocr_mode="off"))
    item = actor_main.build_item("https://x/a.pdf", "https://x/a.pdf", "a.pdf", "application/pdf", "pdf", data, result, cfg)
    assert item["status"] == "ok" and item["error"] is None and item["finalUrl"] is None
    assert item["documentType"] == "pdf" and item["pageCount"] == 1 and item["ocrPages"] == 0
    assert "Revenue grew" in item["markdown"] and "Revenue grew" in item["text"]
    assert item["pages"][0]["page"] == 1 and item["pages"][0]["ocr"] is False
    assert item["chunks"] and item["chunks"][0]["pageStart"] == 1
    assert len(item["sha256"]) == 64 and item["wordCount"] > 10


# --- Pay per event -------------------------------------------------------------------------------------------

class FakeChargingManager:
    def __init__(self, remaining: dict[str, int | None]) -> None:
        self.remaining = remaining

    def calculate_max_event_charge_count_within_limit(self, event: str) -> int | None:
        return self.remaining.get(event)


class FakeActor:
    def __init__(self, remaining: dict[str, int | None] | None = None) -> None:
        self.pushed: list[tuple[dict, str | None]] = []
        self.charges: list[tuple[str, int]] = []
        self.manager = FakeChargingManager(remaining or {})
        self.log = types.SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None,
                                         exception=lambda *a, **k: None)

    def get_charging_manager(self) -> FakeChargingManager:
        return self.manager

    async def push_data(self, item: dict, charged_event_name: str | None = None):
        self.pushed.append((item, charged_event_name))
        return types.SimpleNamespace(event_charge_limit_reached=False)

    async def charge(self, event_name: str, count: int = 1):
        self.charges.append((event_name, count))


def _run_process(monkeypatch, fake: FakeActor, download_result=None, download_error: Exception | None = None):
    async def fake_download(client, url, *, max_bytes, timeout_s, **_):
        if download_error is not None:
            raise download_error
        return download_result

    monkeypatch.setattr(actor_main, "Actor", fake)
    monkeypatch.setattr(actor_main, "download", fake_download)
    cfg = actor_main.parse_input({"urls": ["https://x/a.pdf"]})
    stats = {"ok": 0, "failed": 0, "skipped": 0, "ocrPages": 0}

    async def go():
        billing = actor_main.Billing(asyncio.get_running_loop())
        await actor_main.process("https://x/a.pdf", cfg, None, actor_main.OcrSetup(available=False), billing, stats)
        return billing

    return asyncio.run(go()), stats


def test_successful_document_is_charged_once(monkeypatch) -> None:
    fake = FakeActor()
    data = make_pdf(PDF_LINES)
    _, stats = _run_process(monkeypatch, fake, Downloaded("https://x/a.pdf", data, "application/pdf", "a.pdf"))
    assert stats["ok"] == 1
    assert [event for _, event in fake.pushed] == [actor_main.DOCUMENT_EVENT]


def test_failed_document_is_pushed_but_never_charged(monkeypatch) -> None:
    fake = FakeActor()
    _, stats = _run_process(monkeypatch, fake, download_error=DocumentError("download failed with HTTP 404"))
    assert stats["failed"] == 1
    item, event = fake.pushed[0]
    assert event is None and item["status"] == "error" and "404" in item["error"]


def test_document_is_skipped_when_the_charge_limit_is_reached(monkeypatch) -> None:
    fake = FakeActor({actor_main.DOCUMENT_EVENT: 0})
    billing, stats = _run_process(monkeypatch, fake, Downloaded("https://x/a.pdf", make_pdf(PDF_LINES), None, "a.pdf"))
    assert stats["skipped"] == 1 and billing.limit_reached
    item, event = fake.pushed[0]
    assert event is None and item["error"].startswith("skipped")


def test_ocr_pages_need_room_for_the_document_charge(monkeypatch) -> None:
    fake = FakeActor({actor_main.OCR_EVENT: 1})
    monkeypatch.setattr(actor_main, "Actor", fake)
    billing = actor_main.Billing(asyncio.new_event_loop())
    assert billing.may_ocr_page() is False and billing.limit_reached
    fake.manager.remaining[actor_main.OCR_EVENT] = 5
    assert actor_main.Billing(asyncio.new_event_loop()).may_ocr_page() is True
    fake.manager.remaining[actor_main.OCR_EVENT] = None  # no limit (unpriced or local run)
    assert actor_main.Billing(asyncio.new_event_loop()).may_ocr_page() is True


# --- OCR decision and table sanity (2026-10-12 platform findings) ----------------------------------------------

from src.document import TableData  # noqa: E402
from src.extract import needs_ocr, plausible_table  # noqa: E402


@pytest.mark.parametrize(("mode", "chars", "images", "expected"), [
    ("auto", 0, False, True),     # no text layer at all
    ("auto", 14, False, False),   # short real text page (W3C dummy.pdf) - not a scan
    ("auto", 14, True, True),     # a few stray characters on a scanned image
    ("auto", 500, True, False),   # normal text page with a figure
    ("always", 500, False, True),
    ("off", 0, True, False),
])
def test_needs_ocr(mode: str, chars: int, images: bool, expected: bool) -> None:
    assert needs_ocr(mode, chars, images) is expected


def test_plausible_table_drops_figure_grids() -> None:
    assert plausible_table(TableData(["Model", "BLEU"], [["Transformer", "28.4"], ["ByteNet", "23.8"]]))
    wide = TableData([""] * 33, [[""] * 32 + ["x"], [""] * 33])
    assert not plausible_table(wide)
    sparse = TableData(["a", "", "", ""], [["", "", "", ""], ["", "", "b", ""]])
    assert not plausible_table(sparse)
