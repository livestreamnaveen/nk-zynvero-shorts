"""Wikipedia as a second, well-edited source for scripts (free, no key). Any failure returns ("", "")."""
from __future__ import annotations

import logging
import re

from .utils import http

log = logging.getLogger("purffle")
API = "https://en.wikipedia.org/w/api.php"


def lookup(query: str, max_chars: int = 3500) -> tuple[str, str]:
    """Best-matching English Wikipedia article for `query` -> (plain-text extract, article URL)."""
    q = re.sub(r"[#|\"]", " ", query or "").strip()[:200]
    if not q:
        return "", ""
    try:
        r = http().get(API, timeout=20, params={"action": "query", "list": "search", "srsearch": q,
                                                "srlimit": 1, "format": "json"})
        hits = r.json().get("query", {}).get("search", [])
        if not hits:
            return "", ""
        title = hits[0]["title"]
        r = http().get(API, timeout=20, params={"action": "query", "prop": "extracts", "explaintext": 1,
                                                "titles": title, "format": "json", "redirects": 1})
        page = next(iter(r.json().get("query", {}).get("pages", {}).values()), {})
        text = re.sub(r"\n{2,}", "\n", page.get("extract") or "")
        text = re.sub(r"==+ *(See also|References|External links|Further reading|Notes)[\s\S]*", "", text).strip()
        if not text:
            return "", ""
        url = "https://en.wikipedia.org/wiki/" + title.replace(" ", "_")
        log.info("Wikipedia: %s (%d chars)", title, len(text))
        return f"- Wikipedia, {title}: {text[:max_chars]}", url
    except Exception as e:
        log.warning("Wikipedia lookup failed (%s)", type(e).__name__)
        return "", ""
