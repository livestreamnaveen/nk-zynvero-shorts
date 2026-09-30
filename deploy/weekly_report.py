"""Weekly performance report + automatic topic steering (runs Mondays in weekly-report.yml).

Reads the last 7 days from the YouTube Analytics API (views, subscribers gained, average % viewed per video),
groups them by series (from data/history.db) and:
  - writes reports/weekly-YYYY-MM-DD.md (and the GitHub run summary)
  - writes series_weights.json: series that bring more views/subscribers are picked more often (0.5x-3x)
Needs the analytics permission from `python -m purffle_shorts auth` (asked since the series update).
"""
from __future__ import annotations

import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from purffle_shorts import series, youtube  # noqa: E402
from purffle_shorts.config import Settings, load_env  # noqa: E402
from purffle_shorts.history import History  # noqa: E402


def main() -> int:
    load_env()
    s = Settings.from_env()
    if not youtube.has_scope(s, youtube.SCOPE_ANALYTICS):
        print("The YouTube login has no analytics permission yet - run `python -m purffle_shorts auth` on the Mac "
              "and update the YT_TOKEN_JSON secret. Report skipped.")
        return 0
    from googleapiclient.discovery import build
    creds = youtube.get_credentials(s, interactive=False)
    ya = build("youtubeAnalytics", "v2", credentials=creds, cache_discovery=False)
    end = date.today() - timedelta(days=3)   # YouTube Analytics data is complete only after ~2-3 days
    start = end - timedelta(days=6)
    r = ya.reports().query(ids="channel==MINE", startDate=start.isoformat(), endDate=end.isoformat(),
                           metrics="views,subscribersGained,averageViewPercentage,likes",
                           dimensions="video", sort="-views", maxResults=200).execute()
    rows = r.get("rows") or []
    totals = ya.reports().query(ids="channel==MINE", startDate=start.isoformat(), endDate=end.isoformat(),
                                metrics="views,subscribersGained,subscribersLost").execute().get("rows") or [[0, 0, 0]]
    hist = {v["youtube_id"]: v for v in History(s.data_path / "history.db").recent(2000) if v.get("youtube_id")}

    videos, by_series = [], {}
    for vid, views, subs, pct, likes in rows:
        h = hist.get(vid, {})
        key = h.get("series") or series.pick_series(h.get("subject") or "", h.get("source") or "", "",
                                                    h.get("title") or "") or "other"
        title = (h.get("title") or vid).replace(" #shorts", "")
        videos.append((title, key, int(views), int(subs), float(pct)))
        b = by_series.setdefault(key, [0, 0, 0, 0.0])
        b[0] += 1; b[1] += int(views); b[2] += int(subs); b[3] += float(pct)

    # weights: per-video views and subscribers relative to the channel average (subs count double)
    n_all = max(1, sum(b[0] for b in by_series.values()))
    avg_v = max(1.0, sum(b[1] for b in by_series.values()) / n_all)
    avg_s = max(0.2, sum(b[2] for b in by_series.values()) / n_all)
    weights = {}
    for k, (n, v, sub, _) in by_series.items():
        if k in series.SERIES and series.SERIES[k]["niches"] and n >= 2:
            score = (v / n / avg_v + 2 * (sub / n) / avg_s) / 3
            weights[k] = round(min(3.0, max(0.5, score)), 2)
    old = json.loads(Path("series_weights.json").read_text()) if Path("series_weights.json").exists() else {}
    merged = {k: round((old.get(k, 1.0) + weights.get(k, old.get(k, 1.0))) / 2, 2) for k in set(old) | set(weights)}
    Path("series_weights.json").write_text(json.dumps(dict(sorted(merged.items())), indent=2) + "\n")

    name = lambda k: series.SERIES[k]["name"] if k in series.SERIES else ("Weekly Deep Dives" if k == "weekly" else "Other")
    t = totals[0]
    lines = [f"# NK_Zynvero weekly report: {start:%d %b} - {end:%d %b %Y}", "",
             f"**Channel:** {int(t[0]):,} views, +{int(t[1])} / -{int(t[2])} subscribers (net {int(t[1]) - int(t[2]):+d})", "",
             "## By series", "", "| Series | Videos | Views | Views/video | Subs gained | Avg % viewed | Next week's weight |",
             "|---|---|---|---|---|---|---|"]
    for k, (n, v, sub, pct) in sorted(by_series.items(), key=lambda x: -x[1][1] / x[1][0]):
        lines.append(f"| {name(k)} | {n} | {v:,} | {v // n:,} | {sub} | {pct / n:.0f}% | {merged.get(k, '-')} |")
    lines += ["", "## Top 5 videos", "", "| Video | Series | Views | Subs | % viewed |", "|---|---|---|---|---|"]
    lines += [f"| {t_} | {name(k)} | {v:,} | {sub} | {p:.0f}% |" for t_, k, v, sub, p in videos[:5]]
    lines += ["", "## Bottom 5 videos", "", "| Video | Series | Views | Subs | % viewed |", "|---|---|---|---|---|"]
    lines += [f"| {t_} | {name(k)} | {v:,} | {sub} | {p:.0f}% |" for t_, k, v, sub, p in videos[-5:][::-1]]
    lines += ["", "Weights: series with more views and subscribers per video are picked more often next week "
              "(0.5x-3x, averaged with last week's so changes are gradual)."]
    report = "\n".join(lines) + "\n"
    Path("reports").mkdir(exist_ok=True)
    out = Path("reports") / f"weekly-{end:%Y-%m-%d}.md"
    out.write_text(report, encoding="utf-8")
    if os.getenv("GITHUB_STEP_SUMMARY"):
        Path(os.environ["GITHUB_STEP_SUMMARY"]).write_text(report, encoding="utf-8")
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
