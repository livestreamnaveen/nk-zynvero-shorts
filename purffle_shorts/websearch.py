"""Live facts for the script writer via Ollama's web search API (free tier, needs OLLAMA_API_KEY).

The code does the search, not the LLM: results are passed to the script prompt as background
information, so small local models write from current facts instead of memory.
Any failure returns "" and the video is made exactly as before.
"""

from __future__ import annotations

import logging
import re

from .config import Settings
from .utils import http

log = logging.getLogger("purffle")

URL = "https://ollama.com/api/web_search"
LAST_SOURCES: list[tuple[str, str]] = []   # (title, url) of the most recent search, for "Sources:" in descriptions


def _clean(text: str) -> str:
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)          # markdown images
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)       # markdown links -> text
    text = re.sub(r"[#*_>`|]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


LOW_QUALITY = ("ancient-origins.net", "ancientpages.com", "ancient-code.com", "gaia.com", "quora.com", "pinterest.",
               "speakingtree.in", "indianastrology.com", "astroyogi.com", "astrosage.com", "boldsky.com",
               "historicmysteries.com", "mysteriousuniverse.org", "thoughtco.com/conspiracy")


def search(query: str, settings: Settings) -> str:
    """Return a compact block of facts about `query`, or "" if search is off or fails."""
    if not (settings.web_search and settings.ollama_api_key and query.strip()):
        return ""
    results, last = None, ""
    for attempt in range(2):  # the search API sometimes times out once; a second try usually works
        try:
            r = http().post(URL, timeout=35,
                            headers={"Authorization": f"Bearer {settings.ollama_api_key}"},
                            json={"query": query[:300], "max_results": settings.web_search_results})
            if r.status_code == 200:
                results = r.json().get("results") or []
                break
            last = f"HTTP {r.status_code}"
            if r.status_code in (401, 402, 403):
                break
        except Exception as e:
            last = type(e).__name__
        if attempt == 0:
            import time
            time.sleep(5)
    if results is None:
        log.warning("Web search failed (%s); writing without it", last)
        return ""
    # drop sites known for speculation / pseudo-history / user posts, so they never become a "source"
    results = [r for r in results if not any(b in str(r.get("url", "")).lower() for b in LOW_QUALITY)]
    if not results:
        log.warning("Web search: only low-quality sites found for %r; writing without them", query[:60])
        return ""
    per = max(300, settings.web_search_chars // max(1, len(results)))
    blocks = []
    global LAST_SOURCES
    LAST_SOURCES = [(_clean(str(r.get("title", ""))), str(r.get("url", ""))) for r in results if r.get("url")]
    for res in results:
        title = _clean(str(res.get("title", "")))
        body = _clean(str(res.get("content", "")))[:per]
        if body:
            blocks.append(f"- {title}: {body}" if title else f"- {body}")
    ctx = "\n".join(blocks)
    if ctx:
        log.info("Web search: %d result(s) for %r", len(blocks), query[:80])
    return ctx
