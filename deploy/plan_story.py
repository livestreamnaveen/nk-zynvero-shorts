"""Weekly story planner: one true, fact-checked story told as a short series of episodes.

Takes the next unused subject from stories.txt, reads its Wikipedia article, asks the script LLM for STORY_EPISODES
(default 5) connected episodes with a fixed art style and lead character, fact-checks every episode against the
article, draws every scene with FLUX (Cloudflare Workers AI, free) using one fixed seed so the look stays the same,
checks every picture for nudity, and publishes it all as a GitHub release "story-YYYY-MM-DD":

  story.json            the episodes (narration, picture, which scenes to animate and how)
  e<N>s<I>.jpg          one picture per scene

The Kaggle notebook (deploy/kaggle/) then animates the scenes marked "animate" and adds e<N>s<I>.mp4 to the release;
deploy/story_episode.py turns one episode a day into a Short (animated clips where they exist, pictures otherwise).
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from purffle_shorts import safety, wiki  # noqa: E402
from purffle_shorts.cli import setup_logging  # noqa: E402
from purffle_shorts.config import Settings, load_env  # noqa: E402
from purffle_shorts.history import History  # noqa: E402
from purffle_shorts.llm import LLM  # noqa: E402
from purffle_shorts.media import cloudflare_image, pollinations_image  # noqa: E402
from purffle_shorts.script import fact_check, normalize  # noqa: E402

log = logging.getLogger("purffle")
API = "https://api.github.com"
EPISODES = int(os.getenv("STORY_EPISODES") or 5)
SCENES = int(os.getenv("STORY_SCENES") or 8)          # ~40 s episodes, a new picture every ~5 s
ANIMATE = int(os.getenv("STORY_ANIMATE_PER_EP") or 3)  # key scenes per episode the Kaggle GPU animates
# Dec 2026 first run: "Indian miniature painting" pictures showed bare-chested figures (the nudity check rejected 6 of
# 8). Every picture prompt now asks for fully clothed people; the nudity check still checks every picture.
MODEST = ("Everyone fully clothed in modest, complete period costume covering chest and shoulders; family-friendly; "
          "no bare skin beyond face, hands and feet. Strictly 16th-century objects only: no microphones, glasses, "
          "watches or any modern item. Absolutely no text, letters, captions or signatures anywhere in the picture.")


def gh(method: str, url: str, **kw):
    import requests
    h = {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"}
    h.update(kw.pop("headers", {}))
    r = requests.request(method, url, headers=h, timeout=kw.pop("timeout", 60), **kw)
    r.raise_for_status()
    return r.json() if r.content else {}


LANGUAGE = (os.getenv("STORY_LANGUAGE") or "te").lower()  # stories are narrated in Telugu (written in English first)
LANG_NAME = {"te": "Telugu", "hi": "Hindi", "ta": "Tamil", "en": "English"}
TELUGU = re.compile(r"[\u0C00-\u0C7F]")


def translator(s: Settings, llm: LLM) -> LLM:
    """Gemini writes much better Telugu than the Groq models (first run: 'punch' for 'siege', 'elder brother' for a
    younger half-brother). STORY_TRANSLATE_LLM picks it; the normal chain is the fallback."""
    spec = (os.getenv("STORY_TRANSLATE_LLM") or "gemini:gemini-2.5-flash").strip()
    prov, _, model = spec.partition(":")
    try:
        from purffle_shorts.llm import resolve_provider_name
        main = [f"{resolve_provider_name(s)}:{s.llm_model}".rstrip(":")]
        t = LLM(s.with_overrides(llm_provider=prov, llm_model=model, llm_fallbacks=main + list(s.llm_fallbacks)))
        log.info("Translation model: %s", t.label)
        return t
    except Exception as e:
        log.warning("STORY_TRANSLATE_LLM %s not usable (%s); using the script model", spec, str(e)[:100])
        return llm


def review_telugu(llm, en: list[str], te: list[str]) -> list[str]:
    """Second pass by a native-level reviewer: wrong words, wrong meaning, unnatural phrasing -> corrected line."""
    lang = LANG_NAME.get(LANGUAGE, LANGUAGE)
    user = (f"You review {lang} voice-over lines translated from English for a family audience. For each pair, fix "
            f"any wrong word or meaning (relations like elder/younger brother, military terms, verbs), grammar, and "
            f"anything a native {lang} speaker would find odd or unnatural when heard aloud. Keep facts, names and "
            "numbers exactly. If a line is already good, return it unchanged.\n\n"
            + json.dumps([{"en": a, lang.lower(): b} for a, b in zip(en, te)], ensure_ascii=False)
            + '\n\nReturn JSON: {"lines": ["corrected line 1", ...]} with exactly ' + str(len(te)) + " lines.")
    try:
        d = llm.complete_json(f"You are a meticulous native {lang} editor. Reply with one JSON object only.", user, {})
        out = [str(x).strip() for x in (d or {}).get("lines") or []]
        if len(out) == len(te) and all(out) and (LANGUAGE != "te" or all(TELUGU.search(x) for x in out)):
            changed = sum(a != b for a, b in zip(out, te))
            if changed:
                log.info("Telugu review corrected %d of %d lines", changed, len(te))
            return out
    except Exception as e:
        log.warning("Telugu review failed (%s); keeping the translation", str(e)[:120])
    return te


def translate(llm, title: str, hook: str, description: str, lines: list[str]) -> dict | None:
    """The fact-checked English episode -> natural spoken Telugu, line for line (same number of lines, same facts)."""
    lang = LANG_NAME.get(LANGUAGE, LANGUAGE)
    user = (f"Translate this YouTube Shorts story episode into natural, simple, spoken {lang} - the way a good "
            f"storyteller talks to a {lang} family audience, not formal textbook language. Keep every fact, name, "
            "number and date exactly; add nothing. Keep person and place names in their usual " + lang + " form. "
            "Return the SAME number of lines in the same order (one per scene). Title max 45 characters, hook_text "
            "3-5 words, description 2 sentences + the same question.\n\n"
            + json.dumps({"title": title, "hook_text": hook, "description": description, "lines": lines},
                         ensure_ascii=False)
            + '\n\nReturn JSON: {"title": "...", "hook_text": "...", "description": "...", "lines": ["..."]}')
    for _ in range(2):
        try:
            d = llm.complete_json(f"You are a professional {lang} translator for spoken narration. Reply with one "
                                  "JSON object only.", user, {})
        except Exception as e:
            log.warning("Translation failed: %s", str(e)[:150])
            continue
        out = [str(x).strip() for x in (d or {}).get("lines") or []]
        if len(out) == len(lines) and all(out) and (LANGUAGE != "te" or all(TELUGU.search(x) for x in out)):
            return {"title": str(d.get("title") or title), "hook_text": str(d.get("hook_text") or hook),
                    "description": str(d.get("description") or description), "lines": out}
        log.warning("Translation returned %d of %d lines or the wrong script; retrying", len(out), len(lines))
    return None


def draw(prompt: str, img: Path, n: int, i: int) -> None:
    """One scene picture: Cloudflare FLUX first, Pollinations as backup; up to 2 tries if the nudity check rejects it."""
    for attempt in range(2):
        try:
            try:
                cloudflare_image(prompt, img, 1080, 1920)
            except Exception as e:
                log.warning("e%ds%d: Cloudflare failed (%s); trying Pollinations", n, i, str(e)[:120])
                pollinations_image(prompt, img, 1080, 1920)
            bad, why = safety.is_unsafe(img)
            if not bad:
                return
            log.warning("e%ds%d picture rejected by the nudity check (%s)%s", n, i, why,
                        "; drawing it again" if attempt == 0 else "")
            img.unlink(missing_ok=True)
        except Exception as e:
            log.warning("e%ds%d: no picture (%s)", n, i, str(e)[:120])
            return


def next_subject(hist: History, rels: list[dict]) -> tuple[str, str] | None:
    """First line of stories.txt not made yet: 'Story subject | Wikipedia article'. A subject whose release was
    deleted (e.g. a draft that is being remade) counts as not made."""
    bodies = " ".join(r.get("body") or "" for r in rels if r.get("tag_name", "").startswith("story-"))
    for line in (ROOT / "stories.txt").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "|" not in line:
            continue
        subject, article = (x.strip() for x in line.split("|", 1))
        if not hist.topic_used(f"story-subject:{article.lower()}") or subject not in bodies:
            return subject, article
    return None


PROMPT = """Write a TRUE story for a YouTube Shorts mini-series of {n} episodes about: {subject}.
Use ONLY facts stated in the source below - no invented dialogue, names, numbers, battles, secrets or motives.
Where the source is unsure, say "historians believe" or "according to legend". No gore, no nudity, no politics today.

Each episode: {scenes} scenes, one short sentence of narration each (~40 seconds per episode, simple words, a
storyteller's voice). Episode 1 opens with ONE gripping moment from later in his life, then goes back to the
beginning; from there tell the events in the order they happened, across all episodes (never jump back in time).
Every episode except the last ends on a true cliffhanger question. Episodes 2-{n} (never episode 1) start with a
1-sentence "Previously:" recap of the episode before.

Visuals: ONE consistent art style for the whole series (e.g. "hand-painted Indian miniature style, warm colors,
cinematic lighting"; NOT miniature or temple-sculpture styles, which show bare bodies) and ONE lead character
described in a fixed way (age, full clothing, colors) that every scene showing
them repeats word for word. Each scene gets an image_prompt (style + character + action + setting, no text in the
image) and, for the {animate} most dramatic scenes per episode, "animate": true and a short "motion" (what moves, e.g.
"the elephant raises its trunk, dust drifts, slow camera push-in").

Titles: max 40 characters, ending with " | Part N". hook_text: 3-5 bold words. description: 2 sentences + an easy
question. hashtags: 3-5.

Return JSON: {{"series_title": "...", "style": "...", "character": "...", "episodes": [{{"title": "...",
"hook_text": "...", "description": "...", "hashtags": ["#..."], "scenes": [{{"narration": "...", "image_prompt": "...",
"animate": false, "motion": ""}}]}}]}}

SOURCE (Wikipedia: {article}):
{source}"""


def main() -> int:
    load_env()
    s = Settings.from_env()
    setup_logging(s)
    hist = History(s.data_path / "history.db")
    tz = ZoneInfo(s.timezone or "Asia/Kolkata")
    tag = (os.getenv("STORY_TAG") or "").strip() or f"story-{datetime.now(tz).date().isoformat()}"
    repo = os.environ["GITHUB_REPOSITORY"]
    rels = gh("GET", f"{API}/repos/{repo}/releases?per_page=20")
    if any(r["tag_name"] == tag for r in rels):
        log.info("Story release %s already exists - nothing to do", tag)
        return 0
    forced = (os.getenv("STORY_SUBJECT") or "").strip()  # "Subject | Article" to (re)make one story on demand
    pick = tuple(x.strip() for x in forced.split("|", 1)) if "|" in forced else next_subject(hist, rels)
    if not pick:
        log.error("stories.txt has no unused story subjects - add more lines ('Subject | Wikipedia article')")
        return 1
    subject, article = pick
    text, url = wiki.lookup(article)
    if not text:
        log.error("No Wikipedia article for %r; story skipped", article)
        return 1
    log.info("Story: %s (source %s)", subject, url)

    llm = LLM(s)
    tllm = translator(s, llm) if LANGUAGE != "en" else llm
    data = llm.complete_json("You write true, sourced story series for YouTube Shorts. Reply with one JSON object only.",
                             PROMPT.format(n=EPISODES, subject=subject, scenes=SCENES, animate=ANIMATE,
                                           article=article, source=text[:9000]), {})
    eps = (data or {}).get("episodes") or []
    if len(eps) < 3:
        log.error("The AI returned %d episodes; story skipped", len(eps))
        return 1
    style, character = str(data.get("style") or ""), str(data.get("character") or "")

    out = Path("data/story") / tag
    out.mkdir(parents=True, exist_ok=True)
    seed = random.randint(1, 10**9)
    os.environ["POLLINATIONS_SEED"] = str(seed)  # Pollinations backup: one seed = the same look
    story = {"id": tag, "title": str(data.get("series_title") or subject), "title_en": str(data.get("series_title") or subject),
             "language": LANGUAGE, "subject": subject, "source": url,
             "style": style, "character": character, "seed": seed, "episodes": []}
    for n, ep in enumerate(eps, 1):
        raw = [sc for sc in (ep.get("scenes") or []) if str(sc.get("narration") or "").strip()]
        if n == 1:  # first run put a "Previously:" line in the middle of episode 1
            raw = [sc for sc in raw if not re.match(r"\s*previously\b", str(sc["narration"]), re.I)]
        script = normalize({"title": ep.get("title"), "hook_text": ep.get("hook_text"), "description": ep.get("description"),
                            "hashtags": ep.get("hashtags"), "scenes": [{"narration": sc["narration"]} for sc in raw]},
                           subject, "story", s.language)
        checked, changed = fact_check(llm, script, text)
        if changed:
            log.info("Episode %d: fact-check corrected %d line(s)", n, changed)
        lines = [sc.narration for sc in checked.scenes]
        if len(lines) != len(raw):  # scenes merged during clean-up: keep pictures in step with the narration
            raw = raw[:len(lines)]
        scenes = []
        import concurrent.futures as cf
        pool = cf.ThreadPoolExecutor(max_workers=3)
        futs = {}
        for i, (sc, narration) in enumerate(zip(raw, lines), 1):
            prompt = (f"{style}. {sc.get('image_prompt') or narration}. {MODEST} No text, no letters, "
                      "vertical composition.")
            futs[i] = pool.submit(draw, prompt, out / f"e{n}s{i}.jpg", n, i)
        for i, (sc, narration) in enumerate(zip(raw, lines), 1):
            futs[i].result()
            prompt = (f"{style}. {sc.get('image_prompt') or narration}. {MODEST} No text, no letters, "
                      "vertical composition.")
            img = out / f"e{n}s{i}.jpg"
            scenes.append({"i": i, "narration": narration, "image_prompt": prompt,
                           "image": img.name if img.exists() else "",
                           "animate": bool(sc.get("animate")) and img.exists(), "motion": str(sc.get("motion") or "")})
        # the AI often marks fewer key scenes than asked (1 of 8 in the first run): fill up with the opening, the
        # middle and the last scene so every episode gets ANIMATE moving shots
        for k in (0, len(scenes) // 2, len(scenes) - 1, 2, len(scenes) - 3):
            if sum(sc["animate"] for sc in scenes) >= ANIMATE:
                break
            if 0 <= k < len(scenes) and scenes[k]["image"] and not scenes[k]["animate"]:
                scenes[k]["animate"] = True
                scenes[k]["motion"] = scenes[k]["motion"] or "gentle natural movement, cloth and dust drift, slow camera push-in"
        title = re.sub(r"\s*\|\s*Part\s*\d+\s*$", "", checked.title or f"{story['title']}")[:38]
        hook, desc, tags = checked.hook_text, checked.description, list(checked.hashtags)
        if LANGUAGE != "en":  # narrate in Telugu: translate the fact-checked English, line for line
            tr = translate(tllm, title, hook, desc, [sc["narration"] for sc in scenes])
            if tr:
                tr["lines"] = review_telugu(tllm, [sc["narration"] for sc in scenes], tr["lines"])
            if not tr:
                log.error("Episode %d could not be translated to %s; story skipped (nothing published)", n, LANGUAGE)
                return 1
            for sc, line in zip(scenes, tr["lines"]):
                sc["narration_en"], sc["narration"] = sc["narration"], line
            title = re.sub(r"\s*\|.*$", "", tr["title"])[:40]
            hook, desc = tr["hook_text"], tr["description"]
            tags = (["#TeluguStories", "#Telugu"] if LANGUAGE == "te" else []) + [t for t in tags if t != "#shorts"][:2]
        story["episodes"].append({"n": n, "title": f"{title} | Part {n}", "hook_text": hook,
                                  "description": desc, "hashtags": tags, "scenes": scenes})
        log.info("Episode %d: %d scenes, %d to animate", n, len(scenes), sum(sc["animate"] for sc in scenes))
    if LANGUAGE != "en":
        tr = translate(tllm, story["title"], "", "", [story["title"]])
        if tr:
            story["title"] = tr["lines"][0]
    (out / "story.json").write_text(json.dumps(story, ensure_ascii=False, indent=1), encoding="utf-8")

    rel = gh("POST", f"{API}/repos/{repo}/releases",
             json={"tag_name": tag, "name": f"Story: {story['title']}", "prerelease": True,
                   "body": f"{subject}\n\nSource: {url}\n\nEpisodes: {len(story['episodes'])}. "
                           "Animated by the Kaggle notebook (deploy/kaggle/), published one a day by the autopilot."})
    up = rel["upload_url"].split("{")[0]
    for f in sorted(out.iterdir()):
        ctype = "application/json" if f.suffix == ".json" else "image/jpeg"
        gh("POST", f"{up}?name={f.name}", headers={"Content-Type": ctype}, data=f.read_bytes(), timeout=120)
    hist.mark_topic(f"story-subject:{article.lower()}")
    log.info("Story release %s published: %d episodes", tag, len(story["episodes"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
