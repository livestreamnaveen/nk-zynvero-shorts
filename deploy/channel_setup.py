"""One-time channel setup for NK_Zynvero (run on the Mac after `python -m purffle_shorts auth`).

  - creates one public playlist per series (+ Weekly Deep Dives) and saves their ids to series_playlists.json
  - sets the channel description and keywords
  - makes a channel banner (branding/banner.png) and uploads it
Safe to run again: existing playlists are reused, text is simply overwritten.
Run:  purffle_shorts/venv/bin/python deploy/channel_setup.py [--dry-run] [--no-banner]
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import os  # noqa: E402
os.chdir(ROOT)

from purffle_shorts import series, youtube  # noqa: E402
from purffle_shorts.config import Settings, load_env  # noqa: E402

DESCRIPTION = """Lost secrets of history & gaming - every day.

The true stories the textbooks skip: temples carved from a single rock, cities that vanished, treasures that disappeared - and the untold history behind the games and consoles everyone knows: scandals, flops and hidden secrets.

New Shorts every day at 6:00 AM, 8:30 AM and 7:30 PM IST, plus a deep dive every week. Every fact is checked against its sources.

Series on this channel:
- Temple Mysteries
- Gaming Secrets
- Lost Worlds of India
- Mysterious Places of India
- Ancient Engineering
- Lost Treasures

Follow for daily lost secrets!

Narration uses an AI voice; visuals come from Wikimedia Commons, Pexels, Pixabay and AI-generated images (photo credits are in each video's description). Facts are checked against Wikipedia and web sources before publishing."""

KEYWORDS = ['ancient india mysteries', 'indian temples', 'temple mysteries', 'indian mythology', 'ramayana',
            'mahabharata', 'astras', 'lost cities', 'archaeology', 'indian festivals', 'gaming history',
            'retro gaming', 'video game secrets', 'lost games', 'facts', 'shorts']

PLAYLIST_TEXT = {
    "temple": "Hidden engineering, legends and unexplained details of India's ancient temples.",
    "myth": "Lesser-known secrets, weapons and stories from Indian mythology - legends labelled as legends.",
    "lost": "Lost cities, ruins and archaeological mysteries of ancient India.",
    "places": "India's most mysterious natural wonders and unusual places - explained with facts.",
    "games": "Forgotten gaming history: scandals, cancelled games and secrets hidden in famous games.",
    "gamenews": "The biggest gaming news, explained in under a minute.",
    "ainews": "Untold stories from the history of artificial intelligence - the machines, games and breakthroughs that shaped AI - in under a minute, with sources.",
    "festival": "The stories, meanings and surprising traditions behind India's festivals.",
    series.WEEKLY_KEY: "One in-depth video every Sunday on what's trending, explained with facts.",
}


def make_banner(s: Settings, dest: Path) -> Path:
    from PIL import Image, ImageDraw
    from purffle_shorts.overlays import load_font, resolve_font
    W, H = 2560, 1440
    im = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(im)
    for y in range(H):  # deep indigo -> near black
        t = y / H
        d.line([(0, y), (W, y)], fill=(int(28 - 18 * t), int(18 - 10 * t), int(58 - 40 * t)))
    for r, a in ((520, 40), (380, 60), (240, 90)):  # soft golden glow behind the title
        glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(glow).ellipse([W / 2 - r * 2, H / 2 - r, W / 2 + r * 2, H / 2 + r], fill=(255, 190, 60, a // 3))
        im = Image.alpha_composite(im.convert("RGBA"), glow).convert("RGB")
    d = ImageDraw.Draw(im)
    font_path, _ = resolve_font(s)
    fp = str(font_path) if font_path else None
    big, mid, small = load_font(fp, 150), load_font(fp, 62), load_font(fp, 46)
    def center(text, y, font, fill):
        w = d.textlength(text, font=font)
        d.text(((W - w) / 2, y), text, font=font, fill=fill, stroke_width=4, stroke_fill=(0, 0, 0))
    # everything inside YouTube's safe area (1546 x 423, centred)
    center("NK_ZYNVERO", 548, big, (255, 214, 0))
    center("MYSTERIES OF ANCIENT INDIA  •  MYTHOLOGY SECRETS  •  LOST GAMING HISTORY", 718, mid, (255, 255, 255))
    center("NEW SHORTS EVERY DAY  •  DEEP DIVE EVERY SUNDAY", 806, small, (200, 200, 220))
    dest.parent.mkdir(parents=True, exist_ok=True)
    im.save(dest, optimize=True)
    return dest


def main() -> int:
    dry = "--dry-run" in sys.argv
    load_env()
    s = Settings.from_env()
    missing = [sc for sc in youtube.REQUEST_SCOPES if not youtube.has_scope(s, sc)]
    if missing and not dry:
        print("Your YouTube login lacks playlist/analytics access. Run first:  python -m purffle_shorts auth")
        return 1
    v2 = ROOT / "branding" / "NK_Zynvero_banner_v2.png"   # designed banner (same style as the original)
    banner = None if "--no-banner" in sys.argv else (v2 if v2.exists() else make_banner(s, ROOT / "branding" / "banner.png"))
    if banner:
        print(f"Banner saved: {banner}")
    if dry:
        print("DRY RUN - would create playlists:", [series.SERIES[k]["name"] for k in series.SERIES] + [series.WEEKLY_NAME])
        print("DRY RUN - description:\n" + DESCRIPTION)
        return 0

    yt = youtube.service(s, interactive=False)
    # playlists
    existing, token = {}, None
    while True:
        r = yt.playlists().list(part="snippet", mine=True, maxResults=50, pageToken=token).execute()
        existing.update({i["snippet"]["title"]: i["id"] for i in r.get("items", [])})
        token = r.get("nextPageToken")
        if not token:
            break
    ids = series.playlists(ROOT)
    wanted = {k: v["name"] for k, v in series.SERIES.items()} | {series.WEEKLY_KEY: series.WEEKLY_NAME}
    for key, name in wanted.items():
        if name in existing:
            ids[key] = existing[name]
            print(f"Playlist exists: {name}")
            continue
        body = {"snippet": {"title": name, "description": PLAYLIST_TEXT.get(key, "")},
                "status": {"privacyStatus": "public"}}
        ids[key] = yt.playlists().insert(part="snippet,status", body=body).execute()["id"]
        print(f"Playlist created: {name}")
    (ROOT / series.PLAYLISTS_FILE).write_text(json.dumps(ids, indent=2) + "\n")
    print(f"Saved {series.PLAYLISTS_FILE}")

    # channel description, keywords, banner
    ch = yt.channels().list(part="brandingSettings", mine=True).execute()["items"][0]
    bs = ch.get("brandingSettings", {})
    bs.setdefault("channel", {})
    bs["channel"]["description"] = DESCRIPTION
    bs["channel"]["keywords"] = " ".join(f'"{k}"' if " " in k else k for k in KEYWORDS)
    if banner:
        from googleapiclient.http import MediaFileUpload
        url = yt.channelBanners().insert(media_body=MediaFileUpload(str(banner), mimetype="image/png")).execute()["url"]
        bs.setdefault("image", {})["bannerExternalUrl"] = url
    bs.pop("hints", None)
    yt.channels().update(part="brandingSettings", body={"id": ch["id"], "brandingSettings": bs}).execute()
    print("Channel description, keywords" + (" and banner" if banner else "") + " updated")
    print("\nNext: git add series_playlists.json branding/ && git commit -m 'Series playlists' && git push")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
