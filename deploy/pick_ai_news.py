"""Pick the topic for the "AI Watch" Short (made on AI_DAYS only, default Tue + Fri).

AI_MODE=history (default): the next untold story from AI history, from the list below (each one is well documented
on Wikipedia, so the accuracy checks have solid sources). AI_MODE=news: the old behaviour described next.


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
# Every line ends in "- AI history" so the video lands in the AI series/playlist. Order = posting order.
HISTORY_TOPICS = [
    "Deep Blue beats world chess champion Garry Kasparov in 1997 - AI history",
    "OpenAI Five beats Dota 2 world champions OG in 2019 - AI history",
    "The Mechanical Turk, the fake chess-playing machine of 1770 - AI history",
    "AlphaGo defeats Lee Sedol at Go in 2016 and the famous Move 37 - AI history",
    "Microsoft's Tay chatbot, shut down within a day of launch in 2016 - AI history",
    "DeepMind's DQN agent that learned to play Atari games in 2013 - AI history",
    "ELIZA, the 1966 chatbot people confided their secrets to - AI history",
    "IBM Watson wins Jeopardy! against Ken Jennings and Brad Rutter in 2011 - AI history",
    "AlphaStar reaches Grandmaster level in StarCraft II in 2019 - AI history",
    "Alan Turing's imitation game of 1950, the Turing test - AI history",
    "The 1956 Dartmouth workshop where the name artificial intelligence was coined - AI history",
    "TD-Gammon, the 1992 program that taught itself backgammon - AI history",
    "Chinook, the program that solved the game of checkers - AI history",
    "Frank Rosenblatt's Perceptron machine of 1958 - AI history",
    "Shakey, the first robot that could reason about its own actions - AI history",
    "AlexNet wins ImageNet in 2012 and starts the deep learning boom - AI history",
    "Libratus beats top poker professionals in 2017 - AI history",
    "AlphaZero teaches itself chess, shogi and Go in 2017 - AI history",
    "The AI winters, when funding for artificial intelligence collapsed - AI history",
    "Stanley, the self-driving car that won the 2005 DARPA Grand Challenge - AI history",
    "Arthur Samuel's checkers program and the birth of the term machine learning - AI history",
    "AlphaFold cracks protein structure prediction at CASP14 in 2020 - AI history",
    "Attention Is All You Need, the 2017 paper behind the transformer - AI history",
    "MYCIN, the 1970s expert system that diagnosed blood infections - AI history",
    "The Lighthill report of 1973 that froze AI research in Britain - AI history",
    "Japan's Fifth Generation Computer project of the 1980s - AI history",
    "Kismet, the MIT robot built to show emotions - AI history",
    "Honda's ASIMO humanoid robot - AI history",
    "Siri's launch on the iPhone 4S in 2011 - AI history",
    "The launch of ChatGPT in November 2022 - AI history",
]


def pick_history() -> int:
    """Next AI-history topic not made yet (failed attempts and AI_NEWS_EXCLUDE are skipped too)."""
    done: set[str] = set()
    try:
        c = sqlite3.connect(f"file:{ROOT / 'data' / 'history.db'}?mode=ro", uri=True)
        done = {r[0] for r in c.execute("SELECT topic FROM videos WHERE topic IS NOT NULL")}
    except Exception:
        pass
    done |= {t for t in (os.getenv("AI_NEWS_EXCLUDE") or "").split(" || ") if t}
    left = [t for t in HISTORY_TOPICS if t not in done]
    if not left:  # the fixed list is used up: ask the LLM for the next well-documented AI-history story
        try:
            from purffle_shorts import wiki
            s = Settings.from_env()
            used = [t for t in done if t.endswith("- AI history")]
            data = LLM(s).complete_json(
                "You plan topics for a YouTube Shorts channel. Reply with one JSON object only.",
                "Suggest ONE famous, well-documented story from the history of artificial intelligence, computing or "
                "robotics (before 2023) that has its own English Wikipedia article and a surprising hook. Not any of: "
                + "; ".join(used)[:5000] + '\nReturn JSON: {"topic": "<subject>: <hook, max 90 characters>"}', {})
            cand = " ".join(str((data or {}).get("topic") or "").split()).strip('"')
            if cand and wiki.lookup(cand)[0]:
                left = [f"{cand} - AI history"]
        except Exception as e:
            log.warning("AI history: could not plan a new topic (%s)", e)
    if not left:
        log.warning("AI history: no topic left - add more to HISTORY_TOPICS in deploy/pick_ai_news.py")
        return 1
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(left[0] + "\n", encoding="utf-8")
    log.info("AI history topic: %s  (%d left after this one)", left[0], len(left) - 1)
    return 0
log = logging.getLogger("purffle")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
    os.chdir(ROOT)
    load_env()
    OUT.unlink(missing_ok=True)
    if (os.getenv("AI_MODE") or "history").strip().lower() == "history":
        return pick_history()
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
