"""One daily autopilot run for GitHub Actions (no always-on server needed).

Makes as many Shorts as today's YouTube upload quota allows (YT_DAILY_LIMIT, counted since midnight Pacific),
uploads them as Private with a scheduled publish time, then exits. The workflow commits data/history.db and
topics.txt back to the repo so the next run remembers what was already made.

Environment (set by the workflow):
  COUNT           videos to make (blank = whatever quota is left today)
  TOPIC, SOURCE   optional: exact topic / topic source for a manual run
  REFRESH_TOPICS  "true" to refresh the AUTO gaming section of topics.txt first (default true)
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from purffle_shorts.cli import setup_logging  # noqa: E402
from purffle_shorts.config import Settings, load_env  # noqa: E402
from purffle_shorts.history import now_iso  # noqa: E402
from purffle_shorts.pipeline import Studio, quota_day_start  # noqa: E402

log = logging.getLogger("purffle")


def main() -> int:
    load_env()
    s = Settings.from_env()
    setup_logging(s)
    studio = Studio(s)

    # Videos queued on another machine (e.g. the Mac) have no MP4 here - mark them failed so they don't block.
    for rec in studio.history.pending_uploads(("queued", "rendered")):
        if not Path(rec["video_path"] or "").exists():
            studio.history.update_video(rec["id"], status="failed",
                                        error="video file not available on the GitHub runner")
            log.warning("Video #%d (%s) was queued elsewhere and its file is not here - marked failed",
                        rec["id"], rec["title"])

    # First comments on yesterday evening's / this morning's videos (they are public now; private ones can't be commented)
    r = subprocess.run([sys.executable, str(ROOT / "deploy" / "post_comments.py")])
    if r.returncode != 0:
        log.warning("Posting first comments failed - continuing")

    used = studio.history.uploads_since(quota_day_start(), shorts_only=True)  # the long video has its own slot
    left = s.daily_upload_limit - used
    # Sundays: keep one upload free for the weekly long video (weekly-video.yml runs after this)
    from datetime import datetime
    from zoneinfo import ZoneInfo
    if (os.getenv("WEEKLY_VIDEO", "false").lower() == "true" and not os.getenv("COUNT")  # off: weekly has a 4th upload
            and datetime.now(ZoneInfo("Asia/Kolkata")).weekday() == 6):
        left -= 1
        log.info("Sunday: 1 upload kept free for the weekly long video")
    log.info("YouTube uploads since the last quota reset: %d of %d (left: %d)", used, s.daily_upload_limit, left)
    if left <= 0:
        log.info("Nothing to do: today's videos are already made. (Normal for the second daily trigger.)")
        return 0

    want = (os.getenv("COUNT") or "").strip()
    count = min(left, int(want)) if want.isdigit() and int(want) > 0 else left

    if (os.getenv("REFRESH_TOPICS") or "true").lower() == "true":
        if (os.getenv("REFRESH_GAMING") or "true").lower() == "true":  # gaming NEWS lines (weak views): off by default in the workflow
            log.info("Refreshing the gaming topics in topics.txt ...")
            r = subprocess.run([sys.executable, str(ROOT / "deploy" / "refresh_topics.py")])
            if r.returncode != 0:
                log.warning("Topic refresh failed - continuing with the current topics.txt")
        if (os.getenv("ANNIVERSARIES") or "true").lower() == "true":  # famous game/console release days
            r = subprocess.run([sys.executable, str(ROOT / "deploy" / "anniversaries.py")])
            if r.returncode != 0:
                log.warning("Anniversary check failed - continuing")
        if (os.getenv("TUNE_MIX") or "true").lower() == "true":  # once a week: steer the mix toward what gets views
            r = subprocess.run([sys.executable, str(ROOT / "deploy" / "tune_mix.py")])
            if r.returncode != 0:
                log.warning("Topic mix tuning failed - keeping the current mix")
        if (os.getenv("PLAN_TOPICS") or "true").lower() == "true":  # never run out of planned topics
            r = subprocess.run([sys.executable, str(ROOT / "deploy" / "plan_topics.py")])
            if r.returncode != 0:
                log.warning("Topic planning failed - continuing with the current topics.txt")
        if (os.getenv("PART2_ON_DEMAND") or "false").lower() == "true":  # off: Part 1/2 Shorts got few views  # follow-up on a Short that already did well
            r = subprocess.run([sys.executable, str(ROOT / "deploy" / "part2_on_demand.py")])
            if r.returncode != 0:
                log.warning("Part 2 by demand failed - continuing")
        if (os.getenv("REFRESH_FESTIVALS") or "false").lower() == "true":  # off: festival Shorts got few views
            log.info("Checking for upcoming Indian festivals ...")
            r = subprocess.run([sys.executable, str(ROOT / "deploy" / "refresh_festivals.py")])
            if r.returncode != 0:
                log.warning("Festival refresh failed - continuing with the current topics.txt")

    topic = (os.getenv("TOPIC") or "").strip() or None
    source = (os.getenv("SOURCE") or "").strip() or None
    log.info("Making %d video(s)%s%s", count, f", topic: {topic}" if topic else "",
             f", source: {source}" if source else "")
    started = now_iso()
    produced = 0
    # Story series: today's episode of the weekly story (deploy/story_episode.py) joins the queue below
    if not topic and not source and count > 0:
        try:
            sys.path.insert(0, str(ROOT / "deploy"))
            from story_episode import prepare as story_prepare
            story_prepare(studio.history, ROOT, studio.s.timezone or "Asia/Kolkata")
        except Exception as e:
            log.warning("Story episode could not be prepared (%s) - normal Shorts only today", str(e)[:200])
    # Hand-written scripts queued for a day: scripts/queue/YYYY-MM-DD_<name>.json (made first, once, on/after that day)
    qdir = ROOT / "scripts" / "queue"
    if qdir.exists() and not topic and not source:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        today = datetime.now(ZoneInfo(studio.s.timezone or "Asia/Kolkata")).date().isoformat()
        for f in sorted(qdir.glob("*.json")):
            key = f"script:{f.name}"
            if produced >= count or f.name[:10] > today or studio.history.topic_used(key):
                continue
            studio.history.mark_topic(key)  # once only, even if it fails (no retry loops on a bad script)
            log.info("Queued script for %s: %s", f.name[:10], f.name)
            try:
                r = studio.make(script_file=f)
                if r.status in ("scheduled", "uploaded", "queued"):
                    produced += 1
                else:
                    log.warning("Queued script %s was not uploaded (%s)", f.name, r.error or r.status)
            except Exception as e:
                log.warning("Queued script %s failed: %s", f.name, str(e)[:200])
    # One "AI Watch" Short on AI_DAYS only (default Tue + Fri, IST), made first so it gets the earliest slot
    if (os.getenv("AI_NEWS_DAILY", "true").lower() == "true" and not topic and not source and count > 0
            and is_ai_day(studio) and not ai_video_made_today(studio)):
        tried: list[str] = []
        for attempt in range(2):  # if the editor rejects the first story, pick a different one once
            log.info("Picking today's AI news story ...")
            env = dict(os.environ, AI_NEWS_EXCLUDE=" || ".join(tried))
            r = subprocess.run([sys.executable, str(ROOT / "deploy" / "pick_ai_news.py")], env=env)
            ai_file = ROOT / "data" / "ai_news_topic.txt"
            if r.returncode != 0 or not ai_file.exists():
                break
            ai_topic = ai_file.read_text(encoding="utf-8").strip()
            tried.append(ai_topic)
            produced += studio.autopilot(count=1, once=True, topic=ai_topic)
            if produced:
                break
            log.warning("AI news video was skipped (accuracy/quality checks)%s",
                        "; trying another AI story" if attempt == 0 else "; making a normal video instead")
    if count - produced > 0:
        produced += studio.autopilot(count=count - produced, topic=topic, source=source)
    log.info("Done: %d of %d video(s) made and scheduled", produced, count)
    write_summary(studio, started, produced, count)
    return 0 if produced else 1


def is_ai_day(studio: Studio) -> bool:
    """AI_DAYS (e.g. "Tue,Fri"; "all" = every day), in the channel's time zone."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    days = (os.getenv("AI_DAYS") or "Tue,Fri").strip().lower()
    if days in ("all", "daily", "*"):
        return True
    today = datetime.now(ZoneInfo(studio.s.timezone or "Asia/Kolkata")).strftime("%a").lower()
    ok = today in {d.strip()[:3] for d in days.split(",")}
    if not ok:
        log.info("AI Watch: not an AI day today (%s); all videos are normal ones", days)
    return ok


def ai_video_made_today(studio: Studio) -> bool:
    """Only one AI Watch Short per day: the backup run must not make a second one."""
    from datetime import datetime, timedelta, timezone
    since = (datetime.now(timezone.utc) - timedelta(hours=20)).isoformat(timespec="seconds")  # history is UTC
    for r in studio.history.recent(20):
        if r.get("series") == "ainews" and (r.get("created_at") or "") >= since[:19] and r.get("status") != "failed":
            log.info("AI news: today's AI Watch Short is already made")
            return True
    return False


def write_summary(studio: Studio, since: str, produced: int, wanted: int) -> None:
    """data/logs/summary.txt + the GitHub run summary: what was scheduled and what was skipped (and why)."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(studio.s.timezone or "Asia/Kolkata")
    lines = [f"{produced} of {wanted} videos scheduled"]
    for r in studio.history.recent(20):
        if (r.get("uploaded_at") or "") < since or r.get("status") not in ("scheduled", "uploaded"):
            continue
        when = ""
        if r.get("publish_at"):
            dt = datetime.fromisoformat(r["publish_at"].replace("Z", "+00:00")).astimezone(tz)
            when = dt.strftime(" -> %a %H:%M")
        lines.append(f"- {(r.get('title') or '').replace(' #shorts', '')[:70]}{when}")
    skipped = studio.s.data_path / "logs" / "skipped.log"
    if skipped.exists():
        for row in skipped.read_text(encoding="utf-8").splitlines():
            parts = row.split("\t")
            if len(parts) == 3 and parts[0] >= since:
                lines.append(f"- SKIPPED: {parts[1]} - {parts[2]}")
    (studio.s.data_path / "logs" / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    gh = os.getenv("GITHUB_STEP_SUMMARY")
    if gh:  # shown on the run's page on github.com (works on the phone too)
        with open(gh, "a", encoding="utf-8") as fh:
            fh.write("### Today's Shorts\n\n" + "\n".join(lines) + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
