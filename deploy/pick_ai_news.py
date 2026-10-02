"""Pick today's AI news story for the daily "AI Watch" Short.

Searches the web for the last few days of AI news (Ollama web search), asks the script LLM to pick ONE confirmed,
significant story (a security breach/leak involving AI, a major launch, a record, a big company decision...) that
the channel has not covered yet, and writes it to data/ai_news_topic.txt. Prints nothing useful on failure: the
daily run then simply makes its normal videos.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from purffle_shorts import websearch  # noqa: E402
from purffle_shorts.config import Settings, load_env  # noqa: E402
from purffle_shorts.llm import LLM  # noqa: E402

QUERIES = ["artificial intelligence news today", "AI data breach security incident this week",
           "AI model launch announced this week", "biggest AI news this week"]
OUT = ROOT / "data" / "ai_news_topic.txt"
log = logging.getLogger("purffle")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
    os.chdir(ROOT)
    load_env()
    s = Settings.from_env()
    s.web_search_results, s.web_search_chars = 5, 3000
    OUT.unlink(missing_ok=True)
    news = "\n".join(filter(None, (websearch.search(q, s) for q in QUERIES)))
    if len(news) < 300:
        log.error("AI news: not enough search results; no AI video today")
        return 1
    recent = []
    try:
        c = sqlite3.connect(f"file:{ROOT / 'data' / 'history.db'}?mode=ro", uri=True)
        recent = [r[0] for r in c.execute("SELECT title FROM videos ORDER BY id DESC LIMIT 60")]
    except Exception:
        pass
    tried = [t for t in (os.getenv("AI_NEWS_EXCLUDE") or "").split(" || ") if t]
    recent = tried + recent
    system = "You pick the daily AI news story for a YouTube Shorts channel. Reply with a single JSON object only."
    user = f"""Today is {date.today():%d %B %Y}. AI news search results:
{news[:10000]}

Already covered or rejected (pick a DIFFERENT story): {"; ".join(recent[:60]) or "none"}

Pick the ONE most important and interesting CONFIRMED artificial-intelligence story from the last 3 days in the
results, for a general audience. Good: a data breach, leak or security incident involving an AI company or AI tool,
a major model or product launch, a record or milestone, a big decision by a major tech company, a surprising
research result. It must be reported as fact in the results (not a rumour, prediction or opinion piece).
Skip: politics, elections, politicians, wars, deaths, crimes by named private individuals, lawsuits still being
argued, layoffs, stock-price speculation, and anything older than about 3 days.
Write the topic as one line, max 200 characters, naming the company/product and the key facts (what happened,
when, and the numbers the results give). Never add a number that is not in the results.
Return JSON: {{"topic": "...", "why": "short reason"}}  (topic "" if nothing qualifies)"""
    try:
        data = LLM(s).complete_json(system, user, {})
    except Exception as e:
        log.error("AI news: LLM failed (%s); no AI video today", e)
        return 1
    topic = " ".join(str((data or {}).get("topic") or "").split())[:240]
    if len(topic) < 25:
        log.warning("AI news: no qualifying story today (%s)", str(data)[:200])
        return 1
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(topic + "\n", encoding="utf-8")
    log.info("AI news topic: %s  (%s)", topic, (data or {}).get("why", ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
