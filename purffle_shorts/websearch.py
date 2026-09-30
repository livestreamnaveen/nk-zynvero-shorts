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


def search(query: str, settings: Settings) -> str:
    """Return a compact block of facts about `query`, or "" if search is off or fails."""
    if not (settings.web_search and settings.ollama_api_key and query.strip()):
        return ""
    try:
        r = http().post(URL, timeout=25,
                        headers={"Authorization": f"Bearer {settings.ollama_api_key}"},
                        json={"query": query[:300], "max_results": settings.web_search_results})
        if r.status_code != 200:
            log.warning("Web search failed (HTTP %d); writing without it", r.status_code)
            return ""
        results = r.json().get("results") or []
    except Exception as e:
        log.warning("Web search failed (%s); writing without it", type(e).__name__)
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
