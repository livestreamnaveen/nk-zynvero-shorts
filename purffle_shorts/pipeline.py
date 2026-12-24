"""The production line: topic -> script -> voice -> footage -> captions -> render -> upload."""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import random
import re
import shutil
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from . import series, ffmpeg, qc, tts, verify, websearch, wiki, youtube
from .config import Settings
from .history import History, now_iso
from .llm import LLM, LLMConfigError
from .media import Visuals
from .overlays import build_overlays
from .render import extract_frame, render_video
from .script import Script, arrange_hashtags, fact_check, load_script, quality_issues, write_script
from .timing import caption_chunks, scene_timeline, srt
from .topics import Topic, pick_topic
from .utils import clean_narration, redact, slugify, truncate_words

log = logging.getLogger("purffle")

# LOOP_END (Shorts): end on the last line - no spoken "follow" tease, no end card, tiny pause - so the Short loops
# straight back into its hook. Replays push "% viewed" past 100%, YouTube's strongest signal to push a Short further.
LOOP_END = (os.getenv("LOOP_END") or "true").lower() == "true"
END_PAD = 0.25 if LOOP_END else 0.6  # seconds after the last word
REUSABLE_SOURCES = {"generated", "local", "openai-images", "ai", "dalle", "gpt-image", "pollinations"}


@dataclass
class Result:
    ok: bool
    title: str = ""
    folder: Path | None = None
    video: Path | None = None
    status: str = ""
    youtube_id: str | None = None
    publish_at: str | None = None
    seconds: float = 0.0
    error: str = ""
    record_id: int | None = None


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) > 2}


_GENERIC = {"the", "and", "list", "history", "game", "games", "video", "scandal", "scandals", "incidents", "ancient",
            "india", "indian", "temple", "temples", "world", "secret", "secrets", "lost", "mystery", "mysteries",
            "controversies", "university", "division", "men", "women"}


def _on_subject(url: str, *texts: str) -> bool:
    """True if the Wikipedia article's title shares a real (non-generic) word with the script's own topic/title."""
    from urllib.parse import unquote
    name = re.split(r",|\(", unquote((url or "").rsplit("/", 1)[-1]).replace("_", " "))[0]  # drop ", Ellora" / "(film)"
    title = _words(name) - _GENERIC
    have = _words(" ".join(t or "" for t in texts)) - _GENERIC
    return not title or len(title & have) / len(title) > 0.5  # most of the article's name, not one shared word


def _generic_article(url: str, text: str) -> bool:
    """A general-topic article, not one place/game/thing: 'Ruins', 'List of Sega consoles', 'History of Nintendo'.
    Dec 2026: Kuldhara, Poompuhar and Dholavira scripts all matched the article 'Ruins' -> 5 vague, look-alike Shorts.
    A one-word title that also appears in lower case in its own text is a common noun ('ruins'), not a name."""
    from urllib.parse import unquote
    name = re.split(r"\(", unquote((url or "").rsplit("/", 1)[-1]).replace("_", " "))[0].strip()
    if re.match(r"(?i)(list|history|outline|timeline|index|glossary|comparison) of\b", name):
        return True
    if "(" in unquote(url or "").rsplit("/", 1)[-1]:  # 'Asteroids (video game)': a disambiguated, specific article
        return False
    if " " not in name and len(name) > 2:
        return bool(re.search(rf"(?<![A-Za-z]){re.escape(name.lower())}(?![A-Za-z])", text or ""))
    return False


def _fits_niche(niche: str, text: str) -> bool:
    """The article must belong to the niche the AI was asked for: an India niche needs an article that mentions India,
    a gaming niche one that mentions video games. Dec 2026: a gaming niche gave a Taylor Swift song, a temple niche an
    Irish novel ('The Singing Stone') and Karnak in Egypt as 'Indian temples'."""
    n, t = (niche or "").lower(), (text or "")[:4000].lower()
    if "india" in n and "india" not in t:
        return False
    if re.search(r"\bgam(e|es|ing)\b", n) and "video game" not in t and "console" not in t:
        return False
    return True


def _short_name(head: str) -> str:
    """'Pokémon's 'Electric Soldier Porygon' episode' -> 'Pokémon's Electric Soldier': a name a title can use, not the
    whole topic line (the hook check made 'Pokémon's 'Electric Soldier Porygon' episode: Why?')."""
    words = re.sub(r"[\"“”‘'](?!s\b)", "", head or "").replace(",", "").split()
    return " ".join(words[:3])


def specific_query(script: Script, niche: str) -> str:
    """The LLM's specific idea to search for. Small models often copy the broad niche into `topic`
    ('Lessons from the Ramayana and Mahabharata'), which returns generic results; the title
    ('Ramayana War Strategy') is then the specific idea, so search that instead."""
    topic, title = (script.topic or "").strip(), (script.title or "").strip()
    tw, nw = _words(topic), _words(niche)
    copies_niche = not tw or (nw and len(tw & nw) / len(tw) >= 0.6)
    return title if (copies_niche and title) else (topic or title)


def quota_day_start() -> str:
    """YouTube's daily quota resets at midnight Pacific time."""
    from zoneinfo import ZoneInfo
    pt = datetime.now(ZoneInfo("America/Los_Angeles"))
    start = pt.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc).isoformat(timespec="seconds")


def seconds_until_quota_reset() -> float:
    from zoneinfo import ZoneInfo
    pt = datetime.now(ZoneInfo("America/Los_Angeles"))
    nxt = (pt.replace(hour=0, minute=0, second=0, microsecond=0)).timestamp() + 86400
    return max(60.0, nxt - pt.timestamp() + 120)


def final_title(script: Script) -> str:
    t = script.title
    return f"{t} #shorts" if len(t) + 8 <= 100 else truncate_words(t, 100)


def final_description(script: Script, credits: set[str], settings: Settings) -> str:
    parts = [script.description.strip()] if script.description.strip() else []
    parts.append(" ".join(script.hashtags))
    if settings.credit_footage and credits:
        parts.append("Footage: " + ", ".join(sorted(credits)))
    return "\n\n".join(p for p in parts if p)


REAL_PHOTO_SERIES = {"temple", "lost", "places", "festival", "engineering", "treasure", "games"}  # real photos of the actual place come first


def commons_subject(sources: list[tuple[str, str]], fallback: str) -> str:
    """Short, named search subject for Wikimedia Commons: the matched Wikipedia article title if there is one
    (e.g. "Kailasa temple, Ellora"), otherwise the topic's distinctive words."""
    from urllib.parse import unquote
    for name, url in sources or []:
        if name == "Wikipedia" and "/wiki/" in (url or ""):
            t = unquote(url.rsplit("/wiki/", 1)[-1]).replace("_", " ")
            return " ".join(re.sub(r"\s*\([^)]*\)", "", t).replace(",", " ").split())
    words = [w for w in re.findall(r"[A-Za-z']+", fallback or "")
             if w.lower() not in {"the", "a", "an", "of", "and", "in", "on", "why", "how", "what", "who", "this",
                                  "that", "is", "was", "were", "are", "its", "it", "to", "for", "with", "from"}]
    caps = [w for w in words if w[0].isupper()]
    return " ".join((caps if len(caps) >= 2 else words)[:3])


LOCATION_SERIES = {"temple", "lost", "places"}  # one real place: show "PLACE, STATE" on screen
INDIAN_STATES = [
    "Andhra Pradesh", "Arunachal Pradesh", "Assam", "Bihar", "Chhattisgarh", "Goa", "Gujarat", "Haryana",
    "Himachal Pradesh", "Jharkhand", "Karnataka", "Kerala", "Madhya Pradesh", "Maharashtra", "Manipur", "Meghalaya",
    "Mizoram", "Nagaland", "Odisha", "Punjab", "Rajasthan", "Sikkim", "Tamil Nadu", "Telangana", "Tripura",
    "Uttar Pradesh", "Uttarakhand", "West Bengal", "Andaman and Nicobar Islands", "Chandigarh", "Delhi",
    "Jammu and Kashmir", "Ladakh", "Lakshadweep", "Puducherry", "Dadra and Nagar Haveli and Daman and Diu"]


def place_tag(ctx: str) -> str:
    """"Town, State" for the on-screen location tag, read only from the Wikipedia article's opening (never guessed).
    Returns just the state when the town isn't clear, or "" when the article doesn't name an Indian state."""
    m = re.search(r"- Wikipedia, ([^:\n]+): ([\s\S]{0,900})", ctx or "")
    if not m:
        return ""
    title, lead = m.group(1), m.group(2)
    hits = [(lead.find(st), st) for st in INDIAN_STATES if re.search(rf"\b{re.escape(st)}\b", lead)]
    if not hits:
        return ""
    pos, state = min(hits)
    before = lead[:pos]
    towns = []
    tm = re.search(r",\s*([A-Z][a-z]+(?:\s[A-Z][a-z]+)?)$", title.strip())  # "Kailasa Temple, Ellora"
    if tm:
        towns.append(tm.group(1))
    towns += re.findall(r"\b(?:town|village|city)\s+of\s+([A-Z][a-z]+(?:\s[A-Z][a-z]+)?)", before)
    towns += re.findall(r"\b(?:in|at|near)\s+(?:the\s+)?([A-Z][a-z]+(?:\s[A-Z][a-z]+)?),", before)
    towns = [t for t in towns if t not in INDIAN_STATES and t not in ("India", "South India", "North India")
             and not re.search(r"District|Taluk|Mandal|Tehsil|Temple|Cave|Fort", t)]
    return f"{towns[0]}, {state}" if towns else state


class Studio:
    def __init__(self, settings: Settings):
        self.s = settings
        self.history = History(settings.data_path / "history.db")
        self._llm: LLM | None = None
        self._reviewer: LLM | None = None
        self._made_keys: set[str] | None = None  # Wikipedia articles of published videos (repeat check)

    @property
    def llm(self) -> LLM | None:
        if self.s.offline:
            return None
        if self._llm is None:
            self._llm = LLM(self.s)
            log.info("LLM: %s%s", self._llm.label,
                     f" (fallbacks: {', '.join(str(p) for p in self._llm.providers[1:])})"
                     if len(self._llm.providers) > 1 else "")
        return self._llm

    @property
    def reviewer(self) -> LLM | None:
        """REVIEW_LLM (e.g. gemini:gemini-3.8-flash): a DIFFERENT model does the final editor review, so the writer
        never approves its own mistakes. Falls back to the normal chain if that model is busy or not set up."""
        spec = (os.getenv("REVIEW_LLM") or "").strip()
        if not spec or self.llm is None:
            return self.llm
        if self._reviewer is None:
            prov, _, model = spec.partition(":")
            from .llm import resolve_provider_name
            main = [f"{resolve_provider_name(self.s)}:{self.s.llm_model}".rstrip(":")]
            try:
                self._reviewer = LLM(self.s.with_overrides(llm_provider=prov, llm_model=model,
                                                           llm_fallbacks=main + list(self.s.llm_fallbacks)))
                log.info("Editor review model: %s", self._reviewer.label)
            except Exception as e:
                log.warning("REVIEW_LLM %s not usable (%s); the writer model reviews", spec, str(e)[:100])
                self._reviewer = self.llm
        return self._reviewer

    # ------------------------------------------------------------------ voice with fallbacks
    def _speak(self, text: str, work: Path, base: Settings | None = None) -> tts.Speech:
        base = base or self.s  # a script file may bring its own language/voice (Telugu stories)
        engines = [base.tts_engine]
        if base.tts_engine != "edge":
            engines.append("edge")
        else:
            engines.append("edge-retry")  # Edge hiccups are usually brief: one more try keeps the channel's own voice
        if base.tts_engine == "edge" and (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")):
            engines.append("gemini")  # backup voice if Edge is down (captions are aligned with faster-whisper)
        if base.offline:
            engines += ["system", "silent"]
        last: Exception | None = None
        for eng in dict.fromkeys(engines):
            if eng == "edge-retry":
                time.sleep(20)
                eng = "edge"
            try:
                keep = eng == "edge" and "Neural" in (base.tts_voice or "")  # keep the channel's Edge voice
                cfg = base if eng == base.tts_engine else replace(base, tts_engine=eng,
                                                                      tts_voice=base.tts_voice if keep else "")
                return tts.synthesize(text, work, cfg)
            except Exception as e:
                last = e
                log.warning("Voice engine '%s' failed: %s", eng, e)
        raise RuntimeError(f"All voice engines failed: {last}")

    # Words that only appear when a prompt or editor note leaked into the script (never in a real narration)
    LEAK = re.compile(r"return json|as an ai\b|language model|\bscene \d+\b|\bnarration\b|\bhook_text\b|"
                      r"\bsearch_query\b|image_prompt|not in sources|\[editor|rewrite (this|the)|word count|"
                      r"read this (like|as|in)|documentary narrator|in a .{0,20}voice:|placeholder|lorem ipsum|"
                      r"\btodo\b|\{\{|\}\}", re.I)

    def _leak_check(self, script) -> None:
        texts = [sc.narration for sc in script.scenes] + [script.title, script.hook_text or "", script.description]
        bad = [m.group(0) for t in texts for m in [self.LEAK.search(t or "")] if m]
        if bad:
            raise RuntimeError(f"Script contains instruction text ({', '.join(bad[:3])}); video skipped")

    # ------------------------------------------------------------------ one video
    def make(self, topic: str | None = None, *, source: str | None = None, upload: bool | None = None,
             style: str | None = None, script_file: str | Path | None = None) -> Result:
        t0 = time.time()
        s = self.s
        upload = s.upload if upload is None else upload
        folder = None
        sources: list[tuple[str, str]] = []
        try:
            story_max = 0.0
            if script_file:  # your own (or an edited) script: no topic picking, no LLM call
                raw = json.loads(Path(script_file).read_text(encoding="utf-8"))
                if raw.get("language") and raw["language"] != s.language:  # e.g. Telugu story episodes
                    from .tts import EDGE_VOICES
                    lang = str(raw["language"]).lower()
                    s = s.with_overrides(language=lang, tts_engine="edge",
                                         tts_voice=raw.get("voice") or EDGE_VOICES.get(lang, ""))
                    log.info("Script language: %s, voice %s", lang, s.tts_voice)
                story_max = float(raw.get("max_seconds") or 0)
                script = load_script(script_file, s)
                pick = Topic(script.topic, "script")
                writer = "script file"
                log.info("Script from %s (%d scenes): %s", script_file, len(script.scenes), script.title)
            else:
                pick = pick_topic(s, self.history, explicit=topic, source=source)
                log.info("Topic [%s]: %s", pick.source, pick.subject)
                subject, ctx = pick.subject, pick.context
                series_key = series.pick_series(pick.subject, pick.source, pick.key)
                is_part2 = pick.subject.startswith("Part 2 of ")
                is_part1 = (not is_part2 and series_key in series.PILLARS and pick.source in ("niche", "file")
                            and not topic and random.random() < series.PART2_RATE)
                if is_part1 or is_part2:
                    s = s.with_overrides(extra_prompt=series.PART1_RULES if is_part1 else series.PART2_RULES)
                    log.info("Two-parter: writing part %d", 1 if is_part1 else 2)
                else:
                    fmt, rules = series.pick_format(series_key, random.random())
                    if fmt:
                        s = s.with_overrides(extra_prompt=rules)
                        log.info("Format: %s", fmt)
                # evergreen topics from topics.txt (MY TOPICS, festivals) are told as facts/stories, not as news
                if style is None and pick.source == "file" and series_key not in (None, "gamenews"):
                    style = random.choice(["facts", "story"])
                # WEB_SEARCH: give the LLM live facts. Specific topics are searched up front; broad niches
                # are searched after the LLM has chosen a specific topic, then the script is rewritten.
                if s.web_search and self.llm and pick.source != "niche":
                    found = websearch.search(subject, s)
                    if found:
                        ctx = f"{ctx}\n\n{found}".strip()
                        sources += websearch.LAST_SOURCES[:2]
                    wtxt, wurl = wiki.lookup(re.sub(r'^Part 2 of "[^"]*":\s*', "", subject))
                    if wtxt and _generic_article(wurl, wtxt):
                        log.info("Wikipedia: %s is a general article, not this subject; not used", wurl.rsplit("/", 1)[-1])
                        wtxt, wurl = "", ""
                    if wtxt:
                        ctx = f"{ctx}\n\n{wtxt}".strip()
                        sources.insert(0, ("Wikipedia", wurl))
                        # same Wikipedia article as a video we already published = a repeat, however it is worded
                        # ('Mahabalipuram Shore Temple's equinox alignment' after 'Shore Temple'): those got 0-66 views
                        if pick.source == "file" and not subject.startswith("Part 2 of "):
                            from .topics import made_wiki_keys, wiki_key
                            if self._made_keys is None:
                                self._made_keys = made_wiki_keys(self.history)
                            if wiki_key(wurl) in self._made_keys:
                                if pick.key:
                                    self.history.mark_topic(pick.key)
                                raise RuntimeError(f"Repeat: a video about {wurl.rsplit('/', 1)[-1]} was already "
                                                   "published; topic set aside")
                            self._made_keys.add(wiki_key(wurl))  # later videos in this same run count too
                        fame_min = int(os.getenv("FAME_MIN") or 90)
                        if pick.source == "file" and not topic and series_key not in (None, "festival", "ainews"):
                            readers = wiki.daily_readers(wurl)
                            if 0 <= readers < fame_min:
                                if pick.key:
                                    self.history.mark_topic(pick.key)  # never try this one again
                                raise RuntimeError(f"Subject too little-known ({readers} Wikipedia readers/day, "
                                                   f"minimum {fame_min}); topic set aside")
                script = write_script(self.llm, subject, s, source=pick.source,
                                      avoid=self.history.recent_titles(), context=ctx, style=style)
                if s.web_search and self.llm and pick.source == "niche":
                    query = specific_query(script, pick.subject)
                    found = websearch.search(query, s)
                    if found:
                        sources = websearch.LAST_SOURCES[:2]
                    wtxt, wurl = wiki.lookup(script.topic) if script.topic else ("", "")
                    if not wtxt:
                        wtxt, wurl = wiki.lookup(query)
                    if wtxt and not _on_subject(wurl, script.topic, script.title, query, pick.subject):
                        log.info("Wikipedia: %s is not about this script; not used", wurl.rsplit("/", 1)[-1])
                        wtxt, wurl = "", ""
                    if wtxt and (_generic_article(wurl, wtxt) or not _fits_niche(pick.subject, wtxt)):
                        raise RuntimeError(f"Wikipedia match {wurl.rsplit('/', 1)[-1]} is a general article or outside "
                                           f"the niche {pick.subject!r}; skipped")
                    if wtxt:
                        # niche ideas get the same repeat test as planned topics (Dec 2026: 3 Portal Shorts in 4 days,
                        # the Iron Pillar twice, 'Ruins' five times)
                        from .topics import made_wiki_keys, wiki_key
                        if self._made_keys is None:
                            self._made_keys = made_wiki_keys(self.history)
                        if wiki_key(wurl) in self._made_keys:
                            raise RuntimeError(f"Repeat: a video about {wurl.rsplit('/', 1)[-1]} was already "
                                               "published; niche idea skipped")
                        self._made_keys.add(wiki_key(wurl))
                        sources.insert(0, ("Wikipedia", wurl))
                    if not wtxt and series.pick_series(pick.subject, pick.source) in series.PILLARS:
                        raise RuntimeError(f"No Wikipedia article for {script.topic or query!r}; pillar topics must be "
                                           "documented - skipped")
                    if found or wtxt:
                        subject, ctx = query, "\n\n".join(x for x in (found, wtxt) if x)
                        script = write_script(self.llm, subject, s, source=pick.source,
                                              avoid=self.history.recent_titles(), context=ctx, style=style)
                if self.llm and s.web_search and not ctx.strip():
                    raise RuntimeError("No research sources found for this topic; skipped to keep accuracy")
                # MIN_SECONDS + quality gate: small LLMs ignore word budgets and pad with vague filler;
                # rewrite up to 4 times and keep the best (long enough first, then fewest issues, then longest)
                if self.llm:
                    wps = s.speech_wps * 1.05 if s.speech_wps else 3.1  # small margin: voices vary a little
                    need_words = int(s.min_seconds * wps) if s.min_seconds else 0
                    slack = 1.2 if s.height > s.width else 1.35  # prompt asks <=1.15x (Shorts) / 1.3x; small slack
                    max_words = int(s.target_seconds * (s.speech_wps or 2.6) * slack)
                    def _rank(sc):
                        w = len(sc.narration.split())
                        return (w < need_words or w > max_words, len(quality_issues(sc)), abs(w - (need_words + max_words) / 2))
                    for attempt in range(1, s.max_rewrites + 1):
                        n, issues = len(script.narration.split()), quality_issues(script)
                        if need_words <= n <= max_words and not issues:
                            break
                        why = ([f"too short ({n} words, need {need_words})"] if n < need_words else []) + \
                              ([f"too long ({n} words, max {max_words})"] if n > max_words else []) + issues
                        log.info("Script needs work (%s); rewriting (%d/%d)", "; ".join(why), attempt, s.max_rewrites)
                        cand = write_script(self.llm, subject, s, source=pick.source,
                                            avoid=self.history.recent_titles(), context=ctx, style=style)
                        if _rank(cand) < _rank(script):
                            script = cand
                if s.fact_check and self.llm and ctx:
                    self.llm.fallback_used = False
                    script, changed = fact_check(self.llm, script, ctx)
                    log.info("Fact-check: %d line(s) corrected (%d words)", changed, len(script.narration.split()))
                    script = self._verify(script, ctx, pick.subject)
                writer = self.llm.label if self.llm else "offline"

            script.hashtags = arrange_hashtags(script.hashtags, pick.subject, pick.source)

            approved_title = script.title  # the title the editor review approved
            # hook check: flat statement titles ("Nintendo's 1889 Kyoto Card Shop") get far fewer views than a
            # question or a named mystery ("What Really Buried 700,000 Atari Cartridges?") - rewrite them once
            base = pick.subject
            if pick.source == "niche":  # a broad niche is not the subject: use the researched one (or none)
                base = subject if subject != pick.subject else ""
            head = re.split(r"[:(]", re.sub(r'^Part 2 of "[^"]*":\s*', "", base))[0]
            names = [w for w in re.findall(r"[A-Za-z][A-Za-z'\-]{3,}", head)
                     if w.lower() not in {"the", "this", "that", "what", "why", "how", "with", "from", "india", "indian",
                                         "temple", "temples", "lake", "fort", "cave", "caves", "village", "city",
                                         "ancient", "history", "gaming", "game", "games", "glitch", "world", "secret",
                                         "mystery", "legend", "story", "real", "true", "lost", "hidden"}]
            named = not names or any(w.lower() in script.title.lower() for w in names)
            if not script_file and self.llm and (not series.hook_title_ok(script.title) or not named):
                try:
                    r = self.llm.complete_json(
                        "You write YouTube Shorts titles. Reply with a single JSON object and nothing else.",
                        f"Title: {script.title}\nScript: {script.narration[:1500]}\n\nRewrite the title (max 42 characters) as "
                        "a curiosity question or a named mystery about the ONE specific thing in the script, and it MUST name "
                        f"it (e.g. {_short_name(head) or script.topic[:40]}) in the first words, in a natural way; never use a "
                        "category or channel label (like 'Lost Video Games' or 'Mysteries of Indian Temples') as the title, like "
                        "\"Who Built This Sahara Fortress?\" or \"Why Doesn't This Iron Pillar Rust?\". Use only facts "
                        "that are in the script, no numbers that are not in it, no clickbait lies, no hashtags. "
                        'Return JSON: {"title": "..."}', {})
                    nt = re.sub(r"[<>\"“”]|#\w+", "", str((r or {}).get("title") or "")).strip(" '-:")
                    nums_ok = all(n in script.narration for n in re.findall(r"\d[\d,.]*", nt))
                    if nt and len(nt) <= 50 and nums_ok and series.hook_title_ok(nt) and \
                            (not names or any(w.lower() in nt.lower() for w in names)):
                        log.info("Hook check: title '%s' -> '%s'", script.title, nt)
                        script.title = nt
                except Exception as e:
                    log.warning("Hook check skipped: %s", str(e)[:120])

            recent = [r["title"] for r in self.history._all(  # the last 2 Shorts that actually went to YouTube
                "SELECT title FROM videos WHERE title IS NOT NULL AND youtube_id IS NOT NULL ORDER BY id DESC LIMIT 2")]
            if not script_file and self.llm and script.title.lower().startswith("why") and \
                    any(t.lower().startswith("why") for t in recent):  # at most 1 in 3 titles may start with "Why"
                try:
                    r = self.llm.complete_json(
                        "You write YouTube Shorts titles. Reply with a single JSON object and nothing else.",
                        f"Title: {script.title}\nScript: {script.narration[:1500]}\n\nRewrite this title (max 42 "
                        "characters) WITHOUT starting with 'Why'. Name the one specific thing and lead with the mystery, "
                        "scandal, loss or impossible feat, like \"Who Built This Sahara Fortress?\", \"The Atari "
                        "Cartel Scandal\", \"Lost Nintendo Console\", \"The Temple Cut From One Rock\". Only facts from "
                        'the script, no numbers that are not in it, no hashtags. Return JSON: {"title": "..."}', {})
                    nt = re.sub(r"[<>\"“”]|#\w+", "", str((r or {}).get("title") or "")).strip(" '-:")
                    nums_ok = all(n in script.narration for n in re.findall(r"\d[\d,.]*", nt))
                    if nt and len(nt) <= 50 and nums_ok and not nt.lower().startswith("why") and \
                            (not names or any(w.lower() in nt.lower() for w in names)):
                        log.info("Title variety: '%s' -> '%s'", script.title, nt)
                        script.title = nt
                except Exception as e:
                    log.warning("Title variety skipped: %s", str(e)[:120])

            # a rewritten title was never fact-checked ("Sutton Hoo: Gold Helmet Found?" - the helmet is iron):
            # check it against the notes and keep the approved title if the editor flags it
            if script.title != approved_title and self.llm and ctx.strip() and not script_file:
                try:
                    from . import verify
                    flags = [f for f in verify.judge(self.reviewer, pick.subject, [], script.title, "", ctx)
                             if f[0].upper().startswith("TITLE")]
                    if flags:
                        log.info("New title '%s' not supported (%s); keeping '%s'", script.title, flags[0][1][:100],
                                 approved_title)
                        script.title = approved_title
                except Exception as e:
                    log.warning("Title check skipped (%s); keeping the approved title", str(e)[:100])
                    script.title = approved_title

            # series: numbered title, series call-to-action, playlist; two-parters queue tomorrow's part 2
            if script_file:
                series_key, is_part1, is_part2 = None, False, False
            series_key = series_key or series.pick_series(pick.subject, pick.source, pick.key, script.title)
            base_title = script.title
            if is_part1 and self.llm:
                try:
                    nxt = self.llm.complete_json(
                        "You plan YouTube Shorts. Reply with a single JSON object and nothing else.",
                        f"Part 1 of a two-part Short is titled \"{base_title}\" and ends with this cliffhanger: "
                        f"\"{script.scenes[-1].narration}\"\nWrite the topic for Part 2 in one line (max 160 characters) "
                        "naming the subject and the open question it answers. Return JSON: {\"topic\": \"...\"}", {})
                    if str(nxt.get("topic") or "").strip():
                        line = series.queue_part2(s.topics_file, base_title, str(nxt["topic"]))
                        log.info("Queued part 2 for tomorrow: %s", line)
                        script.title = f"{base_title} (Part 1)"
                    else:
                        is_part1 = False
                except Exception as e:
                    log.warning("Could not plan part 2 (%s); publishing as a normal Short", e)
                    is_part1 = False
            elif is_part2:
                script.title = f"{base_title} (Part 2)"
            tease_line = ""
            if series_key:
                episode = self.history.series_count(series_key) + 1
                script.title = series.series_title(script.title, series_key, episode)
                script.description = f"{script.description.rstrip()}\n\n{series.SERIES[series_key]['name']} #{episode}"
                if series.playlist_url(series_key):  # binge-watchers are the ones who subscribe
                    script.description += f"\n▶ Watch the whole series: {series.playlist_url(series_key)}"
                cta = "Part 2 tomorrow - follow so you don't miss it!" if is_part1 else series.SERIES[series_key]["cta"]
                if not is_part1 and not script_file:  # "Next in <series>: ..." gives viewers a reason to follow
                    nxt_topic = series.next_episode(s.topics_file, self.history, series_key, pick.key)
                    tease = series.tease_text(nxt_topic, self.llm) if nxt_topic else ""
                    if tease:
                        sname = series.SERIES[series_key]["name"]
                        if not LOOP_END:  # the tease stays in the description; spoken, it would break the loop
                            tease_line = f"Next in {sname}: {tease}. Follow so you don't miss it."
                            script.scenes[-1].narration = f"{script.scenes[-1].narration.rstrip()} {tease_line}"
                        script.description = f"{script.description.rstrip()}\nNext in {sname}: {tease}"
                        cta = "Follow for the next one!"
                        log.info("Next-episode tease: %s", tease)
                s = s.with_overrides(end_cta="" if LOOP_END else cta, music_pick=series.SERIES_MUSIC.get(series_key, ""))
                script.hashtags = arrange_hashtags(script.hashtags, pick.subject, pick.source,
                                                   theme=series.SERIES[series_key]["tag"])
                log.info("Series: %s #%d", series.SERIES[series_key]["name"], episode)

            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            folder = (s.out_path / f"{stamp}_{slugify(script.title)}").resolve()  # absolute: history outlives cwd
            work = folder / "work"
            work.mkdir(parents=True, exist_ok=True)
            (folder / "script.json").write_text(json.dumps(script.to_dict(), indent=2, ensure_ascii=False))

            self._leak_check(script)  # never let prompt/editor text reach the voice, captions or title
            speech = self._speak(script.narration, work, s)
            if s.min_seconds and speech.duration + END_PAD < s.min_seconds:
                raise RuntimeError(f"Voiceover is {speech.duration + END_PAD:.1f}s, shorter than MIN_SECONDS="
                                   f"{s.min_seconds}; video skipped (not uploaded)")
            total = round(speech.duration + END_PAD, 3)
            max_short = story_max or float(os.getenv("MAX_SHORT_SECONDS") or 55)  # best Shorts are 40-50 s; long ones get swiped
            if tease_line and s.height > s.width and total > max_short:  # the tease made it too long: drop the tease
                script.scenes[-1].narration = script.scenes[-1].narration.replace(" " + tease_line, "").rstrip()
                script.description = "\n".join(l for l in script.description.split("\n") if not l.startswith("Next in "))
                s = s.with_overrides(end_cta=series.SERIES[series_key]["cta"] if series_key else s.end_cta)
                log.info("Dropped the next-episode tease to stay under %.0fs", max_short)
                speech = self._speak(script.narration, work, s)
                total = round(speech.duration + END_PAD, 3)
            for _cut in range(2):  # too long: cut words (never add facts) instead of throwing the video away
                if not (s.quality_check and s.height > s.width and total > max_short and self.llm and not script_file):
                    break
                want = int(sum(len(sc.narration.split()) for sc in script.scenes) * (max_short - 6) / total)
                try:
                    lines = [sc.narration for sc in script.scenes]
                    r = self.llm.complete_json(
                        "You edit YouTube Shorts scripts. Reply with a single JSON object and nothing else.",
                        "Shorten this script to about %d words in total. Keep exactly %d lines in the same order, keep "
                        "line 1 as the hook, only REMOVE or tighten words - never add a fact, name or number.\n%s\n"
                        'Return JSON: {"lines": [...]}' % (want, len(lines), "\n".join(
                            f"{i + 1}. {l}" for i, l in enumerate(lines))), {})
                    new = [" ".join(str(x).split()) for x in (r or {}).get("lines") or []]
                    ok = len(new) == len(lines) and all(n for n in new) and all(
                        set(re.findall(r"\d[\d,.]*", n)) <= set(re.findall(r"\d[\d,.]*", o)) for n, o in zip(new, lines))
                    if ok and sum(len(n.split()) for n in new) < sum(len(o.split()) for o in lines):
                        for sc, n in zip(script.scenes, new):
                            sc.narration = n
                        log.info("Voiceover was %.1fs; shortened the script to %d words", total,
                                 sum(len(n.split()) for n in new))
                        speech = self._speak(script.narration, work, s)
                        total = round(speech.duration + END_PAD, 3)
                except Exception as e:
                    log.warning("Could not shorten the script: %s", str(e)[:120])
            if s.quality_check and s.height > s.width and max_short < total <= max_short + 2.5:
                # a second or two over: speed the voice up by at most ~6% (inaudible) instead of losing the video
                from . import tts as _tts
                factor = total / (max_short - 0.3)
                try:
                    speech.audio, speech.words, speech.duration = _tts.tempo(speech.audio, speech.words,
                                                                             speech.duration, factor)
                    log.info("Voiceover was %.1fs; sped up x%.3f to fit the %.0fs limit", total, factor, max_short)
                    total = round(speech.duration + END_PAD, 3)
                except Exception as e:
                    log.warning("Could not speed up the voice: %s", str(e)[:120])
            if s.quality_check and s.height > s.width and total > max_short:  # skip BEFORE spending minutes on visuals
                raise RuntimeError(f"Voiceover is {total:.1f}s, longer than the {max_short:.0f}s limit; video skipped "
                                   "(not uploaded)")
            timeline = scene_timeline([sc.narration for sc in script.scenes], speech.words, total, s.language)
            T = s.transition_seconds if s.transition != "none" else 0.0
            jobs = [(script.scenes[st.index].search_query, script.scenes[st.index].image_prompt, st.duration + T)
                    for st in timeline]
            visuals = Visuals(s, self.history.used_media())
            if visuals.prefer_ai(f"{pick.subject} {script.topic} {script.title}"):
                log.info("Visuals: AI images first (topic has little real stock footage)")
            visuals.topic = commons_subject(sources, script.topic or pick.subject)
            if series_key in REAL_PHOTO_SERIES:
                visuals.prefer_commons(visuals.topic)
                log.info("Visuals: real Wikimedia Commons photos first (%s)", visuals.topic)
            # story episodes bring their own pictures/clips (scene "media"); everything else is searched/generated
            fixed = {}
            for k, st in enumerate(timeline):
                mf = Path(script.scenes[st.index].media) if script.scenes[st.index].media else None
                if mf and mf.exists():
                    from . import safety
                    from .media import MediaItem, VIDEO_EXT
                    kind = "video" if mf.suffix.lower() in VIDEO_EXT else "image"
                    bad, why = safety.media_unsafe(mf, kind, ffmpeg.ffmpeg_bin())
                    if bad:
                        log.warning("Scene %d: own %s rejected by the nudity check (%s)", k + 1, kind, why)
                        continue
                    fixed[k] = MediaItem("local", str(mf), kind, path=mf, query=mf.name)
            rest = [j for k, j in enumerate(jobs) if k not in fixed]
            found = iter(visuals.for_scenes(rest, script.topic, work / "media") if rest else [])
            media = [fixed[k] if k in fixed else next(found) for k in range(len(jobs))]
            if fixed:
                log.info("Visuals: %d of %d scenes use the episode's own pictures/clips", len(fixed), len(jobs))

            chunks = caption_chunks(speech.words, s.caption_max_words, total=total)
            where = place_tag(ctx if not script_file else "") if series_key in LOCATION_SERIES else ""
            if where:
                log.info("Location tag: %s", where)
            badge = f"{series.SERIES[series_key]['name']} #{episode}" if series_key and not script_file \
                and (os.getenv("SERIES_BADGE") or "true").lower() == "true" else ""
            plan = build_overlays(s, chunks, total, script.hook_text, work, location=where, badge=badge)
            video = folder / "short.mp4"
            render_video(s, media, [st.duration for st in timeline], speech.audio, total, plan, video, work)

            info = ffmpeg.probe(video)
            if (info["width"], info["height"]) != s.resolution or abs(info["duration"] - total) > 0.5:
                raise RuntimeError(f"Render check failed: got {info['width']}x{info['height']} "
                                   f"{info['duration']:.2f}s, expected {s.width}x{s.height} {total:.2f}s")
            if s.quality_check:
                qc.check(video, min_seconds=s.min_seconds, max_seconds=max_short + 1 if s.height > s.width else 0,
                         scene_kinds=None if (s.offline or s.width > s.height) else [m.kind for m in media], end_pad=END_PAD)
            # last line of defence: no frame of the finished video may show nudity (Mega Man Short, Dec 4 2026)
            from . import ffmpeg as _ff, safety
            bad, why = safety.video_unsafe(video, _ff.ffmpeg_bin())
            if bad:
                raise RuntimeError(f"Nudity check failed ({why}); video NOT uploaded")
            extract_frame(video, min(1.2, total / 3), folder / "cover.jpg")
            # closed captions for YouTube (readable sentence-sized lines, not the 3-word on-screen chunks)
            (folder / "captions.srt").write_text(srt(caption_chunks(speech.words, 8, max_chars=42, total=total)),
                                                 encoding="utf-8")

            title = final_title(script)
            description = final_description(script, visuals.credits, s)
            if sources:
                seen, links = set(), []
                for t_, u in sources:
                    if u and u not in seen:
                        seen.add(u)
                        links.append(f"- {u}")
                description = description + "\n\nSources:\n" + "\n".join(links[:3])
            if visuals.photo_credits:
                description += "\n\nPhotos (Wikimedia Commons):\n" + "\n".join(
                    f"- {c}" for c in dict.fromkeys(visuals.photo_credits))
            if (work / "HOOK_CLIP_USED").exists():
                from . import hookclip
                description += "\n\n" + hookclip.DISCLOSURE
            description = description[:4900]
            meta = {
                "title": title, "description": description, "tags": script.tags,
                "category_id": script.category_id, "language": s.language,
                "topic": script.topic, "source": pick.source, "style": script.style,
                "duration": round(info["duration"], 2), "resolution": f"{s.width}x{s.height}",
                "llm": writer,
                "voice": f"{speech.engine}:{speech.voice}", "timing": speech.timing,
                "visuals": [{"source": m.source, "id": m.id, "kind": m.kind, "query": m.query} for m in media],
                "created_at": now_iso(),
            }
            try:  # translated title/description for viewers in other languages (pairs with automatic dubbing)
                from . import localize
                blurb = script.description.strip().split("\n\n")[0].strip()
                rest = description[len(blurb):].lstrip("\n") if description.startswith(blurb) else ""
                loc = localize.build(self.llm, title, blurb, rest) if blurb and not script_file else {}
                if loc:
                    meta["localizations"] = loc
            except Exception as e:
                log.warning("Translations skipped: %s", str(e)[:120])
            (folder / "metadata.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False))

            rid = self.history.add_video(
                subject=pick.subject, source=pick.source, topic=script.topic, style=script.style,
                language=s.language, title=title, description=description, tags=script.tags,
                folder=str(folder), video_path=str(video), duration=info["duration"],
                llm=meta["llm"], voice=meta["voice"], status="rendered", series=series_key)
            self.history.mark_media([m.key for m in media if m.source not in REUSABLE_SOURCES])
            if pick.key:
                self.history.mark_topic(pick.key)
            if not os.getenv("KEEP_WORK"):
                shutil.rmtree(work, ignore_errors=True)

            took = time.time() - t0
            log.info("Rendered %s (%.1fs video) in %.0fs -> %s", title, info["duration"], took, video)
            result = Result(True, title, folder, video, "rendered", seconds=took, record_id=rid)
            if upload:
                self.upload_record(rid, result)
            return result
        except (youtube.NotAuthorized, LLMConfigError, KeyboardInterrupt):
            raise  # setup problems stop the run instead of failing every video the same way
        except Exception as e:
            log.error("Video failed: %s", redact(e), exc_info=log.isEnabledFor(logging.DEBUG))
            try:  # a topics.txt line that fails twice is set aside, so it can't block the rest of the day
                p_ = locals().get("pick")
                if p_ is not None and getattr(p_, "key", "") and getattr(p_, "source", "") == "file" and not topic:
                    if self.history.topic_used("fail:" + p_.key):
                        self.history.mark_topic(p_.key)
                        log.warning("Topic set aside after 2 failed tries: %s", p_.subject[:80])
                    else:
                        self.history.mark_topic("fail:" + p_.key)
            except Exception:
                pass
            try:  # for the run summary on GitHub: which videos were skipped and why
                what = locals().get("script")
                what = getattr(what, "title", "") or getattr(locals().get("pick"), "subject", "") or "?"
                (self.s.data_path / "logs").mkdir(parents=True, exist_ok=True)
                why = " ".join(str(redact(e)).split())[:300]
                with open(self.s.data_path / "logs" / "skipped.log", "a", encoding="utf-8") as fh:
                    fh.write(f"{now_iso()}\t{' '.join(str(what).split())[:80]}\t{why}\n")
            except Exception:
                pass
            return Result(False, folder=folder, status="failed", error=redact(e), seconds=time.time() - t0)

    def _verify(self, script: Script, ctx: str, subject: str) -> Script:
        """Mechanical accuracy gate after the AI fact-check: numbers/years/names must appear in the sources."""
        if self.llm.fallback_used:
            raise RuntimeError("Fact-check had to use the backup model; video skipped to keep accuracy")
        allowed = f"{subject} {datetime.now().year}"
        lines = [sc.narration for sc in script.scenes] + [script.title]
        tidx = len(lines) - 1  # titles are Title Case, so only their numbers are checked
        probs = [(i, n, [] if i == tidx else b) for i, n, b in verify.unsupported(lines, ctx, allowed)]
        probs = [p for p in probs if p[1] or len(p[2]) >= 2]
        if not probs:
            log.info("Accuracy check: every number and name is in the sources")
            return self._judge(script, ctx, subject)
        log.info("Accuracy check: %d line(s) have details not in the sources: %s", len(probs),
                 "; ".join(f"{i + 1}: {', '.join(n + b)}" for i, n, b in probs))
        lines = verify.repair(self.llm, lines, ctx, probs)
        *narr, title = lines
        for sc, t in zip(script.scenes, narr):
            sc.narration = clean_narration(t) or sc.narration
        title = title.strip()
        if title and len(title) <= 65 and not title.endswith(".") and title != script.title:
            script.title = title
        still = [p for p in verify.unsupported([sc.narration for sc in script.scenes] + [script.title], ctx, allowed)
                 if p[1]]
        if not still:
            log.info("Accuracy check: repaired")
            return self._judge(script, ctx, subject)
        idx = [i for i, _, _ in still]
        title_bad = len(script.scenes) in idx
        body = [i for i in idx if i < len(script.scenes)]
        if title_bad or len(body) > 1 or 0 in body or len(script.scenes) - len(body) < 5:
            raise RuntimeError("Unsupported numbers remain after repair (" + "; ".join(
                f"{i + 1}: {', '.join(n)}" for i, n, _ in still) + "); video skipped to keep accuracy")
        dropped = script.scenes.pop(body[0])
        log.info("Accuracy check: removed a line with an unsupported number: %s", dropped.narration)
        return self._judge(script, ctx, subject)

    def _judge(self, script: Script, ctx: str, subject: str, retry: bool = True) -> Script:
        """Strict editor review: any unsupported, speculative or misattributed claim -> fix by removing that line
        (only if it is not the hook and enough lines remain); a flagged title/description -> the video is skipped."""
        lines = [sc.narration for sc in script.scenes]
        try:
            self.reviewer.fallback_used = False
            flags = verify.judge(self.reviewer, f"{script.topic} ({subject})", lines, script.title, script.description,
                                 ctx)
        except Exception as e:
            raise RuntimeError(f"Editor review failed ({e}); video skipped to keep accuracy")
        if self.reviewer.fallback_used:
            raise RuntimeError("Editor review used the backup model; video skipped to keep accuracy")
        if not flags:
            log.info("Editor review: approved")
            return script
        log.info("Editor review flagged: %s", "; ".join(f"{i}: {r}" for i, r in flags))
        meta = [i for i, _ in flags if i.upper().startswith(("TITLE", "DESC"))]
        idx = sorted({int(m.group(1)) - 1 for i, _ in flags for m in [re.match(r"L(\d+)", i.upper())] if m}, reverse=True)
        if (meta or 0 in idx or len(idx) > 2 or len(script.scenes) - len(idx) < 5) and retry:
            # one rewrite of just the flagged items from the notes, then a fresh review (cheaper than a new topic)
            items = {f"L{i + 1}": sc.narration for i, sc in enumerate(script.scenes)}
            items.update(TITLE=script.title, DESCRIPTION=script.description)
            try:
                fixed = verify.rewrite_flagged(self.llm, items, ctx, [(i.upper().split(":")[0].strip(), r)
                                                                       for i, r in flags])
            except Exception as e:
                fixed = None
                log.warning("Editor rewrite failed: %s", str(e)[:120])
            if fixed and not self.llm.fallback_used:
                for i, sc in enumerate(script.scenes):
                    sc.narration = clean_narration(fixed[f"L{i + 1}"]) or sc.narration
                t2 = fixed["TITLE"].strip()
                if t2 and len(t2) <= 65:
                    script.title = t2
                script.description = fixed["DESCRIPTION"] or script.description
                log.info("Editor review: rewrote %d flagged item(s) from the notes; reviewing again", len(flags))
                return self._judge(script, ctx, subject, retry=False)
        if meta or 0 in idx or len(idx) > 2 or len(script.scenes) - len(idx) < 5:
            raise RuntimeError("Editor review found inaccurate claims (" + "; ".join(f"{i}: {r}" for i, r in flags)
                               + "); video skipped")
        for k in idx:
            if 0 <= k < len(script.scenes):
                log.info("Editor review: removed line %d: %s", k + 1, script.scenes.pop(k).narration)
        return script

    # ------------------------------------------------------------------ uploading
    def quota_left(self) -> int:
        # Shorts runs count only Shorts; the (landscape) long-video run counts everything
        return self.s.daily_upload_limit - self.history.uploads_since(quota_day_start(),
                                                                       shorts_only=self.s.height > self.s.width)

    def upload_record(self, rid: int, result: Result | None = None) -> str:
        rec = self.history.get(rid)
        if not rec or not rec.get("video_path") or not Path(rec["video_path"]).exists():
            log.error("Video #%s has no file to upload", rid)
            return "missing"
        if self.quota_left() <= 0:
            log.warning("Daily upload limit (%d) reached — video #%d queued for tomorrow", self.s.daily_upload_limit, rid)
            self.history.update_video(rid, status="queued")
            if result:
                result.status = "queued"
            return "queued"
        folder = Path(rec["folder"])
        meta = json.loads((folder / "metadata.json").read_text()) if (folder / "metadata.json").exists() else {}
        publish = youtube.next_publish_slot(self.s, self.history.scheduled_times())
        from . import hookclip  # an AI-animated opening shot must be declared as altered/synthetic content
        upload_s = self.s.with_overrides(synthetic_media=True) if hookclip.DISCLOSURE in (rec["description"] or "") \
            else self.s
        body = youtube.build_body(upload_s, rec["title"], rec["description"] or "",
                                  json.loads(rec["tags"] or "[]"), meta.get("category_id", "27"),
                                  meta.get("language", self.s.language), publish)
        if meta.get("localizations"):
            body["localizations"] = meta["localizations"]
        pid = series.playlists().get(rec.get("series") or "", "")
        try:
            resp = youtube.upload(self.s.with_overrides(playlist_id=pid) if pid else self.s,
                                  Path(rec["video_path"]), body)
        except youtube.QuotaExceeded:
            log.warning("YouTube quota exhausted — video #%d queued", rid)
            self.history.update_video(rid, status="queued")
            if result:
                result.status = "queued"
            return "queued"
        except youtube.NotAuthorized:
            raise
        except Exception as e:
            log.error("Upload of #%d failed: %s", rid, e)
            self.history.update_video(rid, status="failed", error=str(e)[:500])
            if result:
                result.status, result.error = "upload-failed", str(e)
            return "failed"
        vid = resp.get("id")
        status = "scheduled" if publish else "uploaded"
        publish_iso = youtube.to_rfc3339(publish) if publish else None
        fields = dict(status=status, youtube_id=vid, uploaded_at=now_iso(), publish_at=publish_iso, error=None)
        if not self.s.keep_videos:
            Path(rec["video_path"]).unlink(missing_ok=True)
            fields["video_path"] = None
        self.history.update_video(rid, **fields)
        cc = folder / "captions.srt"
        if vid and cc.exists() and (os.getenv("UPLOAD_CAPTIONS") or "true").lower() == "true":
            youtube.upload_captions(self.s, vid, cc, meta.get("language", self.s.language))
        when = f", goes public {publish.strftime('%a %d %b %H:%M %Z')}" if publish else ""
        log.info("%s: https://youtube.com/shorts/%s%s", status.capitalize(), vid, when)
        if result:
            result.status, result.youtube_id, result.publish_at = status, vid, publish_iso
        return status

    def flush_queue(self, include_rendered: bool = False) -> int:
        statuses = ("queued", "rendered") if include_rendered else ("queued",)
        done = 0
        for rec in self.history.pending_uploads(statuses):
            if self.quota_left() <= 0:
                break
            if self.upload_record(rec["id"]) in ("uploaded", "scheduled"):
                done += 1
        return done

    # ------------------------------------------------------------------ autopilot
    def autopilot(self, *, count: int | None = None, once: bool = False, upload: bool | None = None,
                  topic: str | None = None, source: str | None = None) -> int:
        s = self.s
        upload = s.upload if upload is None else upload
        produced, batch, empty_batches, failed, llm_limited = 0, 0, 0, 0, 0
        max_failed = int(os.getenv("MAX_FAILED_PER_RUN") or 6)  # protects the free LLM's daily token limit
        mode = "upload" if upload else "no-upload"
        _ = self.llm  # fail fast on LLM configuration problems
        log.info("Autopilot started (%s, batch %d, workers %d%s)", mode, s.batch_size, s.workers,
                 f", target {count}" if count else "")
        try:
            while True:
                batch += 1
                if upload:
                    self.flush_queue()
                    if self.quota_left() <= 0 and self.history.pending_uploads():
                        wait = seconds_until_quota_reset()
                        log.info("Upload limit reached and videos are queued; sleeping %.1fh until quota resets",
                                 wait / 3600)
                        # Sleep in 1-minute naps against the wall clock: on macOS a single long sleep pauses while
                        # the Mac is asleep, so waking late would delay uploads by hours. time.time() keeps counting.
                        until = time.time() + wait
                        while time.time() < until:
                            time.sleep(max(1.0, min(60.0, until - time.time())))
                        log.info("Quota reset reached; resuming")
                        continue
                n = s.batch_size if count is None else min(s.batch_size, count - produced)
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(s.workers, n)) as ex:
                    futs = [ex.submit(self.make, topic, source=source, upload=upload) for _ in range(n)]
                    results = [f.result() for f in futs]
                ok = sum(r.ok for r in results)
                produced += ok
                log.info("Batch %d: %d/%d succeeded (total %d)", batch, ok, n, produced)
                empty_batches = empty_batches + 1 if ok == 0 else 0
                failed += n - ok
                max_backup = int(os.getenv("MAX_ON_BACKUP") or 3)
                llm = self._llm
                if (llm is not None and llm.providers and str(llm.providers[0]) in getattr(llm, "exhausted", set())
                        and produced >= max_backup and not once):
                    log.warning("Main AI model is at its daily limit: stopping at %d videos today (quality first); "
                                "tomorrow's run makes the full set", produced)
                    break
                llm_limited += sum(1 for r in results if not r.ok and "backup model" in (r.error or ""))
                if llm_limited >= 2:
                    log.error("The main AI model has hit its free daily limit - stopping; the next run will continue")
                    break
                if failed >= max_failed and not (count is not None and produced >= count):
                    log.error("%d videos failed the checks in this run - stopping to save the AI's daily limit; "
                              "the next run will continue", failed)
                    break
                if once or (count is not None and produced >= count):
                    break
                if empty_batches >= 5:
                    log.error("Five batches in a row produced nothing — stopping. Check the log above.")
                    break
                if s.batch_delay:
                    log.info("Next batch in %ds", s.batch_delay)
                    time.sleep(s.batch_delay)
        except KeyboardInterrupt:
            log.info("Stopped by user.")
        return produced
