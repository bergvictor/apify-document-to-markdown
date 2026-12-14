"""OCR with Tesseract: language codes, engine discovery, on-demand language data, and OCR -> blocks.

The Docker image installs Tesseract 5 with 12 language packs (see Dockerfile). Any other of the 120+
Tesseract languages is downloaded once per run from the official ``tessdata_fast`` repository (tag 4.1.0,
the same models Debian ships) into a run-local folder.
"""

from __future__ import annotations

import os
import re
import shutil
import statistics
import subprocess
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .document import Block, clean_inline

# Every language of github.com/tesseract-ocr/tessdata_fast at tag 4.1.0 (osd = orientation, not a language).
TESSERACT_LANGUAGES = frozenset(
    "afr amh ara asm aze aze_cyrl bel ben bod bos bre bul cat ceb ces chi_sim chi_sim_vert chi_tra chi_tra_vert "
    "chr cos cym dan deu div dzo ell eng enm epo equ est eus fao fas fil fin fra frk frm fry gla gle glg grc guj "
    "hat heb hin hrv hun hye iku ind isl ita ita_old jav jpn jpn_vert kan kat kat_old kaz khm kir kmr kor "
    "kor_vert lao lat lav lit ltz mal mar mkd mlt mon mri msa mya nep nld nor oci ori pan pol por pus que ron rus "
    "san sin slk slv snd spa spa_old sqi srp srp_latn sun swa swe syr tam tat tel tgk tha tir ton tur uig ukr urd "
    "uzb uzb_cyrl vie yid yor".split()
)
# Installed in the Docker image (apt packages tesseract-ocr-<lang>); everything else is downloaded on demand.
PREINSTALLED_LANGUAGES = ("eng", "nor", "swe", "dan", "fin", "deu", "fra", "spa", "ita", "por", "nld", "pol")
TESSDATA_URL = "https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/4.1.0/{lang}.traineddata"
MAX_TRAINEDDATA_BYTES = 30 * 1024 * 1024

LANGUAGE_ALIASES = {
    "en": "eng", "english": "eng", "no": "nor", "nb": "nor", "nn": "nor", "nob": "nor", "nno": "nor",
    "norwegian": "nor", "norsk": "nor", "sv": "swe", "swedish": "swe", "da": "dan", "danish": "dan",
    "fi": "fin", "finnish": "fin", "de": "deu", "ger": "deu", "german": "deu", "fr": "fra", "fre": "fra",
    "french": "fra", "es": "spa", "spanish": "spa", "it": "ita", "italian": "ita", "pt": "por",
    "portuguese": "por", "nl": "nld", "dut": "nld", "dutch": "nld", "pl": "pol", "polish": "pol",
    "ru": "rus", "russian": "rus", "uk": "ukr", "ukrainian": "ukr", "cs": "ces", "cz": "ces", "cze": "ces",
    "czech": "ces", "sk": "slk", "slo": "slk", "hu": "hun", "ro": "ron", "rum": "ron", "tr": "tur",
    "el": "ell", "gre": "ell", "greek": "ell", "is": "isl", "ice": "isl", "et": "est", "lv": "lav",
    "lt": "lit", "hr": "hrv", "sr": "srp", "sl": "slv", "bg": "bul", "ca": "cat", "eu": "eus", "baq": "eus",
    "gl": "glg", "ga": "gle", "cy": "cym", "wel": "cym", "mt": "mlt", "sq": "sqi", "alb": "sqi", "mk": "mkd",
    "mac": "mkd", "be": "bel", "ka": "kat", "geo": "kat", "hy": "hye", "arm": "hye", "az": "aze", "kk": "kaz",
    "uz": "uzb", "zh": "chi_sim", "zh-cn": "chi_sim", "zh_cn": "chi_sim", "zh-hans": "chi_sim",
    "chinese": "chi_sim", "zh-tw": "chi_tra", "zh_tw": "chi_tra", "zh-hant": "chi_tra", "ja": "jpn",
    "jp": "jpn", "japanese": "jpn", "ko": "kor", "korean": "kor", "ar": "ara", "arabic": "ara", "he": "heb",
    "iw": "heb", "hebrew": "heb", "hi": "hin", "hindi": "hin", "fa": "fas", "per": "fas", "persian": "fas",
    "ur": "urd", "bn": "ben", "ta": "tam", "te": "tel", "kn": "kan", "ml": "mal", "mr": "mar", "gu": "guj",
    "pa": "pan", "ne": "nep", "si": "sin", "th": "tha", "thai": "tha", "vi": "vie", "vietnamese": "vie",
    "id": "ind", "indonesian": "ind", "ms": "msa", "may": "msa", "tl": "fil", "fil": "fil", "sw": "swa",
    "af": "afr", "am": "amh", "lo": "lao", "km": "khm", "my": "mya", "bur": "mya", "mn": "mon", "la": "lat",
    "fo": "fao", "lb": "ltz", "yi": "yid", "yo": "yor", "eo": "epo", "oc": "oci", "co": "cos", "br": "bre",
    "gd": "gla", "fy": "fry", "jv": "jav", "su": "sun", "ceb": "ceb", "ps": "pus", "sd": "snd", "ug": "uig",
    "tg": "tgk", "tt": "tat", "ky": "kir", "bo": "bod", "tib": "bod", "dz": "dzo", "dv": "div", "ti": "tir",
    "to": "ton", "qu": "que", "ht": "hat", "iu": "iku", "sa": "san", "or": "ori", "as": "asm", "chr": "chr",
    "syr": "syr", "bs": "bos", "chi": "chi_sim",
}


def normalize_languages(values: Any) -> tuple[list[str], list[str]]:
    """Tesseract language codes from user input: ["eng", "nor"], "eng+nor", "en, de" ... -> (codes, warnings)."""
    if values is None:
        items: list[str] = []
    elif isinstance(values, str):
        items = [values]
    elif isinstance(values, list):
        items = [str(v) for v in values if isinstance(v, (str, int))]
    else:
        items = []
    codes: list[str] = []
    warnings: list[str] = []
    for item in items:
        for part in re.split(r"[+,;\s]+", item.strip()):
            if not part:
                continue
            key = part.strip().lower()
            code = key if key in TESSERACT_LANGUAGES else LANGUAGE_ALIASES.get(key)
            if code is None:
                warnings.append(f"Unknown OCR language {part!r} ignored (use Tesseract codes such as 'eng', 'nor', 'deu').")
                continue
            if code not in codes:
                codes.append(code)
    if not codes:
        codes = ["eng"]
    if len(codes) > 5:
        warnings.append(f"Using the first 5 OCR languages ({'+'.join(codes[:5])}); more languages make OCR slower and less accurate.")
        codes = codes[:5]
    return codes, warnings


# -- Tesseract discovery and language provisioning (main process) ----------------------------------------


@dataclass
class OcrSetup:
    available: bool
    tesseract_cmd: str | None = None
    version: str | None = None
    languages: list[str] = field(default_factory=lambda: ["eng"])
    tessdata_dir: str | None = None  # run-local folder when languages were downloaded, else Tesseract's default
    installed: list[str] = field(default_factory=list)
    downloaded: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def lang_arg(self) -> str:
        return "+".join(self.languages)

    def as_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "version": self.version,
            "languages": self.languages,
            "downloadedLanguages": self.downloaded,
        }


def _no_window_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def find_tesseract() -> str | None:
    configured = os.environ.get("TESSERACT_CMD")
    if configured and Path(configured).exists():
        return configured
    return shutil.which("tesseract")


def _run(cmd: list[str], timeout: float = 30) -> str:
    result = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        creationflags=_no_window_flags(), check=False,
    )
    return (result.stdout or "") + "\n" + (result.stderr or "")


def parse_list_langs(output: str) -> tuple[str | None, list[str]]:
    """(tessdata dir, languages) from `tesseract --list-langs`."""
    folder = None
    match = re.search(r'available languages in "([^"]+)"', output)
    if match:
        folder = match.group(1)
    langs: list[str] = []
    for line in output.splitlines():
        line = line.strip()
        if re.fullmatch(r"[a-z]{3}(?:_[a-z]+)*", line):
            langs.append(line)
    return folder, langs


Downloader = Callable[[str, int], Awaitable[bytes]]


async def prepare_ocr(requested: list[str], download: Downloader | None, work_dir: Path) -> OcrSetup:
    """Find Tesseract, check the requested languages and download missing ones."""
    cmd = find_tesseract()
    if not cmd:
        return OcrSetup(available=False, warnings=["Tesseract OCR is not installed here: pages that need OCR are returned without text."])
    try:
        version_out = _run([cmd, "--version"])
        langs_out = _run([cmd, "--list-langs"])
    except (OSError, subprocess.SubprocessError) as exc:
        return OcrSetup(available=False, warnings=[f"Tesseract OCR could not be started ({exc}); OCR is disabled for this run."])
    version_match = re.search(r"tesseract\s+v?([\d.]+\S*)", version_out, re.IGNORECASE)
    tessdata, installed = parse_list_langs(langs_out)
    setup = OcrSetup(available=True, tesseract_cmd=cmd, version=version_match.group(1) if version_match else None, installed=installed)

    missing = [lang for lang in requested if lang not in installed]
    usable = [lang for lang in requested if lang in installed]
    if missing:
        local = work_dir / "tessdata"
        local.mkdir(parents=True, exist_ok=True)
        for lang in missing:
            if download is None:
                setup.warnings.append(f"OCR language '{lang}' is not installed and cannot be downloaded here; it is skipped.")
                continue
            try:
                data = await download(TESSDATA_URL.format(lang=lang), MAX_TRAINEDDATA_BYTES)
            except Exception as exc:  # noqa: BLE001 - any failure only drops this language
                setup.warnings.append(f"Could not download OCR language '{lang}' ({exc}); it is skipped.")
                continue
            if len(data) < 10_000:
                setup.warnings.append(f"Downloaded OCR language '{lang}' looks invalid; it is skipped.")
                continue
            (local / f"{lang}.traineddata").write_bytes(data)
            setup.downloaded.append(lang)
            usable.append(lang)
        if setup.downloaded:
            # Tesseract reads all languages of one call from a single folder: add the installed ones we use.
            for lang in usable:
                target = local / f"{lang}.traineddata"
                if target.exists() or not tessdata:
                    continue
                source = Path(tessdata) / f"{lang}.traineddata"
                if source.exists():
                    try:
                        os.symlink(source, target)
                    except OSError:
                        shutil.copyfile(source, target)
            setup.tessdata_dir = str(local)
    ordered = [lang for lang in requested if lang in usable]
    if not ordered:
        fallback = "eng" if "eng" in installed else (installed[0] if installed else "eng")
        setup.warnings.append(f"None of the requested OCR languages are available; using '{fallback}'.")
        ordered = [fallback]
    setup.languages = ordered
    return setup


# -- OCR engine (runs inside the extraction worker) ---------------------------------------------------------


@dataclass
class OcrWord:
    text: str
    conf: float
    left: int
    top: int
    width: int
    height: int
    block: int
    par: int
    line: int


@dataclass
class OcrResult:
    words: list[OcrWord]
    width: int
    height: int

    @property
    def confidence(self) -> float | None:
        scored = [(w.conf, len(w.text)) for w in self.words if w.conf >= 0]
        total = sum(n for _, n in scored)
        if not total:
            return None
        return round(sum(c * n for c, n in scored) / total, 1)


class OcrError(Exception):
    """OCR of one page failed (timeout, engine error); the page is kept without text."""


class TesseractEngine:
    def __init__(self, cmd: str, lang: str, tessdata_dir: str | None = None, timeout_s: float = 180.0) -> None:
        self.cmd = cmd
        self.lang = lang
        self.tessdata_dir = tessdata_dir
        self.timeout_s = timeout_s
        self.available = True

    def recognize(self, image: Any) -> OcrResult:
        import pytesseract

        pytesseract.pytesseract.tesseract_cmd = self.cmd
        if self.tessdata_dir:
            os.environ["TESSDATA_PREFIX"] = self.tessdata_dir
        try:
            data = pytesseract.image_to_data(
                image, lang=self.lang, config="--psm 3", output_type=pytesseract.Output.DICT, timeout=self.timeout_s
            )
        except RuntimeError as exc:  # pytesseract raises RuntimeError on timeout
            raise OcrError(f"OCR timed out after {int(self.timeout_s)} s") from exc
        except Exception as exc:  # noqa: BLE001 - TesseractError and friends
            raise OcrError(f"OCR failed: {str(exc).strip()[:200]}") from exc
        words: list[OcrWord] = []
        for i, text in enumerate(data.get("text", [])):
            text = (text or "").strip()
            try:
                conf = float(data["conf"][i])
            except (TypeError, ValueError):
                conf = -1.0
            if not text or conf < 0:
                continue
            words.append(
                OcrWord(
                    text, conf, int(data["left"][i]), int(data["top"][i]), int(data["width"][i]), int(data["height"][i]),
                    int(data["block_num"][i]), int(data["par_num"][i]), int(data["line_num"][i]),
                )
            )
        return OcrResult(words, image.width, image.height)


class UnavailableEngine:
    available = False

    def recognize(self, image: Any) -> OcrResult:  # pragma: no cover - never called when unavailable
        raise OcrError("OCR is not available")


_OCR_BULLET = re.compile(r"^[•·▪■●◦‣\-–*]\s+")
_OCR_NUMBERED = re.compile(r"^(\d{1,3})[.)]\s+")


def ocr_to_blocks(result: OcrResult) -> list[Block]:
    """Paragraphs (and a few headings/list items) from Tesseract's block/paragraph/line structure."""
    if not result.words:
        return []
    heights = [w.height for w in result.words if w.height > 0]
    median_height = statistics.median(heights) if heights else 0
    paragraphs: dict[tuple[int, int], dict[int, list[OcrWord]]] = {}
    order: list[tuple[int, int]] = []
    for word in result.words:
        key = (word.block, word.par)
        if key not in paragraphs:
            paragraphs[key] = {}
            order.append(key)
        paragraphs[key].setdefault(word.line, []).append(word)
    blocks: list[Block] = []
    for key in order:
        lines = [sorted(ws, key=lambda w: w.left) for _, ws in sorted(paragraphs[key].items())]
        line_texts = [" ".join(w.text for w in line) for line in lines]
        alnum = sum(ch.isalnum() for t in line_texts for ch in t)
        if alnum < 2:
            continue  # stray marks from pictures, rules or speckles
        text = ""
        for line_text in line_texts:
            if not text:
                text = line_text
            elif text.endswith("-") and len(text) > 1 and text[-2].isalpha() and line_text[:1].islower():
                text = text[:-1] + line_text
            else:
                text += " " + line_text
        text = clean_inline(text)
        para_words = [w for line in lines for w in line]
        para_height = statistics.median([w.height for w in para_words]) if para_words else 0
        top = min(w.top for w in para_words) / max(1, result.height)
        bottom = max(w.top + w.height for w in para_words) / max(1, result.height)
        if (
            median_height
            and len(lines) <= 2
            and len(text.split()) <= 12
            and para_height >= 1.4 * median_height
            and not text.endswith((".", ",", ";"))
        ):
            level = 1 if para_height >= 2.0 * median_height else 2
            blocks.append(Block("heading", text, level=level, top=top, bottom=bottom))
            continue
        bullet = _OCR_BULLET.match(text)
        if bullet:
            blocks.append(Block("list_item", text[bullet.end():], top=top, bottom=bottom))
            continue
        numbered = _OCR_NUMBERED.match(text)
        if numbered and len(text) > numbered.end():
            blocks.append(Block("list_item", text[numbered.end():], marker=f"{numbered.group(1)}.", top=top, bottom=bottom))
            continue
        blocks.append(Block("paragraph", text, top=top, bottom=bottom))
    return blocks


def prepare_image_for_ocr(image: Any, *, max_pixels: int = 30_000_000) -> Any:
    """Grayscale, transparent areas on white, and a sensible resolution for Tesseract."""
    from PIL import Image

    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        background.alpha_composite(rgba)
        image = background
    image = image.convert("L")
    width, height = image.size
    pixels = width * height
    if pixels > max_pixels:
        scale = (max_pixels / pixels) ** 0.5
        image = image.resize((max(1, int(width * scale)), max(1, int(height * scale))), Image.Resampling.LANCZOS)
    elif max(width, height) < 1400:
        # Screenshots and phone photos of small text: upscale so glyphs are tall enough for Tesseract.
        scale = min(3.0, 2000 / max(1, max(width, height)))
        image = image.resize((int(width * scale), int(height * scale)), Image.Resampling.LANCZOS)
    return image
