"""Automatic Indian festival topics (runs daily in the GitHub workflow, before the videos).

1. Web-searches the festivals of India for this month and next (Ollama web search).
2. Groq picks the major festivals falling 3-21 days from today, with their confirmed dates, and writes
   2 mystery-angle topics for each.
3. Adds them to the "# === AUTO: festivals" section of topics.txt as dated lines, e.g.
       @2026-10-06 Why Navratri lasts nine nights ...
   A dated line waits until its date and is then made before anything else, so each festival gets
   videos 3-6 days before the day itself (when people search for it).
Festivals already planned are remembered as "# planned: <slug>-<year>" lines, so nothing repeats.
Lines older than 45 days are cleaned up. Any failure leaves topics.txt unchanged.

Run:  python deploy/refresh_festivals.py
"""
from __future__ import annotations

import logging
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from purffle_shorts.config import Settings, load_env  # noqa: E402
from purffle_shorts.llm import LLM  # noqa: E402
from purffle_shorts import websearch  # noqa: E402

log = logging.getLogger("purffle")
FEST = "# === AUTO: festivals"
FEST_HEADER = ("# === AUTO: festivals (added automatically before each Indian festival; "
               "@date = made on/after that day) ===")
AUTO = "# === AUTO:"
DATED = re.compile(r"^@(\d{4}-\d{2}-\d{2})\s+")
PLANNED = re.compile(r"^# planned: (\S+)")
MIN_AHEAD, MAX_AHEAD, LEAD_DAYS = 3, 21, (6, 4)   # plan festivals 3-21 days out; videos 6 and 4 days before


def today_ist() -> date:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(os.getenv("TIMEZONE") or "Asia/Kolkata")).date()
    except Exception:
        return date.today()


def split_sections(lines: list[str]) -> tuple[list[str], list[str], list[str]]:
    """-> (before festival section, festival section body, from the next AUTO marker onwards)."""
    fi = next((i for i, l in enumerate(lines) if l.startswith(FEST)), None)
    if fi is None:
        ai = next((i for i, l in enumerate(lines) if l.startswith(AUTO)), len(lines))
        return lines[:ai], [], lines[ai:]
    nxt = next((i for i in range(fi + 1, len(lines)) if lines[i].startswith(AUTO)), len(lines))
    return lines[:fi], lines[fi + 1:nxt], lines[nxt:]


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
    os.chdir(ROOT)
    load_env()
    s = Settings.from_env()
    s.web_search_results, s.web_search_chars = 5, 3000
    p = ROOT / (s.topics_file or "topics.txt")
    lines = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
    head, body, tail = split_sections(lines)
    today = today_ist()

    # keep planned markers + dated lines that are recent/future; drop anything older than 45 days
    keep, planned = [], set()
    for l in body:
        m, d = PLANNED.match(l), DATED.match(l)
        if m:
            planned.add(m.group(1)); keep.append(l)
        elif d:
            if date.fromisoformat(d.group(1)) >= today - timedelta(days=45):
                keep.append(l)
        elif l.strip():
            keep.append(l)
    # festivals hand-planned in MY TOPICS also count (avoid duplicates)
    planned |= {m.group(1) for l in head for m in [PLANNED.match(l)] if m}

    this_m, next_m = today.strftime("%B %Y"), (today.replace(day=1) + timedelta(days=32)).strftime("%B %Y")
    queries = [f"Hindu festivals {this_m} dates India", f"Indian festivals {next_m} dates list",
               f"festival calendar India {this_m} {next_m}"]
    news = "\n".join(filter(None, (websearch.search(q, s) for q in queries)))
    if len(news) < 300:
        log.error("Not enough search results; festival topics unchanged")
        return 1

    lo, hi = today + timedelta(days=MIN_AHEAD), today + timedelta(days=MAX_AHEAD)
    system = "You plan YouTube Shorts about Indian festivals. Reply with a single JSON object and nothing else."
    user = f"""Today is {today:%d %B %Y}. Search results about upcoming festivals in India:
{news[:9000]}

Already planned (skip): {", ".join(sorted(planned)) or "none"}

List the MAJOR festivals celebrated in India whose main day falls between {lo:%d %B %Y} and {hi:%d %B %Y}
(pan-Indian festivals and big regional ones, e.g. Navratri, Durga Puja, Dussehra, Diwali, Chhath, Guru Nanak
Jayanti, Christmas, Makar Sankranti, Pongal, Holi, Ganesh Chaturthi, Onam, Janmashtami, Maha Shivaratri, Eid).
Use ONLY dates stated in the search results; skip a festival if its date is not clearly given.
For each festival write 2 video topics for a general audience, each built around one surprising, lesser-known
or hidden detail (origin legend, a unique regional celebration, a temple or place linked to it, a hidden meaning
behind a ritual, a record). Factual, respectful, non-political, no rumours. One line each, max 200 characters,
naming the festival and the specific detail.
Return JSON: {{"festivals": [{{"name": "Diwali", "slug": "diwali", "date": "YYYY-MM-DD", "topics": ["...", "..."]}}]}}
Return an empty list if none qualify."""
    try:
        data = LLM(s).complete_json(system, user, {})
    except Exception as e:
        log.error("LLM failed (%s); festival topics unchanged", e)
        return 1

    added = []
    for f in (data.get("festivals") or [])[:4]:
        try:
            day = date.fromisoformat(str(f.get("date", ""))[:10])
        except ValueError:
            continue
        slug = re.sub(r"[^a-z0-9]+", "-", str(f.get("slug") or f.get("name") or "").lower()).strip("-")
        key = f"{slug}-{day.year}"
        topics = [str(t).strip().replace("\n", " ") for t in (f.get("topics") or []) if 20 <= len(str(t).strip()) <= 240]
        if not slug or key in planned or not (lo <= day <= hi) or not topics:
            continue
        # double-check the date with a dedicated search: the day and month must appear together in the results
        check = websearch.search(f"{f.get('name')} {day.year} date", s)
        pats = [rf"\b{day.day}(st|nd|rd|th)?\s+{day:%B}", rf"{day:%B}\s+{day.day}(st|nd|rd|th)?\b",
                rf"\b{day.day}(st|nd|rd|th)?\s+{day:%b}\b", rf"{day:%b}\.?\s+{day.day}\b"]
        if not any(re.search(p_, check, re.I) for p_ in pats):
            log.warning("Skipping %s: date %s not confirmed by a second search", f.get("name"), day.isoformat())
            continue
        planned.add(key)
        keep.append(f"# planned: {key}  ({f.get('name')}, {day:%d %b %Y})")
        for lead, t in zip(LEAD_DAYS, topics[:2]):
            when = max(day - timedelta(days=lead), today)
            keep.append(f"@{when.isoformat()} {t}")
        added.append(f"{f.get('name')} ({day:%d %b}): " + " | ".join(topics[:2]))

    new = head + [FEST_HEADER] + keep + ([""] if tail and keep and keep[-1].strip() else []) + tail
    if new != lines:
        p.write_text("\n".join(new) + "\n", encoding="utf-8")
    if added:
        log.info("Festival topics added:")
        for a in added:
            log.info("  - %s", a)
    else:
        log.info("No new festivals in the next %d-%d days", MIN_AHEAD, MAX_AHEAD)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
