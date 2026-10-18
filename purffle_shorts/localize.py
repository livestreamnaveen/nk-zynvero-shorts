"""Translated titles + descriptions (YouTube "localizations"): a viewer whose YouTube language is Hindi, Telugu,
Spanish... sees the title and the description's opening in their language, and YouTube search can match it.
Pairs with automatic dubbing (same video, audio in their language). One LLM call per video; any problem -> skipped,
the English title/description are always kept as the default."""
from __future__ import annotations

import logging
import os
import re

log = logging.getLogger("purffle")

# YouTube language codes. Hindi/Telugu/Tamil for India (16% of views), then the biggest other Shorts languages.
DEFAULT_LANGS = "hi,te,ta,es,pt,ru"
NAMES = {"hi": "Hindi", "te": "Telugu", "ta": "Tamil", "es": "Spanish", "pt": "Portuguese (Brazil)", "ru": "Russian",
         "bn": "Bengali", "ml": "Malayalam", "id": "Indonesian", "ar": "Arabic", "fr": "French", "de": "German"}


def _digits(s: str) -> list[str]:
    return sorted(re.findall(r"\d+", s))


def build(llm, title: str, blurb: str, rest: str) -> dict:
    """title: the English title (with or without ' #shorts'); blurb: the description's opening paragraph to translate;
    rest: the remainder of the English description (series line, links, sources, credits) kept as-is.
    Returns {lang: {"title": ..., "description": ...}} - possibly empty."""
    if (os.getenv("LOCALIZE") or "true").lower() != "true" or llm is None:
        return {}
    langs = [l.strip() for l in (os.getenv("LOCALIZE_LANGS") or DEFAULT_LANGS).split(",") if l.strip() in NAMES]
    if not langs:
        return {}
    tag = " #shorts" if title.endswith(" #shorts") else ""
    base = title[: -len(tag)] if tag else title
    want = ", ".join(f'"{l}" ({NAMES[l]})' for l in langs)
    user = (f"Translate this YouTube Short's title and description into: {want}.\n"
            f"Title: {base}\nDescription: {blurb}\n\n"
            "Rules: natural, catchy wording a native speaker would use (not word-for-word). Keep names of places, games, "
            "consoles and people recognisable (use the usual local spelling). Keep every number exactly. Title max 70 "
            "characters. No hashtags, no emojis, no quotes around the text. Keep the question at the end of the "
            "description as a question.\n"
            'Return JSON: {"<code>": {"title": "...", "description": "..."}, ...}')
    try:
        data = llm.complete_json("You are a professional translator for YouTube. Reply with a single JSON object.",
                                 user, {})
    except Exception as e:
        log.warning("Translations skipped: %s", str(e)[:120])
        return {}
    out = {}
    for l in langs:
        item = (data or {}).get(l) or {}
        t = " ".join(str(item.get("title") or "").split()).strip(" \"'#")
        d = " ".join(str(item.get("description") or "").split()).strip()
        if not t or not d or len(t) > 90 or t.lower() == base.lower():
            continue
        if _digits(t) != _digits(base) or not set(_digits(d)) <= set(_digits(blurb) + _digits(base)):
            log.info("Translation %s dropped: its numbers don't match the English", l)
            continue
        out[l] = {"title": (t + tag)[:100], "description": (d + ("\n\n" + rest if rest else ""))[:4900]}
    if out:
        log.info("Translated title/description: %s", ", ".join(out))
    return out
