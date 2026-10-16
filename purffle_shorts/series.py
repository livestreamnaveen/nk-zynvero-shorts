"""Channel series (pillars): named, numbered, with their own end call-to-action and playlist.

Every Short is assigned to a series from its topic, gets "| Temple Mysteries #4" in its title, a
series-specific "follow" line at the end and is added to that series' playlist (series_playlists.json,
created once by deploy/channel_setup.py). Some pillar Shorts become two-parters: part 1 ends on a
cliffhanger and part 2 is queued as a dated topic for the next day.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date, timedelta
from pathlib import Path

log = logging.getLogger("purffle")

# Background music per series: a track whose file name contains one of these words is preferred (music/ folder).
SERIES_MUSIC = {
    "temple": "Grey Room", "lost": "Grey Room", "places": "Grey Room",
    "myth": "Obon Fog|Event Horizon|Laniakea",
    "festival": "Floating Lanterns|Drifting Memories",
    "games": "From Here on In|Pulsar", "gamenews": "From Here on In|Pulsar",
    "ainews": "Event Horizon|Pulsar|Laniakea",
    "engineering": "Grey Room|Event Horizon", "treasure": "Grey Room|Obon Fog",
}

SERIES: dict[str, dict] = {
    "festival": dict(tag="#IndianFestivals", name="Festival Secrets", cta="Follow for more secrets behind India's festivals!",
                     niches=[], match=r"festival|navratri|dussehra|dasara|diwali|deepavali|deepotsav|\bholi\b|pongal|\bonam\b|"
                                     r"durga puja|durga ashtami|ashtami|navami|ganesh chaturthi|chhath|sankranti|garba|janmashtami|shivaratri"),
    "temple": dict(tag="#IndianTemples", name="Temple Mysteries", cta="Follow for a new temple mystery every day!",
                   niches=["mysteries of ancient Indian temples"],
                   match=r"temple|mandir|kovil|gopuram|konark|meenakshi|kailasa|khajuraho|brihadeeswara|jagannath|"
                         r"virupaksha|padmanabha|somnath|kedarnath|ellora|ajanta|lepakshi|\bnandi\b|shrine|belur|halebidu|modhera|"
                         r"tirupati|ranakpur|dilwara|mahabalipuram|chola|hoysala|shikhara|garbhagriha"),
    "myth": dict(tag="#IndianMythology", name="Mythology Secrets", cta="Follow for more hidden secrets of Indian mythology!",
                 niches=["hidden secrets and lesser-known details in Indian mythology",
                         "legendary weapons and astras in Indian mythology"],
                 match=r"mytholog|ramayan|mahabharat|bhagavad|\bgita\b|\bastras?\b|krishna|\brama\b|shiva|vishnu|hanuman|"
                       r"arjun|karna|bhishma|ravana|valmiki|vyasa|vedic|\bvedas?\b|puran|\bdeit|goddess|\bsage\b|rishi"),
    "lost": dict(tag="#AncientIndia", name="Lost Worlds of India", cta="Follow for more lost worlds of ancient India!",
                 niches=["lost cities and ancient ruins of India", "unsolved archaeological mysteries of ancient India"],
                 match=r"ruins?\b|lost city|harappa|mohenjo|indus valley|dwarka|archaeolog|excavat|stepwell|"
                       r"ancient india|vijayanagara|\bhampi\b|nalanda|fort\b|roopkund|skeleton lake|sarasvati river"),
    "places": dict(tag="#IncredibleIndia", name="Mysterious Places of India",
                   cta="Follow for India's most mysterious places!",
                   niches=["mysterious natural wonders and unusual places in India"],
                   match=r"crater|magnetic hill|kuldhara|shani shingnapur|jatinga|root bridge|loktak|stepwell|baori|"
                         r"kumbhalgarh|mawsynram|floating|abandoned village|waterfall|cave|unakoti|jantar mantar|dhanushkodi|"
                         r"kodinhi|majuli|butterball|balancing (?:rock|boulder)|ghost town|river island|dumas beach|red rain|"
                         r"gol gumbaz|whispering gallery|mysterious place"),
    "games": dict(tag="#GamingHistory", name="Gaming Secrets", cta="Follow for more gaming secrets!",
                  niches=["forgotten gaming history and scandals", "lost and cancelled video games",
                          "hidden secrets in famous video games"],
                  match=r"atari|sega|nintendo|arcade|retro|cancel+ed|lost game|console|gaming history|easter egg|"
                        r"video game|\bmario\b|zelda|pok[eé]mon|playstation|tetris|pac-?man|game ?boy|sonic the hedgehog|donkey kong|"
                        r"minecraft|street fighter|\bgta\b|grand theft auto|\bxbox\b|sega"),
    "treasure": dict(tag="#LostTreasures", name="Lost Treasures", cta="Follow for more legendary lost treasures!",
                     niches=["legendary lost treasures, jewels and royal riches of history"],
                     match=r"treasure|jewel|diamond|koh-?i-?noor|peacock throne|amber room|tipu'?s tiger|\bhoard\b"),
    "engineering": dict(tag="#AncientEngineering", name="Ancient Engineering",
                        cta="Follow for more impossible ancient engineering!",
                        niches=["ancient engineering marvels around the world that still puzzle experts"],
                        match=r"ancient engineering|g[öo]bekli|derinkuyu|antikythera|sacsayhuam|\binca\b|roman concrete|"
                              r"baalbek|angkor|borobudur|sigiriya|nazca|pyramid|stonehenge|\bpetra\b|underground city"),
    "ainews": dict(tag="#AIHistory", name="AI Watch", cta="Follow for more untold stories from AI history!", niches=[],
                   match=r"(?-i:\bA\.?I\b)|artificial intelligence|openai|chatgpt|\bgemini\b|\bclaude\b|anthropic|deepseek|"
                         r"\bllms?\b|language model|deepfake|copilot|machine learning|\bgpt-?\d|\bgrok\b|midjourney|"
                         r"chatbot|ai model|ai agent"),
    "gamenews": dict(tag="#GamingNews", name="Gaming Now", cta="Follow for the biggest gaming news every day!", niches=[],
                     match=r"game|gaming|playstation|ps5|xbox|switch|steam|trailer|dlc|remaster"),
}
PILLARS = ("temple", "myth", "lost", "places", "games", "engineering", "treasure")      # series that may become two-parters
PART2_RATE = float(__import__('os').getenv('PART2_RATE') or 0)  # automatic Part 1s got few views; Part 2s are
# now made only for Shorts that already did well (deploy/part2_on_demand.py)
PLAYLISTS_FILE = "series_playlists.json"
WEEKLY_KEY = "weekly"
WEEKLY_NAME = "Weekly Deep Dives"
PART2_SECTION = "# === AUTO: part 2 (continuations, added automatically) ==="


def all_niches() -> list[str]:
    return [n for s in SERIES.values() for n in s["niches"]]


def pick_series(subject: str, source: str, key: str = "", title: str = "") -> str | None:
    text = f"{subject} {title}"
    if source == "ainews" or (source == "manual" and re.search(SERIES["ainews"]["match"], subject, re.I)):
        return "ainews"
    if re.search(SERIES["festival"]["match"], text, re.I):  # festival lines name the festival
        return "festival"
    if source == "niche":
        for k, s in SERIES.items():
            if subject in s["niches"]:
                return k
    for k in ("temple", "myth", "treasure", "engineering", "lost", "places", "games"):
        if re.search(SERIES[k]["match"], text, re.I):
            return k
    if re.search(SERIES["gamenews"]["match"], text, re.I):
        return "gamenews"
    return None


def series_title(title: str, key: str | None, episode: int) -> str:
    """Short titles win in the Shorts feed, so the series tag is OFF by default (SERIES_IN_TITLE=true turns it on);
    the series still shows in the description, the playlist and the theme hashtag."""
    import os
    if not key or key not in SERIES or os.getenv("SERIES_IN_TITLE", "false").lower() != "true":
        return title
    tag = f" | {SERIES[key]['name']} #{episode}"
    room = 90 - len(tag)
    if len(title) > room:
        title = title[:room].rsplit(" ", 1)[0].rstrip(" ,:;-")
    return title + tag


# Our 1,000+ view Shorts - every new Short points viewers to one of these from the same pillar
WINNERS = {
    "games": [("The Atari Cartel Scandal", "NvK6Jm0Lvm8"), ("Lost Nintendo Console", "sPCMHL9am80"),
              ("What Really Buried 700,000 Atari Cartridges?", "Ry-tMPpUmzA")],
    "temple": [("Ancient Indian Temple with a Mysterious Hole", "vCnglK8gqbs"),
               ("How a 32-meter Temple Was Carved From One Rock", "5gJtZY7O30k"),
               ("Ancient Pinhole Camera Inside Hampi Temple", "NgDErcxyFT4")],
    "lost": [("What DNA Revealed About Roopkund's Skeleton Lake", "to4F8utR3t4"),
             ("Who Built This Sahara Fortress?", "t4geROI4kj4")],
    "places": [("Ancient Indian Temple with a Mysterious Hole", "vCnglK8gqbs"),
               ("What DNA Revealed About Roopkund's Skeleton Lake", "to4F8utR3t4")],
    "engineering": [("Who Built This Sahara Fortress?", "t4geROI4kj4"),
                    ("How a 32-meter Temple Was Carved From One Rock", "5gJtZY7O30k")],
    "treasure": [("Who Built This Sahara Fortress?", "t4geROI4kj4"), ("Lost Nintendo Console", "sPCMHL9am80")],
}


def winner_for(series_key: str | None, avoid_id: str = "", seed: int = 0) -> tuple[str, str] | None:
    """A proven hit from the same pillar (rotates), never the video itself."""
    pool = [w for w in WINNERS.get(series_key or "", []) if w[1] != avoid_id]
    return pool[seed % len(pool)] if pool else None


def playlist_url(series_key: str | None) -> str:
    pid = playlists().get(series_key or "", "")
    return f"https://www.youtube.com/playlist?list={pid}" if pid else ""


def playlists(root: Path = Path(".")) -> dict:
    p = root / PLAYLISTS_FILE
    try:
        return json.loads(p.read_text()) if p.exists() else {}
    except Exception as e:
        log.warning("Could not read %s: %s", p, e)
        return {}


PART1_RULES = """
IMPORTANT - this video is PART 1 of a two-part story. Overrides the ending rule above: do NOT loop back to the
hook. Build to the most intriguing open question about this subject, and make the final scene end on that
cliffhanger with the words "Part 2 tomorrow." The title must make sense on its own (no "Part 1" in it)."""

PART2_RULES = """
IMPORTANT - this video is PART 2, continuing an earlier video named in the topic. Overrides the hook rule above:
the first scene recaps part 1 in under 10 words; the rest answers it with new facts. Same length as a normal
Short (no longer). Do not repeat facts from part 1. The title must make sense on its own (no "Part 2" in it)."""


def queue_part2(topics_file: str, part1_title: str, part2_topic: str, when: date | None = None) -> str:
    """Add tomorrow's dated part-2 topic to topics.txt (its own AUTO section, above the festivals)."""
    when = when or (date.today() + timedelta(days=1))
    line = f'@{when.isoformat()} Part 2 of "{part1_title}": {" ".join(part2_topic.split())}'
    p = Path(topics_file)
    lines = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
    if PART2_SECTION not in lines:
        at = next((i for i, l in enumerate(lines) if l.startswith("# === AUTO:")), len(lines))
        lines[at:at] = [PART2_SECTION, ""]
    i = lines.index(PART2_SECTION) + 1
    # drop continuation lines older than 30 days
    keep = [l for l in lines[i:] if not (l.startswith("@") and l[1:11] < (date.today() - timedelta(days=30)).isoformat())]
    lines = lines[:i] + keep
    lines.insert(i, line)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return line


FORMAT_RATE = 0.25   # share of pillar Shorts written in an engagement format
MYTH_FACT_RULES = """
FORMAT - Myth vs Fact: scene 1 states a popular belief about this subject as a punchy claim or question
("Everyone says ...?"); the next scenes reveal what the research notes actually show, with facts; the last scene
lands the truth and asks viewers to comment whether they believed the myth. Use ONLY a misconception that the
research notes themselves mention or correct; if they mention none, write a normal fact video instead.
hook_text: the myth as a question."""
GUESS_PLACE_RULES = """
FORMAT - Guess the Place: scene 1 asks "Can you guess where this is?" and describes one striking visual clue
WITHOUT naming the place; the middle scenes give factual clues (era, builder, a unique feature) still without the
name; the place is named only in the last scene, which asks viewers if they guessed right. hook_text:
"Guess where this is?". The title must not reveal the name (e.g. "Can You Guess This Temple?"). Scene 1's
search_query and image_prompt must show the place itself."""


STORY_RATE = 0.15   # share of pillar Shorts told as a "you are there" story (cut from 0.30: weaker hooks)
STORY_RULES = """
FORMAT - You Were There (story): tell this as a short second-person story in the present tense. The viewer is a
believable person of that time and place (a stone carver, a trader, a pilgrim, a dock worker, a game developer...)
living one key moment, with time markers ("Dawn, 1520.", "Three weeks later."). Scene 1 (the first 2 seconds)
must NOT open with a date or scene-setting: it is a short curiosity question or a shocking claim about the mystery
itself, e.g. "Could one arcade game empty a country's coin vaults?" Scene 2 then drops the viewer into a vivid
moment ("Tokyo, 1978. You're...") with the most surprising concrete fact. Keep the whole story under 45 seconds
of narration: fewer, punchier scenes, no slow build-up. Every historical detail (place, year, names, numbers, how
things were built or done) must come from the research notes; only the viewer's own feelings and actions are
imagined, and nothing they "see" may contradict the sources. The last scene steps out to today ("Today, ...") with
a real fact and loops back to the hook. Never invent quotes from real people. Label legends as legends.
hook_text: the mystery as a question, max 5 words, e.g. "Carving a whole mountain?"."""


def pick_format(series_key: str | None, rnd: float) -> tuple[str, str]:
    """-> (format name, extra prompt rules) for pillar Shorts; ("", "") for a normal video."""
    import os
    forced = (os.getenv("FORCE_FORMAT") or "").strip().lower()
    if forced == "story":
        return "story", STORY_RULES
    if series_key in PILLARS and FORMAT_RATE <= rnd < FORMAT_RATE + STORY_RATE:
        return "story", STORY_RULES
    if series_key not in PILLARS or rnd >= FORMAT_RATE:
        return "", ""
    if series_key in ("temple", "lost") and rnd < FORMAT_RATE / 2:
        return "guess-the-place", GUESS_PLACE_RULES
    return "myth-vs-fact", MYTH_FACT_RULES


TEASE_SERIES = ("temple", "myth", "lost", "places", "games", "engineering", "treasure")


def next_episode(topics_file: str, history, series_key: str | None, current_key: str = "") -> str:
    """The next planned (dated, unused) topics.txt line in the same series, or "" - used for the 'Next in ...' tease."""
    if series_key not in TEASE_SERIES:
        return ""
    try:
        from .topics import DATED
        p = Path(topics_file)
        if not p.exists():
            return ""
        today = date.today().isoformat()
        soon = (date.today() + timedelta(days=2)).isoformat()  # a far-off "next" reads as a broken promise
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            m = DATED.match(line)
            if not m or m.group(1) < today or m.group(1) > soon or line.startswith("#"):
                continue
            key = f"file:{line}"
            subject = m.group(2).strip()
            if key.lower() == (current_key or "").lower() or subject.startswith("Part 2 of ") or history.topic_used(key) \
                    or history.topic_used("fail:" + key):  # a topic that already failed once may never be made
                continue
            if pick_series(subject, "file") == series_key:
                return subject
    except Exception:
        return ""
    return ""


def tease_text(topic: str, llm=None) -> str:
    """Short spoken teaser (max ~9 words) for a planned topic; never adds facts that are not in the topic."""
    t = re.sub(r"\s*\((?:gaming history|archaeology)\)\s*$", "", topic).strip()
    t = re.sub(r"^myth vs fact( in [^:]+)?:\s*", "", t, flags=re.I)
    if llm is not None:
        try:
            r = llm.complete_json(
                "You write teasers for YouTube Shorts. Reply with a single JSON object and nothing else.",
                f"Upcoming video topic: \"{t}\"\nWrite a spoken teaser of 4 to 9 words that names the subject and makes "
                "viewers curious, e.g. \"the temple whose shadow never touches the ground\". Use ONLY facts in the "
                "topic, add no numbers, no claims, no exclamation marks. Return JSON: {\"tease\": \"...\"}", {})
            tease = " ".join(str((r or {}).get("tease") or "").split()).strip(" .!\"'")
            digits_ok = all(d in t for d in re.findall(r"\d+", tease))
            if 2 <= len(tease.split()) <= 10 and digits_ok:
                return tease
        except Exception:
            pass
    head = t.split(":")[0].strip() if ":" in t else ""
    return head if head and len(head.split()) <= 8 else ""


QUESTION_START = re.compile(r"^(how|why|what|who|where|when|did|does|do|is|was|are|were|can|could|which)\b", re.I)
MYSTERY_WORDS = re.compile(r"\?|mystery|mysterious|secret|hidden|lost|impossible|unsolved|strange|forgotten|legend|"
                           r"scandal|cursed|vanish|never|banned|buried", re.I)


def hook_title_ok(title: str) -> bool:
    """Our best Shorts' titles ask a question or name a mystery about one real thing."""
    t = re.sub(r"\s*\(Part \d\)\s*$", "", title or "").strip()
    return bool(QUESTION_START.match(t) or MYSTERY_WORDS.search(t))
