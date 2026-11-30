"""Keep the planned-topics list (dated lines in topics.txt) from running out.

When fewer than PLAN_MIN_DAYS days of planned topics are left, the script LLM proposes a new batch in the
channel's best-performing series (temple mysteries, ancient India, mysterious places, retro gaming history,
ancient engineering, lost treasures). Every proposal must have an English Wikipedia article (so the accuracy
checks have a solid source), must land in the intended series and must not repeat an earlier topic or video.
The accepted lines are dated 3 per day after the last planned day and inserted above the AUTO sections.
Any failure leaves topics.txt unchanged; the daily run then simply uses niche topics as before.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from purffle_shorts import series, wiki  # noqa: E402
from purffle_shorts.config import Settings, load_env  # noqa: E402
from purffle_shorts.history import History  # noqa: E402
from purffle_shorts.llm import LLM  # noqa: E402
from purffle_shorts.topics import DATED, is_repeat, made_wiki_keys, recently_made, subject_words, wiki_key  # noqa: E402

log = logging.getLogger("purffle")
PER_DAY = int(os.getenv("SHORTS_PER_DAY") or 4)  # Shorts made per day (YT_DAILY_LIMIT)
# what one week (21 topics) should contain - mirrors what gets the most views
DESCRIBE_KEYS = {"games", "temple", "places", "lost", "engineering"}
MIX = {"games": 10, "temple": 8, "places": 3, "lost": 2, "engineering": 5}  # famous retro games get the most views
try:  # tuned weekly from real views by deploy/tune_mix.py
    _tuned = json.loads((ROOT / "mix.json").read_text()).get("mix") if (ROOT / "mix.json").exists() else None
    if isinstance(_tuned, dict) and sum(_tuned.values()) >= 12:
        MIX = {k: int(v) for k, v in _tuned.items() if int(v) > 0 and k in DESCRIBE_KEYS}
except Exception:
    pass
DESCRIBE = {
    "temple": "mysteries of FAMOUS Indian temples people have heard of (architecture, legends vs facts, unexplained features)",
    "games": "retro gaming history about FAMOUS games, consoles and characters everyone knows (Mario, Zelda, Pokemon, "
             "PlayStation, Game Boy, Sonic, GTA, Tetris, Atari): secrets, glitches, scandals, rare cartridges, flops; "
             "end the line with (gaming history)",
    "lost": "lost cities, ruins and archaeological discoveries of ancient India; end the line with (archaeology)",
    "places": "mysterious natural wonders and unusual places in India (villages, caves, lakes, forts); end the line "
              "with (mysterious place)",
    "engineering": "ancient engineering marvels outside India; end the line with (ancient engineering)",
}  # Nov 23: lost treasures removed - their Shorts never worked (Hope Diamond 39 views, Sutton Hoo 19)


def norm(s: str) -> str:
    s = re.sub(r"\((?:gaming history|archaeology|ancient engineering|lost treasure|mysterious place)\)", "", s.lower())
    return " ".join(re.findall(r"[a-z0-9]+", s.split(":")[0]))[:40]


# the ending each series' lines need (from DESCRIBE), keyed by series key and by the label the LLM sometimes uses
ENDINGS = {k: (re.search(r"end the line with \(([^)]+)\)", d) or [None, ""])[1] for k, d in DESCRIBE.items()}
ENDINGS.update({v: v for v in list(ENDINGS.values()) if v})


def _first_name_unused(text: str) -> str:
    head = re.split(r"[:?|,]| - ", re.sub(r"^(?:the|a|an)\s+", "", (text or "").strip(), flags=re.I))[0]
    w = re.findall(r"[a-z0-9]+", head.lower().replace("'s", ""))
    return w[0] if w else ""


def same_name(line: str, others: list[str]) -> bool:
    """The same named subject twice in the list ('Khajuraho Group: ...' / 'Khajuraho Group: ...'). Compares the first
    TWO words of the subject, so brand names stay usable ('Nintendo 64DD' and 'Nintendo Power Glove' are different
    subjects - matching on 'Nintendo' alone blocked almost every gaming idea). Reworded repeats of the same article are
    caught by the Wikipedia-article check instead."""
    def key(t: str) -> str:
        head = re.split(r"[:?|,]| - ", re.sub(r"^(?:the|a|an)\s+", "", (t or "").strip(), flags=re.I))[0]
        w = re.findall(r"\w+", head.lower().replace("'s", "").replace("’s", ""))
        return " ".join(w[:2])
    a = key(line)
    return bool(a) and any(key(o) == a for o in others)


def check_hooks(s: Settings, items: list[tuple[str, str]]) -> list[str]:
    """Drop topics whose HOOK states something false ('Somnath Temple's iron pillar' - that pillar is in Delhi;
    'Sutton Hoo treasure vanished after WWII looting' - it is in the British Museum). A different model checks each
    hook against the start of its Wikipedia article. If the check itself fails, the topics are kept (the script
    is still fact-checked later)."""
    from purffle_shorts.config import Settings as _S  # noqa: F401
    spec = (os.getenv("REVIEW_LLM") or "").strip()
    try:
        llm = LLM(s.with_overrides(llm_provider=spec.partition(":")[0], llm_model=spec.partition(":")[2],
                                   llm_fallbacks=list(s.llm_fallbacks))) if spec else LLM(s)
        block = "\n\n".join(f"T{k + 1}: {line}\nWikipedia: {text[:2500]}" for k, (line, text) in enumerate(items))
        r = llm.complete_json("You are a strict fact-checker. Reply with a single JSON object.",
                              f"""Each topic below is "<subject>: <hook>" followed by the start of its Wikipedia article.
Is the HOOK's claim SUPPORTED by that text? A hook is FALSE unless the text (or very well-documented history) clearly
supports its key claim. It is FALSE if it states something the article does not mention (a hidden tunnel, chamber,
bridge, statue or mechanism the article never describes), contradicts the article, attributes a thing to the wrong
place/person, says something is lost/unexplained/vanishing when it is not, claims it "defies physics" or invents a
number. A hook phrased as an open question is fine only if its premise is supported.

{block}

Return JSON: {{"false": [{{"id": "T3", "reason": "short reason"}}]}} (empty list if all hooks are true)""", {})
        bad = {}
        for f in (r or {}).get("false") or []:
            m = re.match(r"T(\d+)", str(f.get("id", "")))
            if m:
                bad[int(m.group(1)) - 1] = str(f.get("reason", ""))[:120]
        for k, why in bad.items():
            if 0 <= k < len(items):
                log.info("Planner: skipped (false hook: %s): %s", why, items[k][0])
        return [line for k, (line, _) in enumerate(items) if k not in bad]
    except Exception as e:
        log.warning("Planner: hook check unavailable (%s); keeping the topics", str(e)[:100])
        return [line for line, _ in items]


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
    os.chdir(ROOT)
    load_env()
    s = Settings.from_env()
    min_days = int(os.getenv("PLAN_MIN_DAYS") or 10)  # keep 10+ days planned so one failed day never empties it
    tz = ZoneInfo(s.timezone or "Asia/Kolkata")
    today = datetime.now(tz).date()
    p = Path(s.topics_file)
    lines = p.read_text(encoding="utf-8").splitlines()
    hist = History(s.data_path / "history.db")

    seen, last_day, left = set(), today, 0
    for line in lines:
        raw = line[len("# set aside (mythology gets few views): "):] if line.startswith("# set aside") else line
        m = DATED.match(raw.strip())
        if not m:
            continue
        seen.add(norm(m.group(2)))
        if line.startswith("#") or m.group(2).startswith("Part 2 of "):
            continue
        d = date.fromisoformat(m.group(1))
        last_day = max(last_day, d)
        if d >= today and not hist.topic_used(f"file:{raw.strip()}"):
            left += 1
    days_left = left / PER_DAY
    if days_left >= min_days:
        log.info("Planned topics: %d left (~%.0f days) - no new topics needed", left, days_left)
        return 0
    titles = hist.recent_titles(200)
    seen |= {norm(t) for t in titles}

    want = "\n".join(f"- {n} x {k}: {DESCRIBE[k]}" for k, n in MIX.items())
    # compact subject names ('Khajuraho', 'Super Mario Bros.', 'Atari E.T.') so the WHOLE history fits the prompt;
    # full lines cut at 6,000 characters hid most of it and the LLM kept proposing repeats (0 usable on Nov 15-16)
    names = []
    made_topics = [r["topic"] for r in hist._all(
        "SELECT topic FROM videos WHERE topic IS NOT NULL AND youtube_id IS NOT NULL ORDER BY id DESC LIMIT 300")]
    for t in made_topics + [m.group(2) for l in lines for m in [DATED.match(l.strip())] if m]:
        n = re.split(r"[:?|(]| - ", re.sub(r'^Part 2 of "[^"]*":\s*', "", t.replace(" #shorts", "")))[0].strip()
        n = " ".join(n.split()[:4])
        if n and n.lower() not in {x.lower() for x in names}:
            names.append(n)
    done_names = "; ".join(names)[:9000]
    user = f"""Plan the next week of topics for a YouTube Shorts channel about mysteries (Indian temples, ancient India,
mysterious places in India, retro gaming history, ancient engineering). Its best Shorts:
"Ancient Pinhole Camera Inside Hampi Temple", "What DNA Revealed About Roopkund's Skeleton Lake",
"Who Built This Sahara Fortress?", "What Really Buried 700,000 Atari Cartridges?", "Why Only One Nintendo
PlayStation Survives". Each topic is ONE real, specific subject with its own English Wikipedia article,
and a curious, checkable hook.
Every hook MUST use one of these angles (what our 1,000+ view Shorts all had): (1) a surprising true story behind something famous, (2) a scandal, ban, flop or betrayal, (3) something lost, buried or destroyed, (4) a real feat that seems impossible. The hook must be a TRUE fact stated in the subject's Wikipedia article - NEVER invent mysteries: no made-up hidden chambers, secret tunnels, vanishing villages, curses or "defies physics" claims (those topics are rejected and got almost no views).
Our audience loves FAMOUS retro and classic games, consoles, companies and characters (our biggest hits: Metroid, Famicom Disk System, Sonic 2sday, Zelda's gold cartridge, Nintendo 64DD). For gaming, pick famous subjects we have NOT covered: other consoles and add-ons, arcade classics, famous flops, cancelled projects, record sales, development stories, famous glitches, mascots, accessories, publishers.

Write exactly these topics:
{want}

Format of each topic: "<Wikipedia article subject>: <short hook, max 90 characters>" plus the ending noted above.
Rules: only well-documented facts (no conspiracy theories, aliens, or claims Wikipedia calls false), no politics,
no religion disputes, no living private people, no numbers you are not sure of. NO internet urban legends,
creepypasta or hoaxes (e.g. Polybius, Ben Drowned), no ghost/haunted stories as the main angle, and no scandals about
sexual content. Every subject must be different from the ones listed below - not the same subject with a new angle.
ALREADY MADE OR PLANNED - every one of these subjects is off-limits, including other angles on them (they are the
channel's whole history, so propose subjects NOT on this list): {done_names}
Return JSON: {{"topics": [{{"series": "temple", "line": "..."}}, ...]}}"""
    accepted: list[str] = []
    made = recently_made(hist, days=90)  # never plan a subject the channel covered in the last 90 days
    made += [subject_words(m.group(2)) for l in lines for m in [DATED.match(l.strip())] if m and not l.startswith("#")]
    upcoming = [m.group(2) for l in lines for m in [DATED.match(l.strip())] if m and not l.startswith("#")]
    target = sum(MIX.values())
    used_articles = made_wiki_keys(hist)  # every Wikipedia article a published video used ...
    for l in lines:  # ... plus the ones behind topics still waiting in the list
        m = DATED.match(l.strip())
        if m and not l.startswith("#") and date.fromisoformat(m.group(1)) >= today - timedelta(days=3):
            _, u = wiki.lookup(m.group(2))
            if u:
                used_articles.add(wiki_key(u))
    rounds = int(os.getenv("PLAN_ROUNDS") or 1)  # the weekly topics job asks up to 3 times until a week is planned
    llm = LLM(s)
    for rnd in range(rounds):
        ask = user if rnd == 0 else user + (
            "\n\nAlso off-limits (already accepted in this batch): " + "; ".join(accepted) +
            f"\nMost of your earlier ideas were already made. Propose {target} DIFFERENT, lesser-covered but famous "
            "subjects (each with a well-read Wikipedia article).")
        try:
            data = llm.complete_json("You plan topics for a YouTube Shorts channel. Reply with one JSON object only.",
                                     ask, {})
        except Exception as e:
            log.error("Topic planning: LLM failed (%s)", e)
            break
        candidates = []
        for item in (data or {}).get("topics") or []:
            line = " ".join(str(item.get("line") or "").split()).strip().strip('"')
            # the LLM sometimes copies the angle label into the line: "(feat or hidden mechanism that seems impossible)"
            line = re.sub(r"\s*\((?:feat|something|a scandal|scandal)[^)]*\)", "", line).strip()
            if len(line) < 15 or len(line) > 200 or ":" not in line or norm(line) in seen:
                continue
            # the LLM often labels a topic with its line ending ("gaming history") instead of the key ("games"), and
            # the keyword match can file "Roopkund skeletons" under lost instead of places: accept any wanted series
            got = series.pick_series(line, "file")
            want_key = str(item.get("series") or "").strip().lower()
            if got not in MIX and want_key in ENDINGS:  # the LLM left off the line ending: add it and classify again
                fixed = f"{line} ({ENDINGS[want_key]})" if ENDINGS[want_key] else line
                if series.pick_series(fixed, "file") in MIX:
                    line, got = fixed, series.pick_series(fixed, "file")
            if got not in MIX:
                log.info("Planner: skipped (series %s is not in the mix): %s", got, line)
                continue
            if is_repeat(line, made) or same_name(line, upcoming + accepted):
                log.info("Planner: skipped (subject already covered or planned): %s", line)
                continue
            text, url = wiki.lookup(line)
            if not text:
                log.info("Planner: skipped (no Wikipedia article): %s", line)
                continue
            if wiki_key(url) in used_articles:  # same article as a published or planned video = a reworded repeat
                log.info("Planner: skipped (same Wikipedia article as an earlier video: %s): %s",
                         url.rsplit("/", 1)[-1], line)
                continue
            readers = wiki.daily_readers(url)
            if 0 <= readers < int(os.getenv("FAME_MIN") or 90):
                log.info("Planner: skipped (only %d Wikipedia readers/day): %s", readers, line)
                continue
            seen.add(norm(line))
            accepted.append(line)
            used_articles.add(wiki_key(url))
            candidates.append((line, text))
            made.append(subject_words(line))
        good = check_hooks(s, candidates) if candidates else []
        accepted = [l for l in accepted if l not in {c[0] for c in candidates} or l in good]
        log.info("Planner round %d: %d usable topics so far (target %d)", rnd + 1, len(accepted), target)
        games_now = sum(1 for l in accepted if series.pick_series(l, "file") == "games")
        games_want = MIX.get("games", 0)
        if games_want and games_now < games_want * 0.6 and rnd < rounds - 1:
            # gaming is the best series but its ideas are often repeats: ask for gaming only, twice as many
            user_games = (user + f"\n\nNOW write ONLY {games_want * 2} gaming topics (series \"games\"), each a famous "
                          "game, console, add-on, company or character we have NOT covered (see the list above).")
            user = user_games
            continue
        if len(accepted) >= target * 0.8:
            break
    if len(accepted) < 3:
        log.warning("Topic planning: only %d usable topics; topics.txt unchanged", len(accepted))
        return 1
    # interleave so each day mixes series, then date them 3 per day after the last planned day
    by: dict[str, list[str]] = {}
    for l in accepted:
        by.setdefault(series.pick_series(l, "file") or "", []).append(l)
    order: list[str] = []
    while any(by.values()):
        for k in list(by):
            if by[k]:
                order.append(by[k].pop(0))
    start = max(last_day + timedelta(days=1), today)
    new = [f"@{(start + timedelta(days=i // PER_DAY)).isoformat()} {l}" for i, l in enumerate(order)]
    at = next((i for i, l in enumerate(lines) if l.startswith("# === AUTO:")), len(lines))
    while at > 0 and not lines[at - 1].strip():
        at -= 1
    lines[at:at] = [f"# auto-planned on {today.isoformat()} ({len(new)} topics)"] + new
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log.info("Planned %d new topics from %s", len(new), start.isoformat())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
