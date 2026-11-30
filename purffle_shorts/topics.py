"""Where video ideas come from. Mix sources with TOPIC_SOURCES, optionally weighted:
TOPIC_SOURCES=niche:4,trending:1,wikipedia:1

  niche      the AI picks a fresh, specific topic inside one of your NICHES (default)
  trending   today's Google Trends searches for TRENDS_GEO (tragedies and elections are skipped)
  wikipedia  "On this day" historical events
  reddit     r/todayilearned top posts of the day
  file       your own list: one topic per line in topics.txt (each used once)
"""

from __future__ import annotations

import logging
import random
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .config import Settings
from .history import History
from .utils import http, raise_for_status

log = logging.getLogger("purffle")

SENSITIVE = re.compile(
    r"\b(dies|died|dead|deadl\w*|deaths?|kill\w*|fatal\w*|casualt\w*|perish\w*|drown\w*|tragedy|tragedies|disasters?|murder\w*|shooting|shot|crash\w*|funeral|obituary|suicide|attack\w*|"
    r"wars?|bomb\w*|hostage|victims?|arrested|charged|rape|abuse|massacre|genocide|terror\w*|assassinat\w*|coup|"
    r"elect\w*|ballot|campaign|president|prime minister|parliament)\b", re.I)


@dataclass
class Topic:
    subject: str
    source: str
    key: str = ""
    context: str = ""


def _weighted_sources(settings: Settings) -> list[tuple[str, float]]:
    out = []
    for item in settings.topic_sources or ["niche"]:
        name, _, w = item.partition(":")
        try:
            weight = float(w) if w else 1.0
        except ValueError:
            weight = 1.0
        out.append((name.strip().lower(), max(0.0, weight)))
    return out or [("niche", 1.0)]


def from_niche(settings: Settings) -> Topic:
    """Pick a niche; series that performed better in the weekly report (series_weights.json) come up more often."""
    niches = settings.niches or ["interesting facts"]
    weights = [1.0] * len(niches)
    try:
        import json
        from .series import SERIES
        w = json.loads(Path("series_weights.json").read_text()) if Path("series_weights.json").exists() else {}
        for i, n in enumerate(niches):
            key = next((k for k, s in SERIES.items() if n in s["niches"]), None)
            weights[i] = float(w.get(key, 1.0)) if key else 1.0
    except Exception as e:
        log.warning("Ignoring series_weights.json: %s", e)
    niche = random.choices(niches, weights=weights, k=1)[0]
    return Topic(niche, "niche", key="")


DATED = re.compile(r"^@(\d{4}-\d{2}-\d{2})\s+(.+)$")


def _today(settings: Settings) -> str:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(settings.timezone)).strftime("%Y-%m-%d") if settings.timezone else \
            datetime.now().strftime("%Y-%m-%d")
    except Exception:
        return datetime.now().strftime("%Y-%m-%d")


_STOP = {"the", "a", "an", "of", "in", "on", "at", "and", "or", "to", "for", "how", "why", "what", "who", "when",
         "where", "did", "does", "do", "is", "was", "can", "it", "its", "this", "that", "with", "from", "by", "s",
         "india", "indian", "temple", "fort", "city", "lake", "game", "games", "gaming", "history", "ancient", "lost",
         "secret", "secrets", "mystery", "mysterious", "legend", "story", "us", "first", "great", "giant", "part"}


def subject_words(text: str) -> set[str]:
    """The named subject of a topic or title: words before ':' (or the first 5 words), minus generic words."""
    t = re.sub(r"\((?:gaming history|archaeology|ancient engineering|lost treasure|mysterious place)\)", "", text or "")
    t = re.sub(r'^Part 2 of "[^"]*":\s*', "", t).replace("\u2019", "'")
    head = re.split(r"[:?|]| - ", t)[0]
    words = re.findall(r"[a-z0-9]+", head.lower().replace("'s", ""))[:6]
    return {w for w in words if w not in _STOP and len(w) > 1}


def recently_made(history: History, days: int = 60) -> list[set[str]]:
    """Subject words of every video that went to YouTube in the last N days (Shorts and long videos)."""
    from datetime import timedelta, timezone
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")[:19]
    out = []
    for r in history.recent(400):
        if r.get("youtube_id") and (r.get("created_at") or "") >= since:
            for txt in (r.get("subject"), r.get("topic"), (r.get("title") or "").replace(" #shorts", "")):
                w = subject_words(txt or "")
                if w:
                    out.append(w)
    return out


def wiki_key(url: str) -> str:
    """'https://en.wikipedia.org/wiki/Sacsayhuam%C3%A1n' -> 'sacsayhuamán' (same article, any spelling of the URL)."""
    from urllib.parse import unquote
    t = unquote(re.split(r"[#?]", url or "")[0].rstrip("/").rsplit("/wiki/", 1)[-1]).replace("_", " ").lower()
    return re.sub(r"[()]", "", t).strip()


def made_wiki_keys(history: History, days: int = 150) -> set[str]:
    """Wikipedia articles behind every video published in the last N days (from the 'Sources:' in descriptions).
    The surest repeat test: 'Mahabalipuram Shore Temple's equinox alignment' and 'Shore Temple' both use the
    article 'Shore Temple', however differently the topic is worded."""
    from datetime import timedelta, timezone
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")[:19]
    keys = set()
    for r in history.recent(600):
        if r.get("youtube_id") and (r.get("created_at") or "") >= since and r.get("style") != "long":
            for u in re.findall(r"https?://en\.wikipedia\.org/wiki/[^\s\]]+", r.get("description") or ""):
                k = wiki_key(u)
                if k:
                    keys.add(k)
    return keys


def is_repeat(subject: str, made: list[set[str]]) -> bool:
    """Same subject as a recent video, e.g. a second Amber Room Short: YouTube shows it to the same people, who swipe."""
    want = subject_words(subject)
    return bool(want) and any(want <= m or (len(want) >= 4 and len(want & m) >= len(want) - 1) for m in made)


def _file_topics(settings: Settings, history: History):
    """Unused topics.txt lines as (subject, key, date). A line "@2026-10-08 topic" waits until that date."""
    p = Path(settings.topics_file)
    if not p.exists():
        return
    made = recently_made(history) if (os.getenv("SKIP_REPEATS") or "true").lower() == "true" else []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key = f"file:{line}"
        if history.topic_used(key):
            continue
        m = DATED.match(line)
        subject = m.group(2).strip() if m else line
        if made and is_repeat(subject, made):
            log.info("Topic skipped (same subject as a video from the last 60 days): %s", subject[:90])
            history.mark_topic(key)  # never offered again
            continue
        if subject.startswith("Part 2 of ") and (os.getenv("PARTS") or "false").lower() != "true":
            continue  # two-part Shorts are switched off (they got far fewer views); leftover part-2 lines are ignored
        yield (subject, key, m.group(1)) if m else (line, key, "")


def due_dated(settings: Settings, history: History) -> Topic | None:
    """A dated topic whose day has come (festivals, anniversaries) is made before anything else."""
    today = _today(settings)
    for subject, key, day in _file_topics(settings, history):
        if day and day <= today:
            return Topic(subject, "file", key=key)
    return None


def _is_festival(subject: str) -> bool:
    from .series import pick_series
    return pick_series(subject, "file") == "festival"


def next_planned(settings: Settings, history: History) -> Topic | None:
    """The earliest FUTURE dated topic (planned and Wikipedia-checked) - used instead of an open-ended niche topic,
    which fails the accuracy checks far more often. Skips lines that already failed once and part-2 lines."""
    today = _today(settings)
    for subject, key, day in sorted(_file_topics(settings, history), key=lambda x: x[2] or "9999"):
        if day and day > today and not subject.startswith("Part 2 of ") and not history.topic_used("fail:" + key) \
                and not _is_festival(subject):  # festivals stay on their own day
            return Topic(subject, "file", key=key)
    return None


def from_file(settings: Settings, history: History) -> Topic | None:
    today = _today(settings)
    for subject, key, day in _file_topics(settings, history):
        if not day or day <= today:
            return Topic(subject, "file", key=key)
    log.info("No unused topics in %s for today", settings.topics_file)
    return None


def from_trends(settings: Settings, history: History) -> Topic | None:
    r = http().get("https://trends.google.com/trending/rss", params={"geo": settings.trends_geo}, timeout=20)
    raise_for_status(r, "Google Trends RSS")
    root = ET.fromstring(r.content)
    ns = {"ht": "https://trends.google.com/trending/rss"}
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        news = [((n.findtext("ht:news_item_title", namespaces=ns) or "") + " — " +
                 (n.findtext("ht:news_item_snippet", namespaces=ns) or "")).strip(" —")
                for n in item.findall("ht:news_item", ns)]
        blob = " ".join([title, *news])
        key = f"trend:{title}"
        if not title or history.topic_used(key) or SENSITIVE.search(blob):
            continue
        return Topic(title, "trending", key=key, context="\n".join(news[:3]))
    return None


def from_wikipedia(settings: Settings, history: History) -> Topic | None:
    today = datetime.now()
    lang = settings.language.split("-")[0]
    url = f"https://{lang}.wikipedia.org/api/rest_v1/feed/onthisday/events/{today:%m}/{today:%d}"
    r = http().get(url, timeout=20)
    raise_for_status(r, "Wikipedia On This Day")
    events = r.json().get("events", [])
    random.shuffle(events)
    for ev in events:
        text, year = ev.get("text", ""), ev.get("year")
        key = f"wiki:{year}:{text[:80]}"
        if not text or history.topic_used(key) or SENSITIVE.search(text):
            continue
        pages = ev.get("pages") or []
        extract = next((p.get("extract", "") for p in pages if p.get("extract")), "")
        return Topic(f"On this day in {year}: {text}", "wikipedia", key=key, context=extract[:1500])
    return None


def from_reddit(settings: Settings, history: History) -> Topic | None:
    # The JSON API now rejects anonymous clients; the public Atom feed still works.
    r = http().get("https://www.reddit.com/r/todayilearned/top/.rss", params={"t": "day"}, timeout=20)
    raise_for_status(r, "Reddit TIL")
    ns = {"a": "http://www.w3.org/2005/Atom"}
    for entry in ET.fromstring(r.content).findall("a:entry", ns):
        raw = (entry.findtext("a:title", default="", namespaces=ns) or "").strip()
        title = re.sub(r"^TIL\s*(that\s*)?", "", raw, flags=re.I).strip(" :-")
        key = f"reddit:{entry.findtext('a:id', default=raw, namespaces=ns)}"
        if not title or history.topic_used(key) or SENSITIVE.search(title):
            continue
        return Topic(title, "reddit", key=key, context=raw)
    return None


def pick_topic(settings: Settings, history: History, explicit: str | None = None,
               source: str | None = None) -> Topic:
    if explicit:
        return Topic(explicit, "manual")
    if settings.offline:
        return Topic("octopus superpowers", "manual")
    if not source:
        try:
            due = due_dated(settings, history)
            if due:
                log.info("Dated topic is due today: %s", due.subject)
                return due
            if (os.getenv("PULL_AHEAD") or "true").lower() == "true":
                ahead = next_planned(settings, history)
                if ahead:
                    log.info("Using the next planned topic early: %s", ahead.subject)
                    return ahead
        except Exception as e:
            log.warning("Could not check dated topics: %s", e)
    choices = [(source, 1.0)] if source else _weighted_sources(settings)
    names, weights = zip(*choices)
    name = random.choices(names, weights=weights, k=1)[0] if sum(weights) > 0 else "niche"
    fetch = {"file": from_file, "trending": from_trends, "wikipedia": from_wikipedia, "reddit": from_reddit}
    if name in fetch:
        try:
            topic = fetch[name](settings, history)
            if topic:
                return topic
            log.info("Topic source '%s' had nothing new; falling back to a niche topic", name)
        except Exception as e:
            log.warning("Topic source '%s' failed (%s); falling back to a niche topic", name, e)
    elif name != "niche":
        log.warning("Unknown topic source '%s'; using niche", name)
    return from_niche(settings)
