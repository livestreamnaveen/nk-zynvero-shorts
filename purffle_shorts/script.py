"""AI scriptwriting: one LLM call returns the whole Short — hook, scenes with per-scene footage
queries, title, description, hashtags and tags — so everything describes the same video."""

from __future__ import annotations

import json
import logging
import random
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import Settings
from .utils import clean_narration, strip_emoji, truncate_words

log = logging.getLogger("purffle")

LANGUAGES = {
    "en": "English", "es": "Spanish", "fr": "French", "de": "German", "it": "Italian", "pt": "Portuguese",
    "hi": "Hindi", "ta": "Tamil", "te": "Telugu", "bn": "Bengali", "mr": "Marathi", "ur": "Urdu",
    "ar": "Arabic", "ru": "Russian", "ja": "Japanese", "ko": "Korean", "zh": "Chinese (Mandarin)",
    "id": "Indonesian", "tr": "Turkish", "nl": "Dutch", "pl": "Polish", "vi": "Vietnamese", "th": "Thai",
    "fil": "Filipino", "uk": "Ukrainian", "sv": "Swedish",
}

STYLES = {
    "facts": "Rapid-fire surprising facts about one specific subject, each one more surprising than the last.",
    "story": "A tight true story: a hook that opens a loop, rising tension, then a satisfying twist or payoff.",
    "listicle": "A top-3 countdown (number 3, number 2, number 1) where number 1 is the most surprising.",
    "myth": "Myth vs. fact: state a belief most people hold, then bust it with clear evidence.",
    "quiz": "Open with a question the viewer will try to answer, build suspense, reveal the answer at the end.",
    "motivational": "A punchy real-life micro-story or principle that ends with a memorable one-line takeaway.",
    "news": "Explain a current story neutrally: what happened, why it matters, what happens next.",
    "explainer": "Explain one idea so a 12-year-old gets it, using one vivid analogy.",
}
AUTO_STYLES = ["facts", "facts", "story", "story", "listicle", "myth", "quiz", "explainer"]

# YouTube video category ids
CATEGORIES = {
    "education": "27", "science": "28", "entertainment": "24", "people": "22", "howto": "26",
    "news": "25", "gaming": "20", "autos": "2", "sports": "17", "travel": "19", "comedy": "23",
    "film": "1", "music": "10", "pets": "15",
}

SCRIPT_SCHEMA = {
    "type": "object",
    "properties": {
        "topic": {"type": "string"},
        "title": {"type": "string"},
        "hook_text": {"type": "string"},
        "scenes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "narration": {"type": "string"},
                    "search_query": {"type": "string"},
                    "image_prompt": {"type": "string"},
                },
                "required": ["narration", "search_query", "image_prompt"],
                "additionalProperties": False,
            },
        },
        "description": {"type": "string"},
        "hashtags": {"type": "array", "items": {"type": "string"}},
        "tags": {"type": "array", "items": {"type": "string"}},
        "category": {"type": "string", "enum": list(CATEGORIES)},
    },
    "required": ["topic", "title", "hook_text", "scenes", "description", "hashtags", "tags", "category"],
    "additionalProperties": False,
}

WORDS_PER_SECOND = 2.6


@dataclass
class Scene:
    narration: str
    search_query: str
    image_prompt: str = ""
    media: str = ""  # a ready local picture/clip for this scene (story episodes); empty = search/generate one


@dataclass
class Script:
    topic: str
    title: str
    hook_text: str
    scenes: list[Scene]
    description: str
    hashtags: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    category: str = "education"
    style: str = "facts"
    language: str = "en"

    @property
    def narration(self) -> str:
        return " ".join(s.narration for s in self.scenes)

    @property
    def category_id(self) -> str:
        return CATEGORIES.get(self.category, "27")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> Script:
        d = dict(d)
        d["scenes"] = [Scene(**s) for s in d.get("scenes", [])]
        return cls(**d)


FILLER = re.compile(
    r"\b(some (?:people )?(?:claim|say|believe|speculate)|many (?:believe|say)|others (?:believe|speculate|claim)"
    r"|rumou?red|it is said|remains? a (?:mystery|secret)|shrouded in mystery|closely guarded secret"
    r"|secrets? revealed|you won'?t believe|little did)\b", re.I)


def quality_issues(script: Script) -> list[str]:
    """Cheap checks for vague, fact-free scripts (small LLMs pad with 'some claim...' filler)."""
    issues = []
    filler = FILLER.findall(script.narration)
    if filler:
        issues.append(f"{len(filler)} vague filler phrase(s)")
    concrete = 0
    for sc in script.scenes:
        words = re.findall(r"[A-Za-z0-9'][\w'-]*", sc.narration)
        names = [w for i, w in enumerate(words) if i > 0 and w[0].isupper() and w != "I"]
        if re.search(r"\d", sc.narration) or names:
            concrete += 1
    if script.scenes and concrete < 0.4 * len(script.scenes):
        issues.append(f"only {concrete}/{len(script.scenes)} scenes have a concrete fact")
    return issues


def fact_check(llm, script: Script, context: str) -> tuple[Script, int]:
    """Second pass: check every narration line against the sources; fix or soften anything unsupported,
    exaggerated or contradictory. Returns (script, number_of_lines_changed). Any problem -> original script."""
    lines = [sc.narration for sc in script.scenes]
    system = ("You are a meticulous fact-checker for short educational videos. "
              "You reply with a single JSON object and nothing else.")
    user = ("Sources:\n" + context.strip()[:9000] + "\n\nNarration lines:\n" +
            "\n".join(f"{i + 1}. {t}" for i, t in enumerate(lines)) +
            f"\n\nTitle: {script.title}\nDescription: {script.description}" +
            f"""

Check every line against the sources and well-established knowledge.
- If a claim is wrong, exaggerated, a common myth, or contradicts another line, rewrite that line so it is accurate
  (e.g. prefer "suggests"/"about" over overclaims; fix wrong comparisons and numbers).
- If a claim cannot be supported, replace it with a supported fact from the sources.
- Every number, date and proper name must appear in the sources; fix or remove any that do not.
- Mythology: if a detail depends on the version of the text, say which version (e.g. "In Valmiki's Ramayana").
- Keep lines that are fine EXACTLY as they are. Keep each line about the same length and in the same style.
- Keep exactly {len(lines)} lines, same order. Line 1 must stay a punchy hook.
- Also check the Title and Description: they must not contradict the corrected lines or the sources
  (fix wrong numbers or exaggerations). Title max 42 characters, no hashtags. Description 2-3 sentences plus one
  question, no hashtags. Return them unchanged if they are fine.
Return JSON: {{"lines": [ ...{len(lines)} strings... ], "title": "...", "description": "...", "changed": [line numbers you changed]}}""")
    try:
        data = llm.complete_json(system, user, {})
        new = [clean_narration(str(x)) for x in (data.get("lines") or [])]
    except Exception:
        return script, 0
    if len(new) != len(lines) or any(not t for t in new):
        return script, 0
    changed = 0
    for sc, t in zip(script.scenes, new):
        if t != sc.narration:
            sc.narration, changed = t, changed + 1
    title = re.sub(r"[<>\"“”]|#\w+", "", strip_emoji(str(data.get("title") or ""))).strip(" '-:")
    if title and len(title) <= 90 and title != script.title:
        script.title, changed = title, changed + 1
    desc = re.sub(r"(?<!\w)#\w+", "", strip_emoji(str(data.get("description") or ""))).strip()
    if desc and desc != script.description:
        script.description, changed = desc, changed + 1
    return script, changed


def pick_style(settings: Settings, source: str) -> str:
    if settings.style in STYLES:
        return settings.style
    if source in ("trending", "file"):   # current-events topics: plain factual news, not quiz/"secrets"
        return "news"
    if source == "manual":
        return "facts"
    if source in ("wikipedia", "reddit"):
        return "story"
    return random.choice(AUTO_STYLES)


def build_prompt(subject: str, style: str, settings: Settings, avoid: list[str], context: str = "") -> tuple[str, str]:
    lang = LANGUAGES.get(settings.language, settings.language)
    words = int(settings.target_seconds * (getattr(settings, "speech_wps", 0) or WORDS_PER_SECOND))
    shorts = settings.height > settings.width
    # Shorts: a new visual every ~2.4 s keeps viewers watching (still frames are where they swipe); landscape ~5.5 s
    n_scenes = max(8, min(16, round(settings.target_seconds / 2.4))) if shorts else max(4, min(10, round(settings.target_seconds / 5.5)))
    max_words = int(words * (1.15 if settings.height > settings.width else 1.3))  # Shorts: keep them tight
    per_scene = -(-words // n_scenes)  # words each scene needs so the total reaches the target
    pace_rule = (f"Every scene's narration is ONE punchy sentence of {per_scene}-{per_scene + 4} words (a new visual "
                 f"every ~2 seconds)." if shorts else
                 f"Every scene's narration is exactly 2 full sentences totalling {per_scene}-{per_scene + 5} words.")
    system = (
        "You are a top YouTube Shorts scriptwriter and editor. You write fast, factual, highly "
        "re-watchable vertical videos. You reply with a single JSON object and nothing else."
    )
    avoid_block = ""
    if avoid:
        avoid_block = "Do NOT repeat any of these recent videos:\n" + "\n".join(f"- {a}" for a in avoid[:40]) + "\n\n"
    ctx = f"Background information (your main source; never contradict it):\n{context.strip()}\n\n" if context else ""
    fact_rule = ("Every factual claim (numbers, dates, names, causes, what something looks like or did) must come from "
                 "the Background information - an editor checks each line against it and rejects the video otherwise. "
                 "Do not add outside details, even well-known ones; never invent numbers, dates, names or quotes."
                 if context else "Only well-established facts; no made-up statistics, quotes or claims.")
    user = f"""Write one YouTube Short.

Subject: {subject}
If the subject is broad, choose ONE specific, surprising, lesser-known topic inside it.
Format: {STYLES[style]}
Audience: {settings.audience}
Language: {lang} for narration, title, hook_text and description. search_query and image_prompt are ALWAYS English.

{ctx}{avoid_block}Rules:
- LENGTH IS MANDATORY: total narration between {words} and {max_words} words (~{settings.target_seconds} seconds spoken). Scripts outside that range are rejected.
- Write exactly {n_scenes} scenes. {pace_rule} Count the words in each scene before replying.
- Scene 1 is the hook and decides whether viewers swipe away (our best Shorts kept 60%+, dull openings under 40%). Under 10 words, open with the subject's NAME or the most dramatic fact, and create a curiosity gap the video then pays off: a contradiction, a stake or a "how is that possible?" moment. Good: "Nintendo hid the hero's identity until the very last screen." "These 100-tonne stones fit so tightly a blade can't slip between them." "One cartoon flash sent hundreds of kids to hospital." Bad (flat, encyclopedia-style): "Gandikota's canyon narrows to 100 metres." "The Qanat is an underground canal." The hook states a sourced fact plainly and boldly - no "one theory", "may" or "suggests" in scene 1 (save any uncertainty for the later scenes). Never a greeting, never "In this video", never a vague question. Scene 1's search_query and image_prompt show the most striking, bright, instantly recognisable visual of the subject (the strongest first frame).
- EVERY scene contains at least one concrete fact: a specific name, number, date or place. {fact_rule}
- Never leave out the twist: if the background says something lost, destroyed or vanished was later found, rebuilt, restored, replicated or solved, say so (e.g. "the original vanished in 1945 - a full replica opened in 2003"). A video that implies it is still lost when it is not is misleading.
- Never overclaim: for debated or uncertain findings say "suggests" or "may", never "proves"; never contradict the dates or facts in the sources.
- Keep it non-political: no politicians, political parties, elections or government leaders.
- Hindu epics and Puranas: when a detail differs between versions, name the source (e.g. "In Valmiki's Ramayana", "In the Mahabharata", "In Tamil tradition"); never present a regional retelling or a TV-serial version as the original text, and label legends as legends.
- Use ONLY numbers, measurements, dates and names that appear in the background facts above - never from memory, not even "well-known" ones; if the facts don't give a number, leave it out. Keep each number attached to exactly what the facts measure (a wheel's diameter is not the temple's height).
- How something was built, moved or used: if the facts give competing theories, say "one theory is" or "the leading theory"; never present one method as certain unless the facts do.
- Wars, disasters, crimes or deaths: stay factual and educational; state tolls plainly, no graphic or gory detail.
- BANNED vague filler: "some claim", "some say", "many believe", "others speculate", "rumored", "it is said", "remains a mystery", "shrouded in mystery", "closely guarded secret", "secrets revealed", "you won't believe". State facts plainly. Never speculate, never invent.
- The last scene lands the payoff and ends with a line that echoes the hook, so the video loops seamlessly on replay. No "follow"/"subscribe" lines (an on-screen call to action is added automatically).
- Narration is spoken by a voice: no emojis, hashtags, labels, brackets or stage directions.
- Units: use METRIC units (metres, kilometres, kilograms, tonnes, °C); if the source uses feet, miles or pounds, convert them. Two-thirds of our viewers are in the US, so when a measurement is the HOOK (scene 1 or hook_text), also give the US figure once, e.g. "a gorge 300 metres deep, almost 1,000 feet" or hook_text "1,000-FOOT GORGE?".
- Punctuate for the ear - the voice only pauses where the text is punctuated: end EVERY sentence with a full stop or question mark, and put a comma at every natural breath (after an opening phrase like "In 1983," or "Inside the temple,", between two clauses, between list items, before "but", "so", "yet"). No dashes, ellipses, semicolons or run-on sentences.
- search_query: 2-4 English words naming something VISIBLE that a stock-footage site (Pexels) really has: an object, place, animal, landscape or action (e.g. "octopus underwater", "old library books", "Hindu temple carvings", "Indian sage meditating", "oil lamps diya"). Never names of people, characters, events or organisations; never abstract ideas ("redemption", "devotion", "awakening", "mystery"). For Indian topics include "Indian" or "India".
- image_prompt: one vivid English sentence for an AI image of exactly this scene: name the specific subject and show the right era, place, culture, clothing and setting (e.g. "Sage Valmiki in saffron robes writing on palm leaves in an ancient Indian forest ashram at dawn"). No text or letters, no gore.
- The subject must be a documented fact or a well-known documented mystery. Never build a video on a speculative or fringe claim (one the sources only say "may", "might" or "some researchers suggest"), and never present a legend or a hypothesis as a discovery.
- REACH: when choosing what to focus on, prefer (only if the facts support it): a documented superlative ("world's only", "oldest", "largest", "wettest"), a "how was this possible?" engineering or natural puzzle, or a proud, verifiable India angle (e.g. how early or advanced something was). Never inflate a fact to make it a superlative.
- ANGLE: frame the video with one of these four angles (what our 1,000+ view Shorts all had): (1) something nobody can fully explain, (2) a scandal, cover-up, ban or betrayal, (3) something lost, buried, destroyed or vanished, (4) a feat or hidden mechanism that seems impossible. Plain trivia (who carved it, why it was gold, why two versions, how big it is) does NOT qualify. Lead scene 1 and the title with that angle.
- Build the whole video around ONE specific surprising, little-known or puzzling detail of the subject (a hidden feature, an unexplained design, a forgotten event, a record, a strange fact) and answer it with facts. Never a plain retelling of a well-known story, never a news summary. For mythology, pick the lesser-known detail (a place that still exists, a hidden meaning, a surprising link to history or science) and label legends as legends.
- title: SHORT - max 42 characters (our best Shorts have ~30). Name ONE specific thing and open a curiosity gap with a question or a bold claim, e.g. "Who Built This Sahara Fortress?", "Lost Nintendo Console", "The Atari Cartel Scandal", "The Temple Whose Wheels Tell Time". Never start with a number or a measurement ("How a 32-meter..."), never "What X Revealed About Y". Honest and factual, no clickbait lies, no hashtags, no quotes.
- hook_text: max 6 words shown big on screen from second 0, over the first photo: a question or a shocking claim about what the viewer is looking at, naming it (e.g. "This temple tells time?", "Why are 300 skeletons here?"). Never generic.
- description: 2-3 sentences, then END with ONE easy either/or question with two short options about this subject that anyone can answer in one word (e.g. "Would you rather own the gold Zelda cartridge or the Nintendo PlayStation?", "Engineering genius or lucky accident - what do you think?"). It must be the last sentence and end with '?'. No hashtags.
- hashtags: 3-5 relevant hashtags. tags: 8-15 search keywords.
- category: one of {", ".join(CATEGORIES)}.

Return JSON with keys: topic, title, hook_text, scenes (array of {{narration, search_query, image_prompt}}), description, hashtags, tags, category."""
    if getattr(settings, "extra_prompt", ""):
        user += "\n" + settings.extra_prompt
    return system, user


def _as_list(val, split_spaces: bool = True) -> list[str]:
    """LLMs sometimes return '#a #b' or 'a, b' instead of a list; iterating that string gave '#a #b' -> '#a','#b' bugs."""
    if not val:
        return []
    if isinstance(val, str):
        return [x for x in re.split(r"[,\n]+|\s+(?=#)" if not split_spaces else r"[,\s]+", val) if x.strip()]
    return [str(x) for x in val]


# Fixed theme hashtag per niche/source, so every video in a theme shares one tag (first match wins).
THEME_HASHTAGS = [
    (r"ocean", "#OceanMysteries"),
    (r"temple", "#IndianTemples"),
    (r"ritual|festival|hindu", "#Hinduism"),
    (r"mytholog|ramayana|mahabharata|gita|astra", "#IndianMythology"),
    (r"king|empire", "#IndianHistory"),
    (r"space|universe", "#Space"),
    (r"science", "#ScienceFacts"),
    (r"animal", "#AnimalFacts"),
    (r"civili[sz]ation|lost cit", "#AncientHistory"),
    (r"dark history", "#DarkHistory"),
    (r"myster", "#UnsolvedMysteries"),
    (r"\bgam(e|es|ing)\b|nintendo|atari|sega|console|playstation|mario|zelda|pok[eé]mon", "#Gaming"),
]
SOURCE_HASHTAGS = {"wikipedia": "#OnThisDay", "reddit": "#DidYouKnow"}


def theme_hashtag(subject: str, source: str) -> str:
    if source in SOURCE_HASHTAGS:
        return SOURCE_HASHTAGS[source]
    for pat, tag in THEME_HASHTAGS:
        if re.search(pat, subject or "", re.I):
            return tag
    return "#DidYouKnow"


def arrange_hashtags(tags: list[str], subject: str, source: str, limit: int = 6, theme: str = "") -> list[str]:
    """Order: topic tag, theme tag, 2 more topic tags, #shorts #short (YouTube shows the first 3 above the title)."""
    known = {t.lower() for _, t in THEME_HASHTAGS} | {t.lower() for t in SOURCE_HASHTAGS.values()} | {"#gamingnews"}
    if theme:  # series theme wins; drop any other automatic theme tag added earlier
        tags = [t for t in tags if t.lower() not in known]
    theme = theme or theme_hashtag(subject, source)
    # Dec 2026: '#KuldharaIndianruinsRajasthanvillagemysteriousdisappearance...' - a whole sentence glued into one tag
    topic = [t for t in tags if t.lower() not in ("#shorts", "#short", theme.lower()) and len(t) <= 25]
    out, seen = [], set()
    for t in topic[:1] + [theme] + topic[1:3] + ["#shorts", "#short"]:
        if t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out[:limit]


def _clean_tag(tag: str) -> str:
    return re.sub(r"[<>\"#]", "", strip_emoji(str(tag))).strip()


def _clean_hashtag(tag: str) -> str:
    t = re.sub(r"[^\w]", "", strip_emoji(str(tag)), flags=re.UNICODE)
    return f"#{t}" if t else ""


MAX_SCENES = 16  # Shorts (~2.4 s cuts); the weekly long video raises this


def normalize(data: dict, subject: str, style: str, language: str) -> Script:
    raw_scenes = data.get("scenes") or []
    scenes: list[Scene] = []
    for s in raw_scenes:
        if isinstance(s, str):
            s = {"narration": s}
        narration = clean_narration(str(s.get("narration", "")))
        if not narration:
            continue
        query = _clean_tag(s.get("search_query") or "") or subject
        scenes.append(Scene(narration=narration, search_query=truncate_words(query, 60),
                            image_prompt=str(s.get("image_prompt") or query).strip(),
                            media=str(s.get("media") or "").strip()))
    if not scenes:
        raise ValueError("script has no narration")
    while len(scenes) > MAX_SCENES:  # merge the shortest neighbours to keep cuts watchable
        i = min(range(len(scenes) - 1), key=lambda k: len(scenes[k].narration) + len(scenes[k + 1].narration))
        a, b = scenes[i], scenes.pop(i + 1)
        a.narration = f"{a.narration} {b.narration}"

    title = re.sub(r"#\w+", "", strip_emoji(str(data.get("title") or subject)))
    title = re.sub(r"[<>\"“”]", "", title).strip(" '-:")
    title = truncate_words(title or subject.title(), 90)

    hook = re.sub(r"[<>\"“”]", "", strip_emoji(str(data.get("hook_text") or ""))).strip()
    hook = truncate_words(hook, 48) if hook else truncate_words(title, 40)

    hashtags, seen = ["#shorts"], {"#shorts"}
    for h in _as_list(data.get("hashtags")):
        h = _clean_hashtag(h)
        if h and h.lower() not in seen:
            seen.add(h.lower())
            hashtags.append(h)
    hashtags = hashtags[:6]

    tags, total, seen_t = [], 0, set()
    for t in _as_list(data.get("tags"), split_spaces=False) + [subject, "shorts"]:
        t = truncate_words(_clean_tag(t), 60)
        cost = len(t) + (2 if " " in t else 0) + 1
        if t and t.lower() not in seen_t and total + cost <= 450:  # YouTube's tag limit is 500 chars
            seen_t.add(t.lower())
            tags.append(t)
            total += cost

    category = str(data.get("category") or "education").lower()
    if category not in CATEGORIES:
        category = "education"

    description = re.sub(r"(?<!\w)#\w+", "", strip_emoji(str(data.get("description") or ""))).strip()
    return Script(
        topic=str(data.get("topic") or subject).strip(),
        title=title,
        hook_text=hook,
        scenes=scenes,
        description=description,
        hashtags=hashtags,
        tags=tags,
        category=category,
        style=style,
        language=language,
    )


def write_script(llm, subject: str, settings: Settings, *, source: str = "niche",
                 avoid: list[str] | None = None, context: str = "", style: str | None = None) -> Script:
    style = style if style in STYLES else pick_style(settings, source)
    if llm is None:
        return offline_script(subject, settings, style)
    system, user = build_prompt(subject, style, settings, avoid or [], context)
    data = llm.complete_json(system, user, SCRIPT_SCHEMA)
    try:
        script = normalize(data, subject, style, settings.language)
    except ValueError:  # an empty/odd reply (usually right after rate limits): one more try
        log.info("Script reply had no narration; asking again")
        data = llm.complete_json(system, user + "\n\nReturn the JSON with a non-empty \"scenes\" list.", SCRIPT_SCHEMA)
        script = normalize(data, subject, style, settings.language)
    log.info("Script (%s, %d words, %d scenes): %s", style, len(script.narration.split()),
             len(script.scenes), script.title)
    return script


def load_script(path: str | Path, settings: Settings) -> Script:
    """Read a script you wrote or edited yourself (e.g. the ``script.json`` of an earlier video) and
    clean it up exactly like an AI-written one, so it can be rendered without calling an LLM."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object with 'title' and 'scenes'")
    subject = str(data.get("topic") or data.get("title") or Path(path).stem)
    style = data.get("style") if data.get("style") in STYLES else "facts"
    return normalize(data, subject, style, settings.language)


# --------------------------------------------------------------------------------------------------
# Offline writer — lets `demo` produce a real video with no API keys at all.
# --------------------------------------------------------------------------------------------------
_DEMO = {
    "title": "Octopuses Are Basically Aliens",
    "hook_text": "THIS ANIMAL HAS 3 HEARTS",
    "scenes": [
        ("An octopus has three hearts, and one of them stops when it swims.", "octopus swimming"),
        ("Its blood is blue, because it carries oxygen with copper instead of iron.", "blue ocean water"),
        ("Most of its neurons are not in its head. They are spread through its eight arms.", "octopus tentacles"),
        ("Each arm can taste what it touches, using thousands of sensors in its suckers.", "octopus suckers closeup"),
        ("And it changes color in a split second to vanish against the reef.", "coral reef fish"),
        ("Which fact surprised you most? Follow for more.", "deep sea diver"),
    ],
    "description": "Three hearts, blue blood and arms that can taste. The octopus might be the strangest "
                   "animal on Earth. Which fact surprised you most?",
    "hashtags": ["#octopus", "#ocean", "#animals", "#facts"],
    "tags": ["octopus facts", "ocean animals", "marine biology", "weird animals", "animal facts"],
    "category": "education",
}


def offline_script(subject: str, settings: Settings, style: str = "facts") -> Script:
    if not subject or "octopus" in subject.lower() or subject.lower() in {"demo", "random"}:
        d = _DEMO
        data = dict(d, topic="octopus superpowers",
                    scenes=[{"narration": n, "search_query": q, "image_prompt": q} for n, q in d["scenes"]])
        return normalize(data, "octopus superpowers", "facts", "en")
    s = subject.strip()
    lines = [
        f"Most people think they know {s}. They don't.",
        f"The story of {s} is stranger than it looks.",
        "The details surprised even the experts who studied it.",
        "And one small fact changes how you see the whole thing.",
        "Would you have guessed that? Follow for more.",
    ]
    data = {
        "topic": s, "title": f"The Truth About {s.title()}", "hook_text": "YOU WON'T EXPECT THIS",
        "scenes": [{"narration": n, "search_query": s, "image_prompt": s} for n in lines],
        "description": f"A quick look at {s}. What would you add?",
        "hashtags": ["#facts"], "tags": [s, "facts"], "category": "education",
    }
    return normalize(data, s, style, settings.language)
