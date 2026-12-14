"""Uploaded files (input field ``files``, Apify's fileupload editor), offline.

The editor passes each upload as the link to a record in one of the user's key-value stores
(https://api.apify.com/v2/key-value-stores/<store>/records/<key>, as shown in Apify's input schema docs).
These tests check that such links are read anonymously first, that the run's token is used only after the
Apify API refused the anonymous request, and that the token never leaves the Apify API.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from src import fetch
from src import main as actor_main
from src.errors import DocumentError

from .test_document_actor import PDF_LINES, FakeActor, make_pdf

RECORD = "https://api.apify.com/v2/key-value-stores/aBcD1234/records/Quarterly%20report.pdf"
TOKEN = "apify_api_test_token_not_real"
SCHEMA = Path(__file__).resolve().parents[1] / ".actor" / "input_schema.json"


@pytest.fixture(autouse=True)
def _no_dns(monkeypatch):
    """The SSRF guard resolves host names; these tests use a mock transport, so skip the lookup."""

    async def allow(url: str) -> None:
        return None

    monkeypatch.setattr(fetch, "check_public_url", allow)


def _download(handler, url: str = RECORD, token: str | None = TOKEN) -> fetch.Downloaded:
    async def go() -> fetch.Downloaded:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await fetch.download(client, url, max_bytes=5_000_000, timeout_s=10, apify_token=token)

    return asyncio.run(go())


# --- Input -----------------------------------------------------------------------------------------------------

def test_uploaded_files_alone_are_enough() -> None:
    cfg = actor_main.parse_input({"files": [RECORD]})
    assert cfg.urls == [RECORD]


def test_links_and_uploads_are_merged_in_order_and_deduplicated() -> None:
    cfg = actor_main.parse_input({"urls": ["https://x/a.pdf", RECORD], "files": [RECORD, " https://x/b.pdf "]})
    assert cfg.urls == ["https://x/a.pdf", RECORD, "https://x/b.pdf"]


def test_a_single_string_is_one_link_not_one_link_per_character() -> None:
    assert actor_main.parse_input({"urls": "https://x/a.pdf"}).urls == ["https://x/a.pdf"]
    assert actor_main.parse_input({"files": RECORD}).urls == [RECORD]


def test_empty_upload_entries_are_ignored() -> None:
    with pytest.raises(actor_main.InputError):
        actor_main.parse_input({"urls": [], "files": ["", "  ", None]})


def test_the_token_is_not_part_of_the_config_repr() -> None:
    cfg = actor_main.parse_input({"files": [RECORD]})
    cfg.apify_token = TOKEN
    assert TOKEN not in repr(cfg)


def test_input_schema_offers_file_upload_and_has_no_default_document() -> None:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    files = schema["properties"]["files"]
    assert files["type"] == "array" and files["editor"] == "fileupload"
    urls = schema["properties"]["urls"]
    # A default would be added to API calls that only upload files, converting (and charging) the sample too.
    assert "default" not in urls and "required" not in schema
    assert urls["prefill"] == ["https://www.nhc.noaa.gov/data/tcr/AL022023_Arlene.pdf"]


# --- Recognising uploaded files -----------------------------------------------------------------------------------

@pytest.mark.parametrize(("url", "expected"), [
    (RECORD, ("aBcD1234", "Quarterly report.pdf")),
    ("https://api.apify.com/v2/key-value-stores/user~my-store/records/scan.png?signature=abc", ("user~my-store", "scan.png")),
    ("https://API.apify.com:443/v2/key-value-stores/s1/records/k", ("s1", "k")),
    ("http://api.apify.com/v2/key-value-stores/s1/records/k", None),  # plain http never gets the token
    ("https://api.apify.com.evil.example/v2/key-value-stores/s1/records/k", None),
    ("https://example.com/v2/key-value-stores/s1/records/k", None),
    ("https://api.apify.com/v2/datasets/s1/items", None),
    ("https://api.apify.com/v2/key-value-stores/s1/records/k/extra", None),
])
def test_apify_record_detection(url: str, expected) -> None:
    assert fetch.apify_record(url) == expected


# --- Downloading uploaded files -----------------------------------------------------------------------------------

def test_a_readable_upload_is_downloaded_without_the_token() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=make_pdf(PDF_LINES), headers={"content-type": "application/pdf"})

    result = _download(handler)
    assert len(seen) == 1 and "authorization" not in seen[0].headers
    assert result.url == RECORD and result.file_name == "Quarterly report.pdf"
    assert result.data.startswith(b"%PDF")


@pytest.mark.parametrize("status", [401, 403, 404])
def test_a_refused_upload_is_retried_once_with_the_runs_token(status: int) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "authorization" not in request.headers:
            return httpx.Response(status, json={"error": {"type": "insufficient-permissions"}})
        return httpx.Response(200, content=make_pdf(PDF_LINES), headers={"content-type": "application/pdf"})

    result = _download(handler)
    assert [r.headers.get("authorization") for r in seen] == [None, f"Bearer {TOKEN}"]
    assert all(r.url.host == "api.apify.com" for r in seen)
    assert result.data.startswith(b"%PDF")


def test_the_token_is_not_forwarded_to_a_storage_redirect() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "api.apify.com":
            if "authorization" not in request.headers:
                return httpx.Response(403)
            return httpx.Response(302, headers={"location": "https://storage.example.net/blob/123?sig=temporary"})
        return httpx.Response(200, content=b"%PDF-1.4 data", headers={"content-type": "application/pdf"})

    result = _download(handler)
    assert [(r.url.host, r.headers.get("authorization")) for r in seen] == [
        ("api.apify.com", None), ("api.apify.com", f"Bearer {TOKEN}"), ("storage.example.net", None)]
    # The dataset keeps the record link and the record key, not the temporary storage link.
    assert result.url == RECORD and result.file_name == "Quarterly report.pdf"


def test_other_hosts_never_get_the_token() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(403)

    with pytest.raises(DocumentError, match="HTTP 403"):
        _download(handler, url="https://example.com/v2/key-value-stores/s1/records/doc.pdf")
    assert len(seen) == 1 and "authorization" not in seen[0].headers


def test_an_upload_that_stays_refused_explains_what_to_do() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403)

    with pytest.raises(DocumentError, match="uploaded file could not be read"):
        _download(handler)
    with pytest.raises(DocumentError, match="uploaded file could not be read"):
        _download(handler, token=None)


def test_an_expired_upload_says_to_upload_it_again() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": {"type": "record-not-found"}})

    with pytest.raises(DocumentError, match="upload it again"):
        _download(handler)


def test_the_size_limit_applies_to_uploads() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"%PDF" + b"0" * 6_000_000)

    with pytest.raises(DocumentError, match="MB limit"):
        _download(handler)


# --- End to end through process() -------------------------------------------------------------------------------

def test_an_uploaded_pdf_becomes_one_charged_item(monkeypatch) -> None:
    fake = FakeActor()
    calls: list[dict] = []

    async def fake_download(client, url, **kwargs):
        calls.append({"url": url, **kwargs})
        return fetch.Downloaded(url, make_pdf(PDF_LINES), "application/pdf", "Quarterly report.pdf")

    monkeypatch.setattr(actor_main, "Actor", fake)
    monkeypatch.setattr(actor_main, "download", fake_download)
    cfg = actor_main.parse_input({"files": [RECORD]})
    cfg.apify_token = TOKEN
    stats = {"ok": 0, "failed": 0, "skipped": 0, "ocrPages": 0}

    async def go() -> None:
        billing = actor_main.Billing(asyncio.get_running_loop())
        await actor_main.process(RECORD, cfg, None, actor_main.OcrSetup(available=False), billing, stats)

    asyncio.run(go())
    assert stats["ok"] == 1
    item, event = fake.pushed[0]
    assert event == actor_main.DOCUMENT_EVENT
    assert item["url"] == RECORD and item["fileName"] == "Quarterly report.pdf" and "Revenue grew" in item["markdown"]
    assert calls[0]["apify_token"] == TOKEN and calls[0]["apify_api"] == "https://api.apify.com"
