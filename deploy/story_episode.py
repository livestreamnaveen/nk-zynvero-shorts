"""Daily story episode: turns the next unpublished episode of the oldest story release into a queued script.

Called by gh_actions_run.py before the day's Shorts. The episode is written to scripts/queue/<today>_<tag>_e<N>.json
(the existing hand-written-script queue makes it first, so it takes one of the day's normal upload slots) with each
scene pointing at its own media: the Kaggle-animated clip e<N>s<I>.mp4 when it exists, else the picture e<N>s<I>.jpg.

A story waits for the Kaggle notebook (clips-done.txt in the release) for up to STORY_WAIT_DAYS days (default 2),
then goes out storybook-style with whatever clips exist, so a missed Kaggle week never stops the series.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger("purffle")
API = "https://api.github.com"
DISCLOSURE = "Illustrations and animation: AI-generated from the sourced script."


def _h(raw: bool = False) -> dict:
    h = {"Accept": "application/octet-stream" if raw else "application/vnd.github+json"}
    tok = os.getenv("GITHUB_TOKEN", "")
    if tok:
        h["Authorization"] = f"Bearer {tok}"
    return h


def prepare(history, root: Path, tz_name: str = "Asia/Kolkata") -> Path | None:
    repo = os.getenv("GITHUB_REPOSITORY")
    if not repo or (os.getenv("STORY_SERIES") or "true").lower() != "true":
        return None
    today = datetime.now(ZoneInfo(tz_name)).date()
    rels = requests.get(f"{API}/repos/{repo}/releases?per_page=30", headers=_h(), timeout=30).json()
    stories = sorted((r for r in rels if isinstance(r, dict) and r.get("tag_name", "").startswith("story-")),
                     key=lambda r: r["tag_name"])
    for rel in stories:
        tag = rel["tag_name"]
        assets = {a["name"]: a for a in rel.get("assets", [])}
        if "story.json" not in assets:
            continue
        story = requests.get(assets["story.json"]["url"], headers=_h(raw=True), timeout=60).json()
        eps = story.get("episodes") or []
        todo = [ep for ep in eps if not history.topic_used(f"story:{tag}:e{ep['n']}")]
        if not todo:
            continue  # this story is finished: look at the next one
        made = date.fromisoformat(tag[len("story-"):])
        wait = int(os.getenv("STORY_WAIT_DAYS") or 2)
        if "clips-done.txt" not in assets and (today - made).days < wait:
            log.info("Story %s: waiting for the Kaggle clips (day %d of %d)", tag, (today - made).days + 1, wait)
            return None
        ep = todo[0]
        folder = root / "data" / "story" / tag
        folder.mkdir(parents=True, exist_ok=True)
        scenes, clips = [], 0
        for sc in ep["scenes"]:
            media = ""
            for name in (f"e{ep['n']}s{sc['i']}.mp4", sc.get("image") or ""):
                if name and name in assets:
                    dest = folder / name
                    if not dest.exists():
                        r = requests.get(assets[name]["url"], headers=_h(raw=True), timeout=120)
                        r.raise_for_status()
                        dest.write_bytes(r.content)
                    media, clips = str(dest), clips + name.endswith(".mp4")
                    break
            scenes.append({"narration": sc["narration"], "search_query": story.get("subject", ""),
                           "image_prompt": sc.get("image_prompt", ""), "media": media})
        n_all = len(eps)
        en = story.get("title_en") or story.get("title")
        desc = (f"{ep.get('description', '').strip()}\n\nPart {ep['n']} of {n_all}: \"{en}\" - a true story told in "
                f"{'Telugu' if story.get('language') == 'te' else 'English'}, a new part every day."
                f"\n\nSources:\n- {story.get('source', '')}\n\n{DISCLOSURE}")
        script = {"topic": story.get("subject"), "title": ep["title"], "hook_text": ep.get("hook_text", ""),
                  "description": desc, "hashtags": (ep.get("hashtags") or [])[:3] + ["#story"],
                  "tags": [story.get("subject", ""), en, "true story", "history"] +
                          (["telugu", "telugu story", "telugu history"] if story.get("language") == "te" else []),
                  "style": "story", "scenes": scenes,
                  "language": story.get("language", "en"), "max_seconds": 59}  # Telugu speech runs longer
        qdir = root / "scripts" / "queue"
        qdir.mkdir(parents=True, exist_ok=True)
        path = qdir / f"{today.isoformat()}_{tag}_e{ep['n']}.json"
        path.write_text(json.dumps(script, ensure_ascii=False, indent=1), encoding="utf-8")
        history.mark_topic(f"story:{tag}:e{ep['n']}")  # once only, even if the render fails (no retry loops)
        log.info("Story %s episode %d of %d queued (%d animated clips, %d pictures)", tag, ep["n"], n_all, clips,
                 len(scenes) - clips)
        return path
    return None
