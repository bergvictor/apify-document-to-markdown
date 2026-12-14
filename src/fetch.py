"""Download one document safely: http(s) only, no private or internal addresses (checked on every redirect hop),
a size limit enforced while streaming, a time limit, and the file type sniffed from its first bytes.

Uploaded files (input field ``files``, Apify's ``fileupload`` editor) arrive as links to a record in one of the
user's key-value stores, ``https://api.apify.com/v2/key-value-stores/<store>/records/<key>``. They are downloaded
like any other link. Only when the Apify API refuses that anonymous request (a store that is not readable by link)
is the same request repeated with the run's own Apify token, and the token is only ever sent to the Apify API.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from dataclasses import dataclass
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from .errors import DocumentError

USER_AGENT = "Mozilla/5.0 (compatible; DocumentToMarkdown/1.2; Apify Actor; +https://apify.com/store)"
MAX_REDIRECTS = 5
APIFY_API = "https://api.apify.com"
# Statuses after which an anonymous request for an uploaded file is repeated with the run's token. A store that
# is not readable by link may answer 401, 403 or (hiding that it exists) 404.
AUTH_RETRY_STATUSES = (401, 403, 404)
_RECORD_PATH = re.compile(r"^/v2/key-value-stores/([^/]+)/records/([^/]+)$")

KIND_BY_EXTENSION = {
    ".pdf": "pdf", ".png": "image", ".jpg": "image", ".jpeg": "image", ".tif": "image", ".tiff": "image",
    ".webp": "image", ".bmp": "image", ".gif": "image", ".docx": "docx", ".pptx": "pptx", ".xlsx": "xlsx",
    ".html": "html", ".htm": "html", ".txt": "text", ".md": "text", ".csv": "csv",
}
KIND_BY_MIME = {
    "application/pdf": "pdf", "image/png": "image", "image/jpeg": "image", "image/tiff": "image", "image/webp": "image",
    "image/bmp": "image", "image/gif": "image", "text/html": "html", "application/xhtml+xml": "html",
    "text/plain": "text", "text/markdown": "text", "text/csv": "csv",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
}
SUPPORTED_KINDS = frozenset(KIND_BY_EXTENSION.values())


@dataclass
class Downloaded:
    url: str  # the final URL after redirects
    data: bytes
    mime_type: str | None
    file_name: str


def _blocked_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved
            or ip.is_unspecified or not ip.is_global)


async def check_public_url(url: str) -> None:
    """Refuse anything but http(s) to a public internet address (SSRF guard)."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise DocumentError(f"only http and https URLs are supported, not '{parts.scheme or 'none'}'")
    host = parts.hostname
    if not host:
        raise DocumentError("the URL has no host")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        addresses = [literal]
    else:
        if host.lower() in ("localhost",) or host.lower().endswith((".localhost", ".internal", ".local")):
            raise DocumentError("private or internal addresses are not allowed")
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, parts.port or 443, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise DocumentError(f"the host '{host}' could not be resolved") from exc
        addresses = [ipaddress.ip_address(info[4][0].split("%")[0]) for info in infos]
    if not addresses or any(_blocked_address(ip) for ip in addresses):
        raise DocumentError("private or internal addresses are not allowed")


def sniff_kind(data: bytes, mime_type: str | None, url: str) -> str | None:
    """The document kind from its magic bytes first, then the Content-Type, then the URL's extension."""
    head = data[:16]
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"\x89PNG") or head.startswith(b"\xff\xd8\xff") or head[:4] in (b"II*\x00", b"MM\x00*") \
            or head.startswith(b"GIF8") or head.startswith(b"BM") or (head[:4] == b"RIFF" and data[8:12] == b"WEBP"):
        return "image"
    if head.startswith(b"PK\x03\x04"):
        window = data[:200_000]
        if b"word/" in window:
            return "docx"
        if b"ppt/" in window:
            return "pptx"
        if b"xl/" in window:
            return "xlsx"
    mime = (mime_type or "").split(";")[0].strip().lower()
    if mime in KIND_BY_MIME:
        return KIND_BY_MIME[mime]
    path = urlsplit(url).path.lower()
    for extension, kind in KIND_BY_EXTENSION.items():
        if path.endswith(extension):
            return kind
    stripped = data[:2048].lstrip().lower()
    if stripped.startswith((b"<!doctype html", b"<html")):
        return "html"
    return None


def file_name_from(url: str, headers: httpx.Headers) -> str:
    disposition = headers.get("content-disposition", "")
    if "filename=" in disposition:
        name = disposition.split("filename=", 1)[1].split(";")[0].strip().strip('"')
        if name:
            return name[:200]
    tail = unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1])
    return tail[:200] or urlsplit(url).hostname or "document"


def _origin(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    return scheme, (parts.hostname or "").lower(), parts.port or (443 if scheme == "https" else 80)


def apify_record(url: str, api_base: str = APIFY_API) -> tuple[str, str] | None:
    """(store, key) when ``url`` is a key-value store record on the Apify API (https only), else None."""
    origin = _origin(url)
    if origin[0] != "https" or origin != _origin(api_base):
        return None
    match = _RECORD_PATH.match(urlsplit(url).path)
    if not match:
        return None
    return unquote(match.group(1)), unquote(match.group(2))


def _http_error(status: int, url: str, api_base: str) -> str:
    if apify_record(url, api_base) is not None:
        if status == 404:
            return ("the uploaded file was not found (HTTP 404): a file in temporary storage is deleted after your "
                    "data retention period, so upload it again")
        if status in (401, 403):
            return (f"the uploaded file could not be read (HTTP {status}): this run may not read that key-value store. "
                    "Upload the file again from the input form, or pass a public link in 'urls'")
    return f"download failed with HTTP {status}"


async def download(client: httpx.AsyncClient, url: str, *, max_bytes: int, timeout_s: float,
                   apify_token: str | None = None, apify_api: str = APIFY_API) -> Downloaded:
    """GET with manual redirects (each hop re-checked), streaming with a hard size limit.

    ``apify_token`` is the run's own token: it is used only for an uploaded file on the Apify API that refused
    the anonymous request, and only on hops to the Apify API itself (never on a redirect to another host).
    """
    uploaded = apify_record(url, apify_api) is not None

    async def run() -> Downloaded:
        current = url
        authorized = False
        for _ in range(MAX_REDIRECTS + 2):  # +1 for the single retry with the token
            await check_public_url(current)
            headers = {"User-Agent": USER_AGENT}
            if authorized and apify_token and _origin(current) == _origin(apify_api):
                headers["Authorization"] = f"Bearer {apify_token}"
            async with client.stream("GET", current, headers=headers, follow_redirects=False) as response:
                if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("location"):
                    current = urljoin(current, response.headers["location"])
                    continue
                if (response.status_code in AUTH_RETRY_STATUSES and apify_token and not authorized
                        and apify_record(current, apify_api) is not None):
                    authorized = True
                    continue
                if response.status_code >= 400:
                    raise DocumentError(_http_error(response.status_code, current, apify_api))
                declared = response.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    raise DocumentError(f"the file is larger than the {max_bytes // (1024 * 1024)} MB limit")
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        raise DocumentError(f"the file is larger than the {max_bytes // (1024 * 1024)} MB limit")
                    chunks.append(chunk)
                # An uploaded file keeps its record link and key as its address and name, even if the API
                # redirected to a storage host (whose signed link is temporary and is not worth keeping).
                final = url if uploaded else str(current)
                return Downloaded(final, b"".join(chunks), response.headers.get("content-type"),
                                  file_name_from(final, response.headers))
        raise DocumentError("too many redirects")

    try:
        return await asyncio.wait_for(run(), timeout=timeout_s)
    except asyncio.TimeoutError as exc:
        raise DocumentError(f"the download did not finish within {int(timeout_s)} s") from exc
    except httpx.HTTPError as exc:
        raise DocumentError(f"download failed ({type(exc).__name__})") from exc
