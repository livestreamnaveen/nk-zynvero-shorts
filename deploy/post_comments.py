"""Post the channel's own first comment on every Short that went public in the last 30 hours.

YouTube does not allow comments on Private (scheduled) videos, so this runs after they publish: at the start of the
daily run (for the 06:00 and 12:30 videos) and in a small evening job (for 17:30, 19:30 and 21:30).
The comment is the question at the end of the video's description, which invites viewers to reply.
Needs the youtube.force-ssl permission (python -m purffle_shorts auth); without it, it does nothing.
Costs ~51 quota units per video. Already-commented videos are detected on YouTube, so nothing is stored."""
from __future__ import annotations

import logging
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from purffle_shorts import series, youtube  # noqa: E402
from purffle_shorts.cli import setup_logging  # noqa: E402
from purffle_shorts.config import Settings, load_env  # noqa: E402
from purffle_shorts.history import History  # noqa: E402

log = logging.getLogger("purffle")


def comment_text(rec: dict) -> str:
    desc = (rec.get("description") or "").split("\n\n")[0]  # the script's own description (before hashtags/sources)
    questions = [q.strip() for q in re.findall(r"[^.!?\n]*\?", desc) if len(q.strip()) > 12]
    q = questions[-1] if questions else "Which fact surprised you the most?"
    full = rec.get("description") or ""
    nxt = re.search(r"^Next in [^:\n]+: (.+)$", full, re.M)
    if "(Part 1)" in (rec.get("title") or "") or "Part 2 tomorrow" in full:
        cta = "Part 2 is out tomorrow - follow so you don't miss it! 🔔"
    elif nxt:
        cta = f"Next up: {nxt.group(1).strip()}. Follow so you don't miss it! 🔔"
    else:
        cta = (series.SERIES.get(rec.get("series") or "") or {}).get("cta", "")
    more = ""
    w = series.winner_for(rec.get("series"), rec.get("youtube_id") or "", int(rec.get("id") or 0))
    if w:
        more = f"\n\nIf this got you, watch next: {w[0]} 👉 https://youtube.com/shorts/{w[1]}"
    if series.playlist_url(rec.get("series")):
        more += f"\nWhole series: {series.playlist_url(rec.get('series'))}"
    ab = re.search(r"\bor\b", q, re.I)  # either/or question: one tap to answer -> far more replies
    ask = f"{q} 🅰️ or 🅱️ - reply below 👇" if ab else f"{q} Tell us in the replies 👇"
    return ask + (f"\n\n{cta}" if cta else "") + more


TELUGU = re.compile(r"[\u0C00-\u0C7F]")


def manual_uploads(yt, me: str, known: set[str], now: datetime) -> list[dict]:
    """Public Shorts uploaded by hand in YouTube Studio (e.g. the Muse stories) that went public in the last 30 hours:
    they are not in history.db, so the list above never sees them. Costs ~3 quota units."""
    uploads = yt.channels().list(part="contentDetails", id=me).execute()["items"][0]["contentDetails"][
        "relatedPlaylists"]["uploads"]
    items = yt.playlistItems().list(part="contentDetails", playlistId=uploads, maxResults=25).execute().get("items", [])
    ids = [i["contentDetails"]["videoId"] for i in items if i["contentDetails"]["videoId"] not in known]
    if not ids:
        return []
    out = []
    for v in yt.videos().list(part="snippet,status", id=",".join(ids)).execute().get("items", []):
        if v["status"].get("privacyStatus") != "public":
            continue
        t = datetime.fromisoformat(v["snippet"]["publishedAt"].replace("Z", "+00:00"))
        if now - timedelta(hours=30) <= t <= now:
            out.append({"youtube_id": v["id"], "title": v["snippet"].get("title", ""),
                        "description": v["snippet"].get("description", ""), "manual": True})
    return out


def manual_comment(rec: dict) -> str:
    """First comment for a hand-made Short: its own question if the description has one, else a story prompt
    (in Telugu for Telugu titles)."""
    desc = rec.get("description") or ""
    qs = [q.strip() for q in re.findall(r"[^.!?\n]*\?", desc) if len(q.strip()) > 12]
    telugu = bool(TELUGU.search((rec.get("title") or "") + desc))
    part = re.search(r"part\s*(\d+)", rec.get("title") or "", re.I)
    if qs:
        ask = qs[-1] + (" కామెంట్‌లో చెప్పండి 👇" if telugu else " Tell us in the replies 👇")
    elif telugu:
        ask = "తరువాత ఏం జరుగుతుందో మీ అంచనా ఏమిటి? కామెంట్‌లో చెప్పండి 👇"
    else:
        ask = "What do you think happens next? Tell us in the replies 👇"
    if part:
        ask += ("\n\nతదుపరి భాగం కోసం ఫాలో అవ్వండి 🔔" if telugu else "\n\nFollow so you don't miss the next part! 🔔")
    return ask


def main() -> int:
    load_env()
    s = Settings.from_env()
    setup_logging(s)
    if not Path(s.token_file).exists() or not youtube.has_scope(s, youtube.SCOPE_COMMENTS):
        log.info("First comments: skipped (the YouTube login has no comment permission yet - run the auth command)")
        return 0
    hist = History(s.data_path / "history.db")
    now = datetime.now(timezone.utc)
    due = []
    for rec in hist.recent(40):
        if not rec.get("youtube_id") or rec.get("status") not in ("scheduled", "uploaded") or rec.get("style") == "long":
            continue
        when = rec.get("publish_at") or rec.get("uploaded_at") or ""
        try:
            t = datetime.fromisoformat(when.replace("Z", "+00:00"))
        except ValueError:
            continue
        if now - timedelta(hours=30) <= t <= now:
            due.append(rec)
    yt = youtube.service(s, interactive=False)
    me = yt.channels().list(part="id", mine=True).execute()["items"][0]["id"]
    try:  # Shorts uploaded by hand in Studio (Muse stories) get a first comment too
        known = {r.get("youtube_id") for r in hist.recent(200) if r.get("youtube_id")}
        extra = manual_uploads(yt, me, known, now)
        if extra:
            log.info("First comments: %d hand-uploaded Short(s) found", len(extra))
        due += extra
    except Exception as e:
        log.warning("Could not list hand-uploaded Shorts (%s)", str(e)[:150])
    if not due:
        log.info("First comments: no newly published videos")
        return 0
    posted = 0
    for rec in due:
        vid = rec["youtube_id"]
        try:
            if youtube.has_own_comment(yt, vid, me):
                continue
            youtube.post_comment(yt, vid, manual_comment(rec) if rec.get("manual") else comment_text(rec))
            posted += 1
            log.info("First comment posted on %s (%s)", vid, (rec.get("title") or "")[:60])
        except Exception as e:  # comments off / video removed / quota: never fail the run over this
            log.warning("First comment on %s skipped: %s", vid, str(e)[:200])
    log.info("First comments: %d posted", posted)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
