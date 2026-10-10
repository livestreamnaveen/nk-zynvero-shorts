"""Part 2 by demand: when a Short has already done well (PART2_MIN_VIEWS views, default 500), queue ONE follow-up
("Part 2") for today, on a different, well-documented angle of the same subject. Automatic "(Part 1)" Shorts are off
because viewers skip unfinished stories; a follow-up on a proven hit reaches the people who liked it.

At most one per day. Each hit gets one follow-up (remembered in history.db). Costs ~1 YouTube quota unit per 50 videos.
Any failure leaves everything unchanged and the daily run carries on normally.
"""
from __future__ import annotations

import logging
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from purffle_shorts import series, wiki, youtube  # noqa: E402
from purffle_shorts.config import Settings, load_env  # noqa: E402
from purffle_shorts.history import History  # noqa: E402
from purffle_shorts.llm import LLM  # noqa: E402

log = logging.getLogger("purffle")


def base_title(t: str) -> str:
    t = re.sub(r"#\w+", "", t or "")
    t = re.sub(r"\s*\|.*$", "", t)                      # "| Temple Mysteries #4"
    t = re.sub(r"\s*\(Part \d\)\s*", " ", t)
    return " ".join(t.split()).strip()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
    os.chdir(ROOT)
    load_env()
    s = Settings.from_env()
    min_views = int(os.getenv("PART2_MIN_VIEWS") or 500)
    hist = History(s.data_path / "history.db")
    today = date.today().isoformat()
    if hist.topic_used(f"part2day:{today}"):
        log.info("Part 2 by demand: already queued one today")
        return 0
    now = datetime.now(timezone.utc)
    recs = []
    for r in hist.recent(300):
        if not r.get("youtube_id") or r.get("status") not in ("uploaded", "scheduled") or r.get("style") == "long":
            continue
        if r.get("series") not in series.PILLARS or "(Part" in (r.get("title") or "") or \
                (r.get("subject") or "").startswith("Part 2 of "):
            continue
        if hist.topic_used(f"part2:{r['youtube_id']}"):
            continue
        try:
            when = datetime.fromisoformat((r.get("publish_at") or r.get("uploaded_at") or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        if now - when < timedelta(hours=36):  # give YouTube time to show it to people
            continue
        recs.append(r)
    if not recs:
        log.info("Part 2 by demand: no candidates")
        return 0
    yt = youtube.service(s, interactive=False)
    views: dict[str, int] = {}
    ids = [r["youtube_id"] for r in recs]
    for i in range(0, len(ids), 50):
        resp = yt.videos().list(part="statistics", id=",".join(ids[i:i + 50])).execute()
        for it in resp.get("items", []):
            views[it["id"]] = int(it.get("statistics", {}).get("viewCount", 0))
    hits = sorted((r for r in recs if views.get(r["youtube_id"], 0) >= min_views),
                  key=lambda r: views[r["youtube_id"]], reverse=True)
    if not hits:
        log.info("Part 2 by demand: no Short has %d+ views yet", min_views)
        return 0
    llm = LLM(s)
    for r in hits[:3]:
        title = base_title(r.get("title") or "")
        subject = r.get("subject") or r.get("topic") or title
        wtxt, _ = wiki.lookup(subject, max_chars=6000)
        if not wtxt:
            continue
        try:
            data = llm.complete_json(
                "You plan YouTube Shorts. Reply with a single JSON object and nothing else.",
                f"A Short titled \"{title}\" (topic: {subject}) got {views[r['youtube_id']]} views. Plan its Part 2: a "
                f"DIFFERENT surprising angle of the same subject that this Wikipedia text documents (not repeating "
                f"the first video's main point, no speculation, no fringe theories, no numbers that are not in the "
                f"text).\nWikipedia:\n{wtxt[:5000]}\n\nReturn JSON: {{\"topic\": \"<subject>: <the new angle, max 140 "
                f"characters>\", \"quote\": \"<one sentence copied EXACTLY from the Wikipedia text that documents "
                f"this angle>\"}}", {})
        except Exception as e:
            log.warning("Part 2 by demand: LLM failed (%s)", e)
            return 0
        topic = " ".join(str((data or {}).get("topic") or "").split())
        quote = " ".join(str((data or {}).get("quote") or "").split()).strip(' ."')
        if len(topic) < 20 or len(quote) < 30 or quote[:60].lower() not in " ".join(wtxt.split()).lower():
            log.info("Part 2 by demand: angle for %s not backed by Wikipedia; trying the next hit", title)
            continue
        topic = f"{topic} (documented: {quote[:200]})"
        line = series.queue_part2(s.topics_file, title, topic, when=date.today())
        hist.mark_topic(f"part2:{r['youtube_id']}")
        hist.mark_topic(f"part2day:{today}")
        log.info("Part 2 by demand: %s (%d views) -> %s", title, views[r["youtube_id"]], line)
        return 0
    log.info("Part 2 by demand: no documented follow-up angle found")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
