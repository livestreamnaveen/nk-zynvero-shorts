"""One-off / on-demand safety scan of published Shorts (Dec 2026, after the Mega Man nude-photo incident).

Every Wikimedia Commons photo a Short used is listed in its description ("Photos (Wikimedia Commons): ... URL").
This downloads each of those photos again, runs the same NudeNet check the pipeline now uses on every frame, and
reports which videos used a flagged photo. With AUTO_PRIVATE=true (default) a flagged video is set to Private at once
(reversible in YouTube Studio; nothing is deleted). The report lands in the run summary.
Env: SCAN_DAYS (default 400 = everything), AUTO_PRIVATE (true/false), NSFW_THRESHOLD (default 0.35).
"""
from __future__ import annotations

import logging
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from purffle_shorts import safety, youtube  # noqa: E402
from purffle_shorts.config import Settings, load_env  # noqa: E402
from purffle_shorts.history import History  # noqa: E402
from purffle_shorts.utils import http  # noqa: E402

log = logging.getLogger("purffle")
API = "https://commons.wikimedia.org/w/api.php"


def thumb_urls(titles: list[str]) -> dict[str, str]:
    """File title -> 800px thumbnail URL (50 titles per API call)."""
    out = {}
    for k in range(0, len(titles), 50):
        r = http().get(API, timeout=30, params={"action": "query", "format": "json", "formatversion": "2",
                                                "prop": "imageinfo", "iiprop": "url", "iiurlwidth": "800",
                                                "titles": "|".join(titles[k:k + 50])})
        q = r.json().get("query") or {}
        norm = {n["to"]: n["from"] for n in q.get("normalized") or []}
        for pg in q.get("pages") or []:
            info = (pg.get("imageinfo") or [{}])[0]
            url = info.get("thumburl") or info.get("url")
            if url:
                out[norm.get(pg["title"], pg["title"])] = url
    return out


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
    os.chdir(ROOT)
    load_env()
    s = Settings.from_env()
    if not safety.available():
        log.error("NudeNet is not installed - cannot scan")
        return 1
    days = int(os.getenv("SCAN_DAYS") or 400)
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")[:19]
    hist = History(s.data_path / "history.db")
    videos = [r for r in hist.recent(2000) if r.get("youtube_id") and (r.get("created_at") or "") >= since]
    uses: dict[str, list[dict]] = {}
    for r in videos:
        for m in re.findall(r"commons\.wikimedia\.org/wiki/(File:[^\s\]]+)", r.get("description") or ""):
            t = unquote(m).replace("_", " ").rstrip(".,;")
            while t.endswith(")") and t.count(")") > t.count("("):  # a closing bracket after the URL
                t = t[:-1]
            uses.setdefault(t, []).append(r)
    log.info("Scanning %d Commons photos used by %d videos", len(uses), len({r['youtube_id'] for v in uses.values() for r in v}))
    urls = thumb_urls(sorted(uses))
    tmp = Path(tempfile.mkdtemp())
    flagged: dict[str, list[str]] = {}
    for k, (title, url) in enumerate(sorted(urls.items())):
        try:
            p = tmp / f"img{k}.jpg"
            resp = http().get(url, timeout=30)
            p.write_bytes(resp.content)
            bad, why = safety.is_unsafe(p)
            if bad:
                for r in uses.get(title, []):
                    flagged.setdefault(r["youtube_id"], []).append(f"{title} ({why})")
                log.warning("FLAGGED %s: %s", title, why)
        except Exception as e:
            log.warning("Could not check %s (%s)", title, str(e)[:80])
    missing = len(uses) - len(urls)
    lines = [f"## Safety scan: {len(urls)} Commons photos checked ({missing} no longer on Commons)"]
    auto = (os.getenv("AUTO_PRIVATE") or "true").lower() == "true"
    yt = youtube.service(s, interactive=False) if (flagged and auto) else None
    titles = {r["youtube_id"]: r.get("title") for r in videos}
    for vid, why in flagged.items():
        action = "left as is"
        if yt:
            try:
                cur = yt.videos().list(part="status", id=vid).execute().get("items", [{}])[0].get("status", {})
                if cur.get("privacyStatus") == "private":
                    action = "already private"
                    raise StopIteration
                st = {k: v for k, v in cur.items() if k in ("embeddable", "license", "publicStatsViewable",
                                                            "selfDeclaredMadeForKids", "containsSyntheticMedia")}
                st["privacyStatus"] = "private"  # only the privacy changes; the rest is sent back as it was
                yt.videos().update(part="status", body={"id": vid, "status": st}).execute()
                action = "set to PRIVATE"
            except StopIteration:
                pass
            except Exception as e:
                action = f"could not set private ({str(e)[:80]})"
        lines.append(f"- **{titles.get(vid)}** https://youtube.com/shorts/{vid} - {action}: " + "; ".join(why))
        log.warning("Video %s %s: %s", vid, action, "; ".join(why))
    if not flagged:
        lines.append("- No published Short used a flagged photo.")
    out = os.getenv("GITHUB_STEP_SUMMARY")
    if out:
        Path(out).open("a", encoding="utf-8").write("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
