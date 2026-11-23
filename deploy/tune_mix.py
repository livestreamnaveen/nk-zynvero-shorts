"""Auto-steer the topic mix toward what is working (runs at most once a week, from gh_actions_run.py).

Looks at every Short published 2-16 days ago (old enough to have settled, recent enough to reflect the current
style), takes the MEDIAN views per series (one viral hit doesn't skew it) and writes:
  - series_weights.json  -> how often each series is picked for open-ended topics (0.5x - 3x)
  - mix.json             -> how many of the planner's 21 weekly topics each series gets (min 1 each)
Uses only the YouTube Data API statistics call (1 quota unit per 50 videos)."""
from __future__ import annotations

import json
import logging
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from purffle_shorts import youtube  # noqa: E402
from purffle_shorts.config import Settings, load_env  # noqa: E402
from purffle_shorts.history import History  # noqa: E402

log = logging.getLogger("purffle")
PILLARS = ["games", "temple", "places", "lost", "engineering"]  # treasure removed Nov 23 (never got views)
SLOTS = 28  # topics per planned week (4 a day)
STAMP = ROOT / "mix.json"


def main() -> int:
    load_env()
    s = Settings.from_env()
    try:
        last = json.loads(STAMP.read_text()).get("updated", "") if STAMP.exists() else ""
        if last and datetime.now(timezone.utc) - datetime.fromisoformat(last) < timedelta(days=6):
            log.info("Topic mix: tuned on %s already this week", last[:10])
            return 0
    except Exception:
        pass
    now = datetime.now(timezone.utc)
    recs = []
    for r in History(s.data_path / "history.db").recent(400):
        when = r.get("publish_at") or r.get("uploaded_at") or ""
        try:
            t = datetime.fromisoformat(when.replace("Z", "+00:00"))
            t = t if t.tzinfo else t.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if r.get("youtube_id") and r.get("style") != "long" and r.get("series") in PILLARS \
                and timedelta(days=2) <= now - t <= timedelta(days=16):
            recs.append(r)
    if len(recs) < 8:
        log.info("Topic mix: only %d settled Shorts - keeping the current mix", len(recs))
        return 0
    yt = youtube.service(s, interactive=False)
    views = {}
    for k in range(0, len(recs), 50):
        resp = yt.videos().list(part="statistics", id=",".join(r["youtube_id"] for r in recs[k:k + 50])).execute()
        views.update({it["id"]: int(it["statistics"].get("viewCount", 0)) for it in resp.get("items", [])})
    by = {}
    for r in recs:
        if r["youtube_id"] in views:
            by.setdefault(r["series"], []).append(views[r["youtube_id"]])
    overall = statistics.median([v for vs in by.values() for v in vs]) or 1
    # Nov 2026: the old 0.5x floor, 1.0x for untested series and "move halfway" flattened everything - gaming had the
    # best median views but only 4 of 21 slots. Now: a wider 0.25x-3x range, untested series get a small 0.6x
    # trial share, and the weights move 2/3 of the way to what the views say each week.
    weights = {}
    for k in PILLARS:
        vs = by.get(k, [])
        weights[k] = round(min(3.0, max(0.25, statistics.median(vs) / overall)), 2) if len(vs) >= 2 else 0.6
    old = json.loads((ROOT / "series_weights.json").read_text()) if (ROOT / "series_weights.json").exists() else {}
    merged = dict(old)
    merged.update({k: round(float(old.get(k, 1.0)) / 3 + w * 2 / 3, 2) for k, w in weights.items()})
    (ROOT / "series_weights.json").write_text(json.dumps(dict(sorted(merged.items())), indent=2) + "\n")
    # slots grow with the SQUARE of the weight, so the best series clearly lead (views gap -> topic gap); min 1 each
    sq = {k: merged[k] ** 2 for k in PILLARS}
    total = sum(sq.values()) or 1
    mix = {k: max(1, round(SLOTS * sq[k] / total)) for k in PILLARS}
    while sum(mix.values()) > SLOTS:  # trim the largest back to SLOTS
        mix[max(mix, key=mix.get)] -= 1
    while sum(mix.values()) < SLOTS:
        mix[max(PILLARS, key=lambda k: merged[k])] += 1
    # never let one series take over the feed: at most 12 of 28 (the rest keep the channel varied)
    while max(mix.values()) > 12:
        top = max(mix, key=mix.get)
        mix[top] -= 1
        mix[sorted((k for k in PILLARS if k != top), key=lambda k: -merged[k])[0]] += 1
    STAMP.write_text(json.dumps({"updated": now.isoformat(timespec="seconds"), "mix": mix,
                                 "median_views": {k: statistics.median(v) for k, v in by.items()}}, indent=2) + "\n")
    log.info("Topic mix tuned from %d Shorts (median views %s): %s", len(recs),
             {k: statistics.median(v) for k, v in by.items()}, mix)
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
    sys.exit(main())
