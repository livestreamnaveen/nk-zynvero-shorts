"""Weekly ~8-minute LANDSCAPE video (a normal YouTube video, not a Short) on a trending topic.

Runs every Sunday from .github/workflows/weekly-video.yml (after that day's Shorts):
  1. Topic: LONG_TOPIC if you typed one in "Run workflow", else the latest trending topics in India
     (Google Trends India + web search), filtered for safety and fit with the channel.
  2. Groq plans 8 chapters; each chapter is researched (web search), written and fact-checked.
  3. Rendered at 1920x1080 with the normal pipeline (voice, visuals, captions, music).
  4. Uploaded as a normal video, scheduled for 18:00 IST, with YouTube chapters in the description
     and a custom thumbnail (when YouTube allows it for the channel).
Env: LONG_TOPIC, TEST_ONLY=true (render only, no upload), LONG_MINUTES (default 8).
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from purffle_shorts import script as scriptmod, verify, websearch, wiki, youtube  # noqa: E402
from purffle_shorts.cli import setup_logging  # noqa: E402
from purffle_shorts.config import Settings, load_env  # noqa: E402
from purffle_shorts.history import now_iso  # noqa: E402
from purffle_shorts.llm import LLM  # noqa: E402
from purffle_shorts.pipeline import Studio  # noqa: E402
from purffle_shorts.topics import SENSITIVE  # noqa: E402
from purffle_shorts.utils import http  # noqa: E402

log = logging.getLogger("purffle")
IST = ZoneInfo("Asia/Kolkata")
CHAPTERS = int(os.getenv("LONG_CHAPTERS") or 6)  # ~5 min: 6 distinct chapters, no padding
SOURCES: list[tuple[str, str]] = []   # links shown under "Sources:" in the description
REAL_WPS = 2.25         # measured speaking speed of the Andrew voice (words per second)
FORMAT = (os.getenv("WEEKLY_FORMAT") or "trending").lower()   # survival = illustrated "1 year in ..." story; trending = old
# One topic per Sunday, in order (skipped once made). Documented places/eras with enough Wikipedia material.
STORY_TOPICS = [  # "how did ancient people..." daily-life questions, each answered across several eras and places
    "How did ancient people survive the night before they had fire?",
    "What did ancient people do when they had a toothache?",
    "How did ancient people keep food from rotting without fridges?",
    "How did ancient people stay cool in the summer heat?",
    "How did ancient people tell the time without clocks?",
    "How did ancient people keep clean without soap?",
    "What did ancient people use as toilets?",
    "How did ancient people light their homes after dark?",
    "How did ancient travellers find their way without maps?",
    "How did ancient people send messages over long distances?",
    "How did ancient people keep their water clean?",
    "What did ancient people do when they got sick?",
    "How did ancient people know when to plant their crops?",
    "How did ancient people make their clothes?",
    "What did ancient children play with?",
    "How did ancient sailors navigate at night?",
    "How did ancient people build homes without machines?",
    "How did ancient people keep insects and pests away?",
    "How did ancient people count and do maths?",
    "How did ancient people protect their homes from thieves?",
    "How did ancient people cut their hair and shave?",
    "How did people in ancient India survive the monsoon?",
    "What did ancient people eat in a normal day?",
    "How did ancient people keep warm in winter?",
]
ILLUSTRATION = ("simple hand-drawn cartoon, one recurring character: a friendly stick figure with a round white head, two "
                "dot eyes and a small mouth, thick clean black outlines, warm flat colours, soft cosy lighting, plain "
                "uncluttered background, calm storybook explainer style")
STORY_RULES = """- Write in SECOND PERSON, present tense: the viewer lives each moment ("You wake up shivering in a cave...").
  The viewer's personal moments are IMAGINED scenes; every historical detail around them (places, buildings, food,
  work, tools, trade, numbers, names, dates) must come from the research notes.
- Never present a guess as fact: if historians don't know something, say so plainly ("No one has decoded their
  writing"). Label legends as legends.
- Each scene shows ONE concrete thing the viewer sees, does or faces (an object, a place, a task, a problem).
- No modern items or ideas that did not exist then. No graphic violence or gore.
- image_prompt: one English sentence describing ONE simple scene to illustrate this moment: the objects, place and
  era (e.g. "a narrow brick-paved street with a covered drain beside small brick houses in an ancient Indus city").
  No text, letters or numbers in the image. The viewer ("you") always appears as the SAME recurring character: a
  friendly stick figure with a round white head, dot eyes and a small mouth; other people are similar stick figures.
- Calm, warm, slightly playful storytelling - like a bedtime documentary. Short clear sentences."""
RULES = """- Every scene contains at least one concrete fact: a specific name, number, date or place. Only facts from the research notes or well-established knowledge; never invent.
- BANNED filler: "some claim", "some say", "many believe", "it is said", "remains a mystery", "shrouded in mystery", "you won't believe". Label legends as legends. Say "suggests"/"may" for uncertain findings.
- Non-political: no politicians, parties, elections. No graphic detail about deaths or violence.
- Use ONLY numbers, dates and names that appear in the research notes; if the notes don't give a number, don't invent one.
- Hindu epics and Puranas: when a detail differs between versions, name the source (e.g. "In Valmiki's Ramayana", "In the Mahabharata", "In Tamil tradition"); never present a regional retelling or a TV-serial version as the original text, and label legends as legends.
- Narration is spoken by a voice: no emojis, hashtags, labels, brackets or stage directions.
- Units: the audience is worldwide, so use METRIC units (metres, kilometres, kilograms, tonnes, °C); if the source uses feet, miles or pounds, convert them and you may add the original once, e.g. "3.7 metres, about 12 feet".
- Punctuate for the ear - the voice only pauses where the text is punctuated: end EVERY sentence with a full stop or question mark, and put a comma at every natural breath (after an opening phrase, between clauses, between list items, before "but" or "so"). Vary sentence length; no dashes, ellipses, semicolons or run-on sentences.
- search_query: 2-4 English words naming something VISIBLE that a stock-footage site really has (object, place, animal, landscape, action), e.g. "rocket launch pad", "Hindu temple carvings", "gaming controller closeup". Never names of people or events, never abstract ideas. For Indian topics include "Indian"/"India".
- image_prompt: one vivid English sentence for a 16:9 AI image of exactly this scene with the right era, place and culture; no text or letters, no gore."""


# ------------------------------------------------------------------------------------------ topic
def trending_candidates(s: Settings) -> str:
    out = []
    try:
        r = http().get("https://trends.google.com/trending/rss", params={"geo": "IN"}, timeout=20)
        root = ET.fromstring(r.content)
        ns = {"ht": "https://trends.google.com/trending/rss"}
        for item in list(root.iter("item"))[:30]:
            title = (item.findtext("title") or "").strip()
            news = [(n.findtext("ht:news_item_title", namespaces=ns) or "").strip() for n in item.findall("ht:news_item", ns)]
            blob = " ".join([title, *news])
            if title and not SENSITIVE.search(blob):
                out.append(f"- {title}: {' | '.join(n for n in news[:2] if n)}")
    except Exception as e:
        log.warning("Google Trends India unavailable (%s)", e)
    today = datetime.now(IST)
    for q in (f"trending topics in India this week {today:%B %Y}", f"biggest science and space news this week {today:%B %Y}",
              f"biggest video game news this week {today:%B %Y}", f"archaeology discovery news {today:%B %Y}",
              f"festivals in India this week {today:%d %B %Y}"):
        res = websearch.search(q, s)
        if res:
            out.append(f"[web: {q}]\n{res}")
    return "\n".join(out)


_ERA_GENERIC = {"ancient", "early", "empire", "age", "the", "and", "medieval", "classical", "old", "today", "modern",
                "period", "dynasty", "kingdom", "civilization", "civilisation", "era", "times"}


_ERA_ALIAS = {"roman": "rome", "rome": "roman", "greek": "greece", "greece": "greek", "egyptian": "egypt",
              "egypt": "egyptian", "chinese": "china", "china": "chinese", "indian": "india", "india": "indian",
              "persian": "persia", "persia": "persian", "mesopotamian": "mesopotamia", "mesopotamia": "sumer",
              "sumerian": "sumer", "viking": "norse", "japanese": "japan", "japan": "japanese", "aztec": "mexica",
              "harappan": "indus", "indus": "harappa", "inca": "inca", "maya": "mayan", "mayan": "maya"}


def _era_in(era_w: set, text: str) -> bool:
    return any(w in text or (_ERA_ALIAS.get(w) or "\0") in text for w in era_w)


def documented_chapters(chapters: list[dict], notes: str) -> list[dict]:
    """Drop middle chapters whose era/place + method pairing no source supports ("Indus Valley: Oil Pulling" - oil
    pulling is from Ayurvedic texts, not the Indus Valley). The method's own Wikipedia article or the shared notes
    must mention the era/place near the method. The opening and final chapters always stay; at least 6 remain."""
    from purffle_shorts.pipeline import _on_subject
    keep, dropped = [], []
    low_notes = notes.lower()
    for k, ch in enumerate(chapters):
        head = str(ch.get("heading", ""))
        era, _, tech = head.partition(":")
        era_w = {w for w in re.findall(r"[a-z]{4,}", era.lower())} - _ERA_GENERIC
        tech_w = {w for w in re.findall(r"[a-z]{4,}", tech.lower())} - _ERA_GENERIC - {
            "like", "with", "from", "using", "based", "style", "type", "early", "simple", "water", "features", "system"}
        tech_w = set(sorted(tech_w, key=len, reverse=True)[:2])  # the method's most distinctive words
        if k in (0, len(chapters) - 1) or not era_w or not tech_w:
            keep.append(ch)
            continue
        ok = False
        txt, url = wiki.lookup(tech.strip(), max_chars=6000)
        if txt and _on_subject(url, tech, ch.get("focus", "")) and _era_in(era_w, txt.lower()):
            ok = True
        if not ok:  # the shared notes: the era and the method in the same sentence
            for sent in re.split(r"(?<=[.!?])\s+|\n", low_notes):
                if any(w in sent for w in tech_w) and _era_in(era_w, sent):
                    ok = True
                    break
        (keep if ok else dropped).append(ch)
    if dropped and len(keep) >= 6:
        log.info("Story plan: dropped undocumented chapters: %s", "; ".join(c["heading"] for c in dropped))
        return keep
    return chapters


def plan_story(llm: LLM, s: Settings, topic: str, done: list[str]) -> dict:
    """Illustrated survival-timeline video: research several Wikipedia articles, then plan time-stamped chapters."""
    research = websearch.search(topic, s)
    seed = wiki.lookup(topic, max_chars=6000)
    notes = "\n".join(x for x in (seed[0], research) if x)
    if seed[1]:
        SOURCES.append(("Wikipedia", seed[1]))
    user = f"""Topic: {topic}
Research notes:
{notes[:9000]}

Already made (do not repeat): {"; ".join(done) or "none"}

Plan an {CHAPTERS}-chapter illustrated YouTube story that answers this question by letting the VIEWER live it
("You..."), moving through different eras and places in time order. Use ONLY era/place + method pairs that the
research notes document (e.g. the notes say Romans made garum -> "Roman Empire: Fermented Garum"). Never assign a method
to a civilization the notes do not connect it to, and do not fill a slot just to cover a region: fewer chapters (6-10)
is better than an invented one. Each chapter = one documented era/place + its real method + the documented facts behind
it (how it worked, what it was made of, how well it worked). The last
chapter comes back to today: what we still use from these ideas and what historians still don't know.
Return JSON:
{{"topic": "short topic name",
  "title": "the question itself, max 70 characters, e.g. 'How Did Ancient People Tell the Time Without Clocks?', honest, no hashtags",
  "hook_text": "max 6 words for the opening screen",
  "thumb_text": "the thumbnail hook: 2-4 BIG words, max 22 characters, a curiosity gap that is NOT the title, e.g. 'NO FRIDGE?', 'PAIN BEFORE PILLS', 'MELT OR SAVE?'",
  "description": "3 sentences about what viewers will experience and learn, then one question inviting comments. No hashtags.",
  "hashtags": ["3 relevant hashtags"],
  "tags": ["12-15 search keywords"],
  "category": "education",
  "wiki_articles": ["4-6 exact English Wikipedia article titles that document this topic"],
  "chapters": [6 to {CHAPTERS} x {{"heading": "era/place + short title, max 40 characters, e.g. 'Ancient Egypt: Shadow Clocks'",
                 "focus": "the problem/experience and the real facts it covers, one sentence",
                 "research": "a web search query to research this chapter's facts"}}]}}"""
    plan = llm.complete_json("You plan factual, illustrated history story videos. Reply with a single JSON object.", user, {})
    chapters = [c for c in (plan.get("chapters") or []) if isinstance(c, dict) and c.get("heading")]
    if len(chapters) < 5 or not plan.get("title"):
        raise RuntimeError("Planner returned an incomplete plan")
    plan["chapters"] = chapters[:CHAPTERS]
    plan["topic"] = plan.get("topic") or topic
    plan["story_topic"] = topic
    extra = []
    for art in (plan.get("wiki_articles") or [])[:6]:
        txt, url = wiki.lookup(str(art), max_chars=3500)
        if txt and url not in [u for _, u in SOURCES]:
            extra.append(txt)
            SOURCES.append(("Wikipedia", url))
    from purffle_shorts.pipeline import _on_subject
    if seed[0] and not _on_subject(seed[1], plan["topic"], plan.get("title", "")):  # e.g. 'Food of The Bear'
        log.info("Story research: %s is off-topic; not used", seed[1].rsplit("/", 1)[-1])
        seed = ("", "")
    plan["notes"] = "\n".join([seed[0]] + extra) if seed[0] else "\n".join(extra)
    log.info("Story research: %d Wikipedia articles, %d characters", len(extra) + bool(seed[0]), len(plan["notes"]))
    if len(plan["notes"]) < 2000:
        raise RuntimeError("Not enough documented research for this story topic")
    plan["chapters"] = documented_chapters(plan["chapters"], plan["notes"])
    return plan


def next_story_topic(studio: Studio) -> str:
    made = {(r.get("subject") or r.get("topic") or "").strip().lower() for r in studio.history.recent(400)
            if r.get("style") == "long"}
    for t in STORY_TOPICS:
        if t.lower() not in made:
            return t
    return STORY_TOPICS[0]


def plan_video(llm: LLM, s: Settings, forced: str, done: list[str]) -> dict:
    today = datetime.now(IST)
    if forced:
        research = websearch.search(forced, s)
        pick = (f"The subject comes from one of our best Shorts: {forced}\n"
                "Make the video about the WHOLE story of this subject (how it began, the people behind it, what made it "
                "famous, the surprising details, what happened later, its legacy) - NOT a stretched version of that one "
                "fact. Each chapter must cover a different aspect with its own facts; never repeat a fact across chapters. "
                "If something was lost and later found, rebuilt or solved, include that.\n"
                f"Research notes:\n{research[:5000]}")
    else:
        cands = trending_candidates(s)
        if len(cands) < 200:
            raise RuntimeError("No trending data available")
        pick = f"""What is trending right now (Google Trends India + web search):
{cands[:11000]}

Pick ONE topic that is trending this week AND can fill an {CHAPTERS}-chapter factual explainer for a channel about
mysteries, history, ancient India and mythology, science, space, nature and video games. Prefer topics with a story,
history, science or mystery angle: a space mission, an archaeological find, a festival, a natural phenomenon, a big
game release, a historic anniversary, a new discovery. The video explains the background and surprising facts
behind the trend, not just the news.
NEVER pick: politics, elections, politicians, government decisions, war or terrorism, crimes, deaths, accidents or
disasters with victims, celebrity gossip or personal lives, sports match results, stock markets, rumours."""
    user = f"""Today is {today:%d %B %Y}.
{pick}

Already made as weekly videos (do not repeat): {"; ".join(done) or "none"}

Return JSON:
{{"topic": "short topic name",
  "why_trending": "one sentence",
  "title": "max 70 characters, names the subject and opens a curiosity gap, honest, no hashtags, no quotes",
  "hook_text": "max 6 words shown on screen at the start",
  "thumb_text": "the thumbnail hook: 2-4 BIG words, max 22 characters, a curiosity gap that is NOT the title, e.g. 'GOLD FOR A SAVE?', '1 PIXEL WRONG'",
  "description": "3 sentences about what viewers will learn, then one question inviting comments. No hashtags.",
  "hashtags": ["3 relevant hashtags"],
  "tags": ["12-15 search keywords"],
  "category": "education",
  "chapters": [{CHAPTERS} x {{"heading": "max 40 characters", "focus": "what this chapter covers, one sentence",
                 "research": "a web search query to research this chapter"}}]}}
Chapter 1 hooks the viewer with the most surprising fact and explains why this is trending now; the last chapter
wraps up with the most memorable fact. Each chapter covers a different specific aspect, no overlap."""
    plan = llm.complete_json("You plan factual YouTube explainer videos. Reply with a single JSON object and nothing else.",
                             user, {})
    chapters = [c for c in (plan.get("chapters") or []) if isinstance(c, dict) and c.get("heading")]
    if len(chapters) < 5 or not plan.get("title"):
        raise RuntimeError("Planner returned an incomplete plan")
    plan["chapters"] = chapters[:CHAPTERS]
    return plan


# ------------------------------------------------------------------------------------------ chapters
def write_chapter(llm: LLM, s: Settings, plan: dict, i: int, words: int) -> list[dict]:
    ch = plan["chapters"][i]
    n = len(plan["chapters"])
    notes = websearch.search(ch.get("research") or f"{plan['topic']} {ch['heading']}", s)
    SOURCES.extend(websearch.LAST_SOURCES[:1])
    if plan.get("notes"):  # story mode: the multi-article Wikipedia research is shared by every chapter
        # ...plus this chapter's own technique ('Mesopotamia: Salt Curing' -> 'Salt curing'), first so it is never cut
        tech = ch["heading"].split(":", 1)[-1].strip()
        own, own_url = wiki.lookup(tech, max_chars=3000) if tech else ("", "")
        from purffle_shorts.pipeline import _on_subject
        if own and not _on_subject(own_url, tech, ch.get("focus", "")):
            own, own_url = "", ""
        if own and own_url not in [u for _, u in SOURCES]:
            SOURCES.append(("Wikipedia", own_url))
        notes = "\n".join(x for x in (own, notes, plan["notes"]) if x).strip()
    else:
        wtxt, wurl = wiki.lookup(f"{plan['topic']} {ch['heading']}" if i else plan["topic"])
        if wtxt:
            notes = f"{notes}\n{wtxt}".strip()
            SOURCES.append(("Wikipedia", wurl))
    heads = "; ".join(f"{k + 1}. {c['heading']}" for k, c in enumerate(plan["chapters"]))
    story = bool(plan.get("notes"))
    if story:
        role = ("This is the OPENING chapter: open with the video's question in a vivid moment ('It is freezing. "
                "There is no fire. What do you do?'), then name the era/place of this chapter." if i == 0 else
                "This is the FINAL chapter: come back to today - what we still use from these ideas and what historians "
                "still don't know - then one short line asking viewers which method they would have chosen." if i == n - 1 else
                "Start by naming this chapter's era and place in one short spoken line (e.g. 'Ancient Egypt, 1500 BCE.').")
    else:
        role = None
    role = role or ("This is the OPENING chapter: the first sentence is the single most surprising fact (a hook); then say in one "
            "sentence what the video will reveal." if i == 0 else
            "This is the FINAL chapter: end with the most memorable fact and one short line asking viewers which fact "
            "surprised them most in the comments." if i == n - 1 else
            "Open with a smooth one-sentence transition that names this chapter's subject.")
    # story mode: free AI images are limited to ~1 per 45 s, so each drawing stays on screen ~20-25 s (2-4 sentences)
    per = int(os.getenv("STORY_WORDS_PER_SCENE") or 50) if story else 18
    scenes_n = max(3 if story else 5, round(words / per))
    user = f"""Video: "{plan['title']}" (topic: {plan['topic']}). Chapters: {heads}
Write chapter {i + 1} of {n}: "{ch['heading']}" - {ch.get('focus', '')}
{role}
Research notes:
{notes[:(7000 if story else 4000)] or "(none - use only well-established facts)"}

LENGTH IS MANDATORY: {words} to {int(words * 1.15)} words in total, split into exactly {scenes_n} scenes of
{"2-4 sentences (40-60 words each); each scene is ONE illustration, so keep each scene to one place/moment" if story else "1-2 sentences (15-22 words each)"}.
{RULES}
{STORY_RULES if story else ""}
Return JSON: {{"scenes": [{{"narration": "...", "search_query": "...", "image_prompt": "..."}}]}}"""
    best = []
    for attempt in range(2):
        data = llm.complete_json("You write narration for factual YouTube explainer videos. Reply with a single JSON "
                                 "object and nothing else.", user, {})
        scenes = [sc for sc in (data.get("scenes") or []) if isinstance(sc, dict) and sc.get("narration")]
        count = sum(len(str(sc["narration"]).split()) for sc in scenes)
        if count > sum(len(str(sc["narration"]).split()) for sc in best):
            best = scenes
        if count >= words * 0.85:
            break
        user += f"\n\nYour last draft had only {count} words. Write {words}+ words with more concrete facts."
    if notes and best and s.fact_check:
        try:
            chunk = scriptmod.normalize({"title": ch["heading"], "scenes": best, "description": ch.get("focus", "")},
                                        ch["heading"], "facts", s.language)
            chunk, changed = scriptmod.fact_check(llm, chunk, notes)
            if changed:
                log.info("Chapter %d fact-check: %d line(s) corrected", i + 1, changed)
            best = [{"narration": sc.narration, "search_query": sc.search_query, "image_prompt": sc.image_prompt}
                    for sc in chunk.scenes]
        except Exception as e:
            log.warning("Chapter %d fact-check skipped: %s", i + 1, e)
    if notes and best:
        lines = [sc["narration"] for sc in best]
        allowed = f"{plan['topic']} {plan['title']} {datetime.now(IST).year}"
        probs = [p for p in verify.unsupported(lines, notes, allowed) if p[1] or len(p[2]) >= 2]
        if probs:
            lines = verify.repair(llm, lines, notes, probs)
            still = {k for k, nums, _ in verify.unsupported(lines, notes, allowed) if nums}
            for sc, t in zip(best, lines):
                sc["narration"] = t
            if still and len(best) - len(still) >= 3:
                best = [sc for k, sc in enumerate(best) if k not in still]
            log.info("Chapter %d accuracy check: %d line(s) repaired, %d removed", i + 1, len(probs), len(still))
    have = sum(len(sc["narration"].split()) for sc in best)
    if story and best and have < words * 0.7:  # fact-checking cut it short: add story moments, not new facts
        try:
            more = llm.complete_json(
                "You expand narration for an illustrated history story video. Reply with a single JSON object.",
                f"Chapter: {ch['heading']}\nNarration lines:\n" + "\n".join(f"{k + 1}. {sc['narration']}"
                                                                     for k, sc in enumerate(best)) +
                f"\n\nResearch notes:\n{notes[:5000]}\n\nThis chapter has {have} words; it needs about {words}. "
                "Rewrite EACH line longer (same order, same count) by adding second-person story moments (what you "
                "see, hear, feel, do) and facts that are in the notes. Never add numbers, dates or names that are not "
                "already in the line or the notes. End every sentence with a full stop and use commas at natural "
                'breaths. Return JSON: {"lines": ["...", ...]}', {})
            new = [" ".join(str(x).split()) for x in (more or {}).get("lines") or []]
            old_lines = " ".join(sc["narration"] for sc in best)  # numbers already accepted stay allowed
            ok = len(new) == len(best) and all(new) and not any(
                nums for _, nums, _ in verify.unsupported(new, notes, f"{plan['topic']} {plan['title']} {old_lines}"))
            if ok and sum(len(t.split()) for t in new) > have:
                for sc, t in zip(best, new):
                    sc["narration"] = t
                log.info("Chapter %d expanded: %d -> %d words", i + 1, have, sum(len(t.split()) for t in new))
        except Exception as e:
            log.warning("Chapter %d expansion skipped: %s", i + 1, str(e)[:100])
    log.info("Chapter %d/%d '%s': %d words", i + 1, n, ch["heading"],
             sum(len(sc["narration"].split()) for sc in best))
    return best


# ------------------------------------------------------------------------------------------ helpers
def stamp(t: float) -> str:
    t = int(t)
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


def clean_frame(folder: Path, video: Path, dest: Path) -> Path:
    """A frame WITHOUT burned-in captions: taken from one of the source clips kept in work/media."""
    from purffle_shorts import ffmpeg
    media = sorted((folder / "work" / "media").glob("scene*"), key=lambda p: p.stat().st_size, reverse=True)
    for m in media[:6]:
        try:
            if m.suffix.lower() in (".jpg", ".jpeg", ".png"):
                return m
            ffmpeg.run(["-ss", "1", "-i", str(m), "-frames:v", "1", str(dest)], label="thumbnail frame")
            return dest
        except Exception:
            continue
    ffmpeg.run(["-ss", "25", "-i", str(video), "-frames:v", "1", str(dest)], label="thumbnail frame")
    return dest


def thumb_words(plan: dict, title: str) -> str:
    """2-4 big words for the thumbnail: the planner's thumb_text, else the hook text, else the title's key words."""
    for cand in (plan.get("thumb_text"), plan.get("hook_text")):
        t = re.sub(r"[#\"“”]", "", str(cand or "")).strip()
        if t and len(t.split()) <= 4 and len(t) <= 24:
            return t
    words = [w for w in re.findall(r"[A-Za-z0-9'’-]+", title)
             if w.lower() not in {"how", "did", "do", "does", "the", "a", "an", "of", "to", "before", "they", "had",
                                  "people", "ancient", "why", "what", "was", "were", "with", "without", "from", "keep"}]
    return " ".join(words[:3]) + "?"


def make_thumbnail(video: Path, title: str, s: Settings, dest: Path, text: str = "") -> Path | None:
    try:
        from PIL import Image, ImageDraw, ImageFilter
        from PIL import ImageOps
        from purffle_shorts.overlays import load_font, resolve_font
        frame = clean_frame(dest.parent, video, dest.with_suffix(".frame.jpg"))
        im = ImageOps.fit(Image.open(frame).convert("RGB"), (1280, 720))
        shade = Image.new("RGBA", im.size, (0, 0, 0, 0))
        ImageDraw.Draw(shade).rectangle([0, 0, 760, 720], fill=(0, 0, 0, 120))  # darken only behind the words
        im = Image.alpha_composite(im.convert("RGBA"), shade.filter(ImageFilter.GaussianBlur(60)))
        from PIL import ImageEnhance
        im = ImageEnhance.Contrast(ImageEnhance.Color(im.convert("RGB")).enhance(1.25)).enhance(1.12).convert("RGBA")
        font_path, _ = resolve_font(s)
        # 2-4 huge words read on a phone; a whole title in small letters does not (0.3% click-through)
        words, lines, size = (text or title).upper().split(), [], 190
        while size > 90:
            font = load_font(str(font_path) if font_path else None, size)
            lines, cur = [], ""
            for w in words:
                test = f"{cur} {w}".strip()
                if font.getlength(test) <= 720:
                    cur = test
                else:
                    lines.append(cur); cur = w
            lines.append(cur)
            if len(lines) <= 3 and all(font.getlength(l) <= 720 for l in lines):
                break
            size -= 10
        d = ImageDraw.Draw(im)
        y = (720 - len(lines) * int(size * 1.05)) // 2
        for k, line in enumerate(lines):
            color = (255, 214, 0) if k == len(lines) - 1 else (255, 255, 255)
            d.text((44, y), line, font=font, fill=color, stroke_width=10, stroke_fill=(0, 0, 0))
            y += int(size * 1.05)
        im.convert("RGB").save(dest, quality=90)
        return dest
    except Exception as e:
        log.warning("Thumbnail not made: %s", e)
        return None


def best_short_topic(studio: Studio, s: Settings, done: list[str], days: int = 8) -> str:
    """Topic of the most-viewed Short of the last 7 days (not already a long video); "" if unavailable."""
    try:
        from datetime import datetime, timedelta, timezone
        from purffle_shorts import youtube
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")[:19]
        recs = [r for r in studio.history.recent(300) if r.get("youtube_id") and r.get("style") != "long"
                and r.get("status") in ("scheduled", "uploaded") and (r.get("created_at") or "") >= since
                and r.get("series") not in ("ainews", "gamenews", "festival", "myth")]
        if not recs:
            return ""
        yt = youtube.service(s, interactive=False)
        views = {}
        for k in range(0, min(len(recs), 150), 50):  # the API takes 50 ids per call (1 quota unit each)
            resp = yt.videos().list(part="statistics", id=",".join(r["youtube_id"] for r in recs[k:k + 50])).execute()
            views.update({it["id"]: int(it["statistics"].get("viewCount", 0)) for it in resp.get("items", [])})
        recs = [r for r in recs if not any(re.sub(r'^Part 2 of "[^"]*":\s*', '', r.get('subject') or r.get('topic') or '')[:25].lower()
                                           in d.lower() for d in done)]  # skip hits that already have a long video
        if not recs:
            return ""
        best = max(recs, key=lambda r: views.get(r["youtube_id"], 0))
        topic = re.sub(r'^Part 2 of "[^"]*":\s*', "", best.get("subject") or best.get("topic") or "")
        if views.get(best["youtube_id"], 0) < 200 or not topic or any(topic[:25].lower() in d.lower() for d in done):
            return ""
        log.info("Weekly video: expanding this week's best Short (%d views): %s", views[best["youtube_id"]], topic)
        return topic
    except Exception as e:
        log.warning("Could not pick the week's best Short (%s); using a trending topic", str(e)[:120])
        return ""


def main() -> int:
    load_env()
    base = Settings.from_env()
    setup_logging(base)
    minutes = float(os.getenv("LONG_MINUTES") or 5)
    test_only = (os.getenv("TEST_ONLY") or "").lower() == "true"
    s = base.with_overrides(resolution=(1920, 1080), min_seconds=0, target_seconds=int(minutes * 60),
                            caption_fontsize=74, caption_position="lower", end_cta="Subscribe for more!",
                            upload=False)
    scriptmod.MAX_SCENES = 200
    studio = Studio(s)
    llm = studio.llm
    if not llm:
        raise SystemExit("No LLM configured")

    if not test_only and studio.quota_left() <= 0:
        log.error("No YouTube upload quota left today; weekly video skipped")
        return 1

    if not test_only and not (os.getenv("LONG_TOPIC") or "").strip():  # the backup trigger must not make a 2nd one
        from datetime import datetime, timedelta, timezone
        since = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(timespec="seconds")  # Sun + Thu
        if any(r.get("style") == "long" and r.get("status") in ("scheduled", "uploaded")
               and (r.get("created_at") or "") >= since[:19] for r in studio.history.recent(60)):
            log.info("This week's long video is already made; nothing to do")
            return 0

    done = [r["title"] for r in studio.history.recent(200) if r.get("style") == "long"][:12]
    forced = (os.getenv("LONG_TOPIC") or "").strip()
    if not forced and FORMAT == "trending" and (os.getenv("WEEKLY_FROM_BEST") or "true").lower() == "true":
        forced = best_short_topic(studio, s, done) or best_short_topic(studio, s, done, days=35)  # long videos turn viewers into subscribers: expand a proven hit
    if FORMAT == "survival":
        topic = forced or next_story_topic(studio)
        plan = plan_story(llm, s, topic, done)
        # illustrations first (one consistent style), real photos/stock only as a fallback
        s = s.with_overrides(visual_sources=["cloudflare", "pollinations", "pexels-photos", "pixabay-photos"], use_commons=False,
                             visual_style=ILLUSTRATION, visual_ai_first="")
        studio.s = s
    else:
        plan = plan_video(llm, s, forced, done)
    log.info("Weekly video: %s  (topic: %s; %s)", plan["title"], plan["topic"], plan.get("why_trending", ""))
    for k, c in enumerate(plan["chapters"]):
        log.info("  %d. %s - %s", k + 1, c["heading"], c.get("focus", ""))

    words = int(minutes * 60 * REAL_WPS / len(plan["chapters"]))
    chapters = [write_chapter(llm, s, plan, i, words) for i in range(len(plan["chapters"]))]
    scenes = [sc for ch in chapters for sc in ch]
    total_words = sum(len(sc["narration"].split()) for sc in scenes)
    log.info("Script: %d scenes, %d words (~%.1f min)", len(scenes), total_words, total_words / REAL_WPS / 60)

    work = s.out_path / "weekly"
    work.mkdir(parents=True, exist_ok=True)
    sfile = work / "weekly_script.json"
    sfile.write_text(json.dumps({
        "topic": plan.get("story_topic") or plan["topic"], "title": plan["title"], "hook_text": plan.get("hook_text") or plan["title"],
        "scenes": scenes, "description": plan.get("description", ""), "hashtags": plan.get("hashtags") or [],
        "tags": plan.get("tags") or [], "category": plan.get("category") or "education"}, ensure_ascii=False, indent=2))

    os.environ["KEEP_WORK"] = "1"  # keep the source clips for a caption-free thumbnail frame
    res = studio.make(script_file=sfile, upload=False)
    if not res.ok:
        log.error("Render failed: %s", res.error)
        return 1
    rec = studio.history.get(res.record_id)
    meta = json.loads((res.folder / "metadata.json").read_text())
    duration = float(meta["duration"])

    # chapters: start of each chapter, estimated from its share of the narration words
    lines, acc = [], 0
    counts = [sum(len(sc["narration"].split()) for sc in ch) for ch in chapters]
    for k, c in enumerate(plan["chapters"]):
        lines.append(f"{stamp(0 if k == 0 else duration * acc / total_words)} {c['heading']}")
        acc += counts[k]
    footage = re.search(r"Footage: .*", rec.get("description") or "")
    photos = re.search(r"Photos \(Wikimedia Commons\):(\n- .*)+", rec.get("description") or "")
    tags_ = [t for t in (plan.get("tags") or []) if "short" not in str(t).lower()]
    hashtags = [("#" + re.sub(r"[^\w]", "", str(h).lstrip("#"))) for h in (plan.get("hashtags") or [])][:3]
    title = re.sub(r"#\w+", "", str(plan["title"])).strip()[:100]
    description = "\n\n".join(p for p in [
        str(plan.get("description", "")).strip(), "Chapters:\n" + "\n".join(lines),
        " ".join(h for h in hashtags if len(h) > 1), footage.group(0) if footage else "",
        ("Sources:\n" + "\n".join(f"- {u}" for u in list(dict.fromkeys(u for _, u in SOURCES if u))[:6]))
        if SOURCES else "", photos.group(0) if photos else ""] if p)[:4900]
    folder = Path(res.folder)
    video = folder / "video.mp4"
    Path(res.video).rename(video)
    thumb = make_thumbnail(video, title, s, folder / "thumbnail.jpg", thumb_words(plan, title))
    import shutil
    shutil.rmtree(folder / "work", ignore_errors=True)
    studio.history.update_video(res.record_id, title=title, description=description, style="long", series="weekly",
                                video_path=str(video))
    (folder / "chapters.txt").write_text(description, encoding="utf-8")
    log.info("Rendered %.1f min video: %s", duration / 60, title)

    if test_only:
        log.info("TEST ONLY: not uploaded. Description:\n%s", description)
        return 0

    now = datetime.now(IST)
    publish = now.replace(hour=18, minute=0, second=0, microsecond=0)
    if publish < now + timedelta(minutes=30):
        publish = now + timedelta(minutes=30)
    body = youtube.build_body(s, title, description, tags_, meta.get("category_id", "27"),
                              meta.get("language", s.language), publish)
    from purffle_shorts import series
    pid = series.playlists().get(series.WEEKLY_KEY, "")
    resp = youtube.upload(s.with_overrides(playlist_id=pid) if pid else s, video, body)
    vid = resp.get("id")
    studio.history.update_video(res.record_id, status="scheduled", youtube_id=vid, uploaded_at=now_iso(),
                                publish_at=youtube.to_rfc3339(publish), error=None)
    log.info("Scheduled: https://youtu.be/%s goes public %s", vid, publish.strftime("%a %d %b %H:%M IST"))
    if thumb:
        try:
            from googleapiclient.http import MediaFileUpload
            youtube.service(s, interactive=False).thumbnails().set(
                videoId=vid, media_body=MediaFileUpload(str(thumb), mimetype="image/jpeg")).execute()
            log.info("Custom thumbnail set")
        except Exception as e:
            log.warning("Custom thumbnail not set (YouTube may require phone verification): %s", str(e)[:200])
    if not s.keep_videos:
        video.unlink(missing_ok=True)
        studio.history.update_video(res.record_id, video_path=None)
    (s.data_path / "logs").mkdir(parents=True, exist_ok=True)
    (s.data_path / "logs" / "summary.txt").write_text(
        f"Weekly video ({duration / 60:.1f} min) scheduled:\n- {title} -> {publish:%a %H:%M}\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
