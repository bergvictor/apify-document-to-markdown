"""Actor entry: input -> OCR setup -> download (SSRF-guarded) -> extract (worker thread) -> one dataset item per document.

Documents come from links (`urls`, legacy `startUrls`) and from uploaded files (`files`, Apify's fileupload
editor: each entry is the link to a record in one of the user's key-value stores). Both are processed the same way.

Pay-per-event: `document-extracted` once per successfully extracted document (charged when its item is pushed),
`ocr-page` per page read by OCR (charged right after the page is read; a page is only OCR'd while the user's
maximum charge still allows it). Failed documents are pushed with status "error" and never charged.
`apify-actor-start` is charged by the platform itself. Event names must match the Actor's pricing exactly.
"""

from __future__ import annotations

import asyncio
import hashlib
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from apify import Actor

from .chunking import chunk_blocks
from .document import render_block_markdown, render_markdown, render_text
from .errors import DocumentError
from .extract import ExtractOptions, ExtractResult, extract, table_csv
from .fetch import APIFY_API, SUPPORTED_KINDS, download, sniff_kind
from .language import detect_language
from .ocr import OcrSetup, normalize_languages, prepare_ocr
from .page_range import PageRangeError, PageRanges, parse_page_range

DOCUMENT_EVENT = "document-extracted"
OCR_EVENT = "ocr-page"
OUTPUT_FORMATS = ("markdown", "text", "both")
OCR_MODES = ("auto", "always", "off")


class InputError(ValueError):
    """Invalid input: the run fails with this message."""


@dataclass
class Config:
    urls: list[str]
    output_format: str = "markdown"
    ocr_mode: str = "auto"
    ocr_languages: list[str] = field(default_factory=lambda: ["eng"])
    page_ranges: PageRanges | None = None
    max_pages: int = 200
    extract_tables: bool = True
    include_pages: bool = True
    chunk_size: int = 0
    chunk_overlap: int = 100
    max_file_size_mb: int = 50
    max_concurrency: int = 2
    download_timeout_s: float = 120.0
    warnings: list[str] = field(default_factory=list)
    # The run's own token and API address, used only to read uploaded files the Apify API refuses anonymously.
    apify_token: str | None = field(default=None, repr=False)
    apify_api: str = APIFY_API


def _int(raw: dict, key: str, default: int, low: int, high: int) -> int:
    value = raw.get(key, default)
    if value is None or value == "":
        return default
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise InputError(f"'{key}' must be a whole number") from exc
    if not low <= number <= high:
        raise InputError(f"'{key}' must be between {low} and {high}")
    return number


def _links(value: Any) -> list[str]:
    """Non-empty strings from a list field; a single string or {"url": ...} objects are accepted too."""
    if isinstance(value, (str, dict)):
        value = [value]
    if not isinstance(value, list):
        return []
    links: list[str] = []
    for entry in value:
        link = entry.get("url") if isinstance(entry, dict) else entry
        if isinstance(link, str) and link.strip():
            links.append(link.strip())
    return links


def parse_input(raw: dict[str, Any]) -> Config:
    # Links first, then uploaded files (the fileupload editor passes each upload as a link to its record).
    urls = list(dict.fromkeys(_links(raw.get("urls")) + _links(raw.get("startUrls")) + _links(raw.get("files"))))
    if not urls:
        raise InputError("Add at least one document: a link in 'urls' or an uploaded file in 'files'.")
    output_format = str(raw.get("outputFormat") or "markdown").lower()
    if output_format not in OUTPUT_FORMATS:
        raise InputError(f"'outputFormat' must be one of {', '.join(OUTPUT_FORMATS)}")
    ocr_mode = str(raw.get("ocr") or "auto").lower()
    if ocr_mode not in OCR_MODES:
        raise InputError(f"'ocr' must be one of {', '.join(OCR_MODES)}")
    languages, warnings = normalize_languages(raw.get("ocrLanguages") or ["eng"])
    try:
        ranges = parse_page_range(raw.get("pageRange"))
    except PageRangeError as exc:
        raise InputError(f"'pageRange': {exc}") from exc
    chunk_size = _int(raw, "chunkSize", 0, 0, 8000)
    chunk_overlap = _int(raw, "chunkOverlap", 100, 0, 2000)
    if chunk_size and chunk_overlap >= chunk_size:
        raise InputError("'chunkOverlap' must be smaller than 'chunkSize'")
    return Config(
        urls=urls,
        output_format=output_format,
        ocr_mode=ocr_mode,
        ocr_languages=languages or ["eng"],
        page_ranges=ranges,
        max_pages=_int(raw, "maxPages", 200, 1, 2000),
        extract_tables=bool(raw.get("extractTables", True)),
        include_pages=bool(raw.get("includePages", True)),
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        max_file_size_mb=_int(raw, "maxFileSizeMb", 50, 1, 200),
        max_concurrency=_int(raw, "maxConcurrency", 2, 1, 8),
        warnings=warnings,
    )


def build_item(url: str, final_url: str, file_name: str, mime_type: str | None, kind: str, data: bytes,
               result: ExtractResult, cfg: Config) -> dict[str, Any]:
    page_blocks = [(page.number, block) for page in result.pages for block in page.blocks]
    blocks = [block for _, block in page_blocks]
    text = render_text(blocks)
    item: dict[str, Any] = {
        "url": url,
        "finalUrl": final_url if final_url != url else None,
        "fileName": file_name,
        "mimeType": (mime_type or "").split(";")[0].strip() or None,
        "documentType": kind,
        "sha256": hashlib.sha256(data).hexdigest(),
        "sizeBytes": len(data),
        "status": "ok",
        "error": None,
        "pageCount": result.page_count,
        "pagesExtracted": len(result.pages),
        "ocrPages": len(result.ocr_pages),
        "metadata": result.metadata or None,
        "language": detect_language(text),
        "wordCount": len(text.split()),
    }
    if cfg.output_format in ("markdown", "both"):
        item["markdown"] = render_markdown(blocks)
    if cfg.output_format in ("text", "both"):
        item["text"] = text
    if cfg.include_pages:
        item["pages"] = [
            {"page": page.number, "text": render_text(page.blocks), "ocr": page.ocr, "ocrConfidence": page.ocr_confidence}
            for page in result.pages
        ]
    tables = [(number, block) for number, block in page_blocks if block.kind == "table" and block.table is not None]
    item["tables"] = [
        {"page": number, "index": index, "rows": len(block.table.rows), "columns": len(block.table.header),
         "markdown": render_block_markdown(block), "csv": table_csv(block.table)}
        for index, (number, block) in enumerate(tables)
    ]
    if cfg.chunk_size:
        chunks = chunk_blocks(page_blocks, chunk_size=cfg.chunk_size, overlap=cfg.chunk_overlap,
                              markdown=cfg.output_format != "text")
        item["chunks"] = [
            {"index": c.index, "text": c.text, "tokens": c.tokens, "pageStart": c.page_start, "pageEnd": c.page_end,
             "section": c.section}
            for c in chunks
        ]
    item["warnings"] = result.warnings or None
    return item


def error_item(url: str, message: str) -> dict[str, Any]:
    return {"url": url, "status": "error", "error": message}


class Billing:
    """Charging helpers that also work locally and on unpriced runs (the SDK then reports no limit)."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self.ocr_pages_charged = 0
        self.limit_reached = False

    @staticmethod
    def _remaining(event: str) -> int | None:
        try:
            return Actor.get_charging_manager().calculate_max_event_charge_count_within_limit(event)
        except Exception:
            return None

    def can_start_document(self) -> bool:
        remaining = self._remaining(DOCUMENT_EVENT)
        if remaining is not None and remaining < 1:
            self.limit_reached = True
            return False
        return True

    def may_ocr_page(self) -> bool:
        # Keep room for the document event itself: an OCR page is only read while at least two more
        # charges of its price fit in the user's limit.
        remaining = self._remaining(OCR_EVENT)
        if remaining is not None and remaining < 2:
            self.limit_reached = True
            return False
        return True

    def charge_ocr_page(self) -> None:
        """Called from the extraction thread right after a page was OCR'd."""
        future = asyncio.run_coroutine_threadsafe(Actor.charge(event_name=OCR_EVENT, count=1), self._loop)
        try:
            future.result(timeout=60)
            self.ocr_pages_charged += 1
        except Exception as exc:  # charging must never break extraction
            Actor.log.warning(f"Could not record an OCR page charge: {type(exc).__name__}")


async def process(url: str, cfg: Config, client: httpx.AsyncClient, ocr: OcrSetup, billing: Billing,
                  stats: dict[str, int]) -> None:
    if not billing.can_start_document():
        await Actor.push_data(error_item(url, "skipped: the run's maximum charge is reached"))
        stats["skipped"] += 1
        return
    started = time.monotonic()
    try:
        downloaded = await download(client, url, max_bytes=cfg.max_file_size_mb * 1024 * 1024,
                                    timeout_s=cfg.download_timeout_s, apify_token=cfg.apify_token,
                                    apify_api=cfg.apify_api)
        kind = sniff_kind(downloaded.data, downloaded.mime_type, downloaded.url)
        if kind is None or kind not in SUPPORTED_KINDS:
            raise DocumentError(f"unsupported file type ({downloaded.mime_type or 'unknown'})")
        options = ExtractOptions(
            ocr_mode=cfg.ocr_mode if ocr.available else "off",
            tesseract_cmd=ocr.tesseract_cmd,
            ocr_lang=ocr.lang_arg,
            tessdata_dir=ocr.tessdata_dir,
            page_ranges=cfg.page_ranges,
            max_pages=cfg.max_pages,
            extract_tables=cfg.extract_tables,
            may_ocr_page=billing.may_ocr_page,
            on_ocr_page=billing.charge_ocr_page,
        )
        result = await asyncio.to_thread(extract, kind, downloaded.data, options)
        item = build_item(url, downloaded.url, downloaded.file_name, downloaded.mime_type, kind, downloaded.data,
                          result, cfg)
    except DocumentError as exc:
        Actor.log.warning(f"{url}: {exc}")
        await Actor.push_data(error_item(url, str(exc)))
        stats["failed"] += 1
        return
    except Exception as exc:  # never let one document fail the run
        Actor.log.exception(f"{url}: unexpected error")
        await Actor.push_data(error_item(url, f"unexpected error ({type(exc).__name__})"))
        stats["failed"] += 1
        return
    push = await Actor.push_data(item, charged_event_name=DOCUMENT_EVENT)
    if getattr(push, "event_charge_limit_reached", False):
        billing.limit_reached = True
    stats["ok"] += 1
    stats["ocrPages"] += item["ocrPages"]
    Actor.log.info(f"{url}: {item['documentType']}, {item['pagesExtracted']} pages ({item['ocrPages']} OCR), "
                   f"{item['wordCount']} words, {len(item['tables'])} tables in {time.monotonic() - started:.1f}s")


async def _download_tessdata(client: httpx.AsyncClient, url: str, max_bytes: int) -> bytes:
    response = await client.get(url, follow_redirects=True, timeout=120)
    response.raise_for_status()
    if len(response.content) > max_bytes:
        raise DocumentError("language data too large")
    return response.content


async def main() -> None:
    async with Actor:
        raw = await Actor.get_input() or {}
        try:
            cfg = parse_input(raw)
        except InputError as exc:
            await Actor.fail(status_message=str(exc))
            return
        for warning in cfg.warnings:
            Actor.log.warning(warning)
        cfg.apify_token = Actor.configuration.token
        cfg.apify_api = Actor.configuration.api_public_base_url or APIFY_API
        billing = Billing(asyncio.get_running_loop())
        stats = {"ok": 0, "failed": 0, "skipped": 0, "ocrPages": 0}
        limits = httpx.Limits(max_connections=cfg.max_concurrency * 2, max_keepalive_connections=cfg.max_concurrency)
        async with httpx.AsyncClient(limits=limits, timeout=httpx.Timeout(60.0, connect=20.0)) as client:
            ocr = OcrSetup(available=False)
            if cfg.ocr_mode != "off":
                work_dir = Path(tempfile.mkdtemp(prefix="ocr-"))
                ocr = await prepare_ocr(cfg.ocr_languages, lambda u, n: _download_tessdata(client, u, n), work_dir)
                for warning in ocr.warnings:
                    Actor.log.warning(warning)
            gate = asyncio.Semaphore(cfg.max_concurrency)

            async def guarded(url: str) -> None:
                async with gate:
                    await process(url, cfg, client, ocr, billing, stats)

            await asyncio.gather(*(guarded(url) for url in cfg.urls))
        summary = {**stats, "documents": len(cfg.urls), "ocr": ocr.as_dict(),
                   "chargeLimitReached": billing.limit_reached}
        await Actor.set_value("OUTPUT", summary)
        message = f"Extracted {stats['ok']} of {len(cfg.urls)} documents ({stats['ocrPages']} OCR pages)"
        if stats["failed"]:
            message += f"; {stats['failed']} failed (see the dataset)"
        if stats["skipped"]:
            message += f"; {stats['skipped']} skipped: maximum charge reached"
        await Actor.set_status_message(message, is_terminal=True)
