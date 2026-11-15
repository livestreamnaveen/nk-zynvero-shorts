"""Wikipedia as a second, well-edited source for scripts (free, no key). Any failure returns ("", "")."""
from __future__ import annotations

import logging
import re

from .utils import http

log = logging.getLogger("purffle")
API = "https://en.wikipedia.org/w/api.php"
GENERIC = {"lost", "city", "cities", "ancient", "india", "indian", "hidden", "temple", "temples", "mystery", "mysteries",
           "secret", "secrets", "history", "world", "story", "legend", "legends", "year", "years", "old", "what",
           "why", "how", "revealed", "unearthed", "truth", "about", "game", "games", "video", "gaming", "facts",
           "old", "beneath", "inside", "real", "from", "with", "that", "this", "part", "treasure", "treasures",
           "crown", "jewel", "jewels", "gold", "golden", "rumored", "stolen", "never", "found", "great", "giant"}


def lookup(query: str, max_chars: int = 6000) -> tuple[str, str]:
    """Try the full query, then shorter forms: long topic lines ("Kailasa Temple at Ellora: how a whole temple was
    carved...") rarely match a Wikipedia search, but their named subject before the colon does."""
    q = (query or "").replace("\u2019", "'")
    variants = [q]
    head = re.split(r"[:\u2013\u2014|]| - ", q)[0].strip()
    variants.append(head)
    plain = re.sub(r"'s\b", "", head)
    variants.append(plain)
    words = re.sub(r"^(?:(?:why|how|what|who|when|where|did|does|do|is|was|the|a|an)\s+)+", "", plain, flags=re.I).split()
    for n in (3, 2):  # the named subject usually leads: "Konark Sun Temple Hidden Wheel Secrets" -> "Konark Sun Temple"
        if len(words) > n:
            variants.append(" ".join(words[:n]))
    seen = set()
    for v in variants:
        v = v.strip()
        if len(v) < 4 or v.lower() in seen:
            continue
        seen.add(v.lower())
        txt, url = _lookup(v, max_chars, focus=q)
        if txt:
            return txt, url
    return "", ""


_STOP = {"the", "and", "with", "from", "that", "this", "were", "was", "how", "why", "what", "who", "its", "their",
         "into", "without", "ancient", "mystery", "secret", "hidden"}


def _focus_extract(text: str, focus: str, max_chars: int) -> str:
    """Long article: the intro plus the paragraphs that match the video's angle (e.g. 'blocks fitted without mortar'
    -> the Construction section), instead of just the first max_chars (usually history), so the facts the script
    needs are actually in the notes the fact-checkers use."""
    if len(text) <= max_chars:
        return text
    paras = [p.strip() for p in text.split("\n") if p.strip()]
    keys = {w for w in re.findall(r"[a-z]{4,}", (focus or "").lower())} - _STOP
    intro, rest = [], []
    for k, p in enumerate(paras):
        (intro if k < 3 and sum(len(x) for x in intro) < max_chars * 0.3 else rest).append(p)
    def score(p: str) -> float:
        low = p.lower()
        hits = sum(1 for w in keys if w in low)
        nums = len(re.findall(r"\d", p)) / 40  # paragraphs with measurements and dates are worth more
        return hits * 3 + min(nums, 2) + (0 if not p.startswith("=") else -1)
    budget = max_chars - sum(len(p) + 1 for p in intro)
    chosen = []
    for k in sorted(range(len(rest)), key=lambda k: -score(rest[k])):
        if score(rest[k]) <= 0 or len(rest[k]) + 1 > budget:
            continue
        chosen.append(k)
        budget -= len(rest[k]) + 1
    return "\n".join(intro + [rest[k] for k in sorted(chosen)])


def _lookup(query: str, max_chars: int = 3500, focus: str = "") -> tuple[str, str]:
    """Best-matching English Wikipedia article for `query` -> (plain-text extract, article URL)."""
    q = re.sub(r"[#|\"]", " ", query or "").strip()[:200]
    if not q:
        return "", ""
    try:
        r = http().get(API, timeout=20, params={"action": "query", "list": "search", "srsearch": q,
                                                "srlimit": 5, "format": "json"})
        hits = r.json().get("query", {}).get("search", [])
        # only accept an article about the SPECIFIC subject: its title must share a distinctive word with the
        # query (generic words like "lost", "city", "ancient", "India" don't count)
        want = {w.lower() for w in re.findall(r"[A-Za-z]{4,}", q)} - GENERIC
        def _score(t: str) -> int:  # shared words + close spellings; the best-matching result wins
            import difflib
            tw = {w.lower() for w in re.findall(r"[A-Za-z]{4,}", t)} - GENERIC
            return sum(1 for b in want if b in tw or (len(b) >= 6 and any(
                len(a) >= 6 and difflib.SequenceMatcher(None, a, b).ratio() >= 0.75 for a in tw)))
        lead = next((w.lower() for w in re.findall(r"[A-Za-z]{4,}", q) if w.lower() in want), "")
        scored = [(_score(h["title"]) + (0.5 if lead and lead in h["title"].lower() else 0), -k, h["title"])
                  for k, h in enumerate(hits)]  # tie: the subject named first in the topic wins
        best = max(scored) if scored else (0, 0, "")
        title = best[2] if best[0] > 0 else ""
        if not title:
            log.info("Wikipedia: no article specific to %r", q[:60])
            return "", ""
        r = http().get(API, timeout=20, params={"action": "query", "prop": "extracts", "explaintext": 1,
                                                "titles": title, "format": "json", "redirects": 1})
        page = next(iter(r.json().get("query", {}).get("pages", {}).values()), {})
        text = re.sub(r"\n{2,}", "\n", page.get("extract") or "")
        text = re.sub(r"==+ *(See also|References|External links|Further reading|Notes)[\s\S]*", "", text).strip()
        if not text:
            return "", ""
        url = "https://en.wikipedia.org/wiki/" + title.replace(" ", "_")
        log.info("Wikipedia: %s (%d chars)", title, len(text))
        return f"- Wikipedia, {title}: {_focus_extract(text, focus or query, max_chars)[:max_chars]}", url
    except Exception as e:
        log.warning("Wikipedia lookup failed (%s)", type(e).__name__)
        return "", ""


def daily_readers(url: str) -> int:
    """Average daily English-Wikipedia readers of the article at `url` over the last 30 days (-1 if unknown).
    Used as a floor: subjects almost nobody looks up (under ~100 readers a day) got almost no Shorts views."""
    title = (url or "").rsplit("/wiki/", 1)[-1].replace("_", " ")
    if not title:
        return -1
    try:
        r = http().get(API, timeout=20, params={"action": "query", "prop": "pageviews", "pvipdays": 30,
                                                "titles": title, "redirects": 1, "format": "json"})
        page = next(iter(r.json().get("query", {}).get("pages", {}).values()), {})
        days = [v for v in (page.get("pageviews") or {}).values() if v is not None]
        return round(sum(days) / len(days)) if days else -1
    except Exception as e:
        log.warning("Wikipedia pageviews failed (%s)", type(e).__name__)
        return -1
