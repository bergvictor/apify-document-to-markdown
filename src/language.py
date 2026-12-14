"""Cheap language guess (ISO 639-1) from writing system and common function words. No model, no network.

Covers the major European languages by stop words (with extra care for Norwegian / Danish / Swedish) and
other languages by script. Returns None when the text is too short or the signal is unclear.
"""

from __future__ import annotations

import re
from collections import Counter

_STOPWORDS: dict[str, set[str]] = {
    "en": set("the and of to in is that for it with as was on are be by this from or have an not at which but you all were they their has been".split()),
    "no": set("og i det som er en på til med av for ikke har de å et var jeg den om vi kan skal også fra eller hva hvordan meg deg noe mye etter blir ble enn noen dette være mot".split()),
    "da": set("og i det som er en på til med af for ikke har de at et var jeg den om vi kan skal også fra eller hvad hvordan mig dig noget meget efter bliver blev end nogen dette være mod".split()),
    "sv": set("och i det som är en på till med av för inte har de att ett var jag den om vi kan ska också från eller vad hur mig dig något mycket efter blir blev än någon detta vara mot".split()),
    "de": set("der die und in den von zu das mit sich des auf für ist im dem nicht ein eine als auch es an werden aus er hat dass sie nach wird bei".split()),
    "fr": set("de la le et les des en un une du est que pour qui dans par sur au plus pas ne avec ce il sont ou".split()),
    "es": set("de la que el en y los del se las por un para con no una su al es lo como más pero sus le ya".split()),
    "it": set("di e il la che in un per è del della non una con sono le si da al gli lo come più ma anche".split()),
    "pt": set("de a o que e do da em um para é com não uma os no se na por mais as dos como mas ao ele".split()),
    "nl": set("de en van het een in is dat op te zijn met voor niet aan er die ook als bij of door maar om".split()),
    "fi": set("ja on ei se että oli hän ovat mutta kuin myös tai sekä jos niin kun tämä joka ole olla siitä".split()),
    "pl": set("i w na nie z do się że to jest o jak a od po co ale przez dla tak są lub jego jej oraz".split()),
}
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)
_SCRIPTS = (
    ("ja", re.compile(r"[぀-ヿ]")),
    ("ko", re.compile(r"[가-힯ᄀ-ᇿ]")),
    ("zh", re.compile(r"[一-鿿㐀-䶿]")),
    ("ar", re.compile(r"[؀-ۿݐ-ݿ]")),
    ("he", re.compile(r"[֐-׿]")),
    ("el", re.compile(r"[Ͱ-Ͽ]")),
    ("th", re.compile(r"[฀-๿]")),
    ("hi", re.compile(r"[ऀ-ॿ]")),
    ("cyr", re.compile(r"[Ѐ-ӿ]")),
)


def detect_language(text: str, *, max_chars: int = 20_000) -> str | None:
    sample = text[:max_chars]
    letters = sum(1 for ch in sample if ch.isalpha())
    if letters < 40:
        return None
    for code, pattern in _SCRIPTS:
        count = len(pattern.findall(sample))
        if count / letters < 0.3:
            continue
        if code == "zh" and len(_SCRIPTS[0][1].findall(sample)) > 0.05 * count:
            return "ja"
        if code == "ar" and len(re.findall(r"[پچژگ]", sample)) > 0.01 * count:
            return "fa"
        if code == "cyr":
            if re.search(r"[іїєґ]", sample, re.IGNORECASE):
                return "uk"
            if re.search(r"[ыэъ]", sample, re.IGNORECASE):
                return "ru"
            return None
        return code
    words = [w.lower() for w in _WORD.findall(sample)]
    if len(words) < 12:
        return None
    counts = Counter(words)
    scores = {lang: sum(counts[w] for w in stop) for lang, stop in _STOPWORDS.items()}
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    best, best_score = ranked[0]
    if best_score < 3 or best_score / len(words) < 0.05:
        return None
    lowered = sample.lower()
    if best in ("no", "da", "sv"):
        nordic = {lang: scores[lang] for lang in ("no", "da", "sv")}
        if "ä" in lowered or "ö" in lowered:
            nordic["sv"] += 0.2 * len(words) ** 0.5
        if "æ" in lowered or "ø" in lowered:
            nordic["no"] += 0.1
            nordic["da"] += 0.1
            nordic["sv"] = max(0.0, nordic["sv"] - 0.2 * len(words) ** 0.5)
        best = max(nordic, key=lambda k: nordic[k])
        return best
    runner_up = ranked[1][1]
    if runner_up and best_score < 1.15 * runner_up:
        return None
    return best
