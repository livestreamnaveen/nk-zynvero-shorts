"""Daily gaming-topics refresh (replaces the Mac-only Claude task when running on a server).

Searches the web for the last ~2 days of gaming news (Ollama web search), asks the script LLM (Groq) to pick
7 factual, non-sensitive headlines, and rewrites ONLY the section below the "# === AUTO:" marker in topics.txt.
Your own "MY TOPICS" section is never touched. Any failure leaves topics.txt unchanged.

Run:  purffle_shorts/venv/bin/python deploy/refresh_topics.py
"""
from __future__ import annotations

import logging
import sqlite3
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from purffle_shorts.config import Settings, load_env  # noqa: E402
from purffle_shorts.llm import LLM  # noqa: E402
from purffle_shorts import websearch  # noqa: E402

MARKER = "# === AUTO:"
QUERIES = ["video game news today", "new video game release announced this week",
           "video game trailer reveal this week", "biggest gaming news this week"]
log = logging.getLogger("purffle")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
    import os
    os.chdir(ROOT)
    load_env()
    s = Settings.from_env()
    s.web_search_results, s.web_search_chars = 5, 3000
    news = "\n".join(filter(None, (websearch.search(q, s) for q in QUERIES)))
    if len(news) < 300:
        log.error("Not enough search results; topics.txt left unchanged")
        return 1
    recent = []
    try:
        c = sqlite3.connect(f"file:{ROOT / 'data' / 'history.db'}?mode=ro", uri=True)
        recent = [r[0] for r in c.execute("SELECT title FROM videos ORDER BY id DESC LIMIT 40")]
    except Exception:
        pass
    system = "You pick video-game news topics for YouTube Shorts. Reply with a single JSON object and nothing else."
    user = f"""Today is {date.today():%d %B %Y}. Recent gaming news search results:
{news[:9000]}

Already covered (skip these stories): {"; ".join(recent[:40]) or "none"}

Pick the 7 most interesting, CONFIRMED gaming stories from the results for a general audience: releases, release
dates, reveals, trailers, sales records, review scores, surprising facts, game-to-film/anime adaptations.
Skip: deaths, crimes, lawsuits, layoffs, harassment, politics, rumours and anything not confirmed in the results.
Each topic: one line, max 200 characters, names the game and includes the key facts (date, platforms, numbers).
Return JSON: {{"topics": ["...", "...", ...7 lines]}}"""
    try:
        data = LLM(s).complete_json(system, user, {})
    except Exception as e:
        log.error("LLM failed (%s); topics.txt left unchanged", e)
        return 1
    raw = data.get("topics") or data.get("stories") or data.get("items") or next(
        (v for v in data.values() if isinstance(v, list)), []) if isinstance(data, dict) else data
    topics = []
    for t in raw or []:
        if isinstance(t, dict):  # models sometimes return objects instead of plain lines
            t = t.get("topic") or t.get("headline") or t.get("title") or " ".join(str(v) for v in t.values())
        t = " ".join(str(t).split())
        if len(t) > 240:
            t = t[:237].rsplit(" ", 1)[0]
        if len(t) >= 20:
            topics.append(t)
    topics = topics[:7]
    if not topics:
        log.error("LLM reply had no usable topics: %s", str(data)[:300])
    if len(topics) < 3:
        log.error("Too few usable topics (%d); topics.txt left unchanged", len(topics))
        return 1
    p = ROOT / (s.topics_file or "topics.txt")
    lines = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
    # the gaming section is the AUTO marker that is not the festivals one (festivals sit above it)
    idx = next((i for i, l in enumerate(lines) if l.startswith(MARKER) and not l.startswith("# === AUTO: festivals")), None)
    head = lines[: idx + 1] if idx is not None else lines + [
        f"{MARKER} trending gaming (refreshed daily — everything below this line is replaced) ==="]
    p.write_text("\n".join(head + topics) + "\n", encoding="utf-8")
    log.info("topics.txt refreshed with %d gaming topics:", len(topics))
    for t in topics:
        log.info("  - %s", t)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
