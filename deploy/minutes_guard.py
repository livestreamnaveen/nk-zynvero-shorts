"""Free-minutes guard for the autopilot: 4 Shorts a day while this month's GitHub Actions minutes will last,
3 a day when they won't, back to 4 by itself once they will again (or when the new month resets them).

GitHub Free gives 2,000 Linux minutes a month (UTC calendar month) to private repos. The token a workflow gets
cannot read the account's billing page, so usage is estimated from this repo's own runs this month: each run's
start-to-finish time, rounded UP to whole minutes (that is how GitHub bills each job). If other private repos on the
account also use Actions, lower MINUTES_BUDGET to leave room for them.

Rule: at the pace used so far this month, would the month end above MINUTES_SAFETY (95%) of the budget?
yes -> YT_DAILY_LIMIT=MINUTES_SAFE_LIMIT (3), and the last PUBLISH_TIMES slot is dropped; no -> unchanged.
Writes the result to $GITHUB_ENV for the later steps. Any error -> unchanged (never blocks the run).
"""
from __future__ import annotations

import calendar
import json
import math
import os
import urllib.request
from datetime import datetime, timezone


def _runs(repo: str, token: str, since: str) -> list[dict]:
    out, page = [], 1
    while page <= 20:
        url = (f"https://api.github.com/repos/{repo}/actions/runs?per_page=100&page={page}"
               f"&created=%3E%3D{since}")
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}",
                                                   "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            batch = json.load(r).get("workflow_runs", [])
        out += batch
        if len(batch) < 100:
            break
        page += 1
    return out


def _ts(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def main() -> None:
    now = datetime.now(timezone.utc)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    days = calendar.monthrange(now.year, now.month)[1]
    budget = float(os.getenv("MINUTES_BUDGET") or 2000)
    safety = float(os.getenv("MINUTES_SAFETY") or 0.95)
    safe_limit = int(os.getenv("MINUTES_SAFE_LIMIT") or 3)
    normal = int(os.getenv("YT_DAILY_LIMIT") or 4)

    # public repos get free, unlimited minutes on GitHub's standard runners: nothing to save
    repo = os.environ["GITHUB_REPOSITORY"]
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}",
                                 headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
                                          "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        if json.load(r).get("private") is False:
            print(f"Public repo: Actions minutes are free -> {normal} Shorts today")
            return

    used = 0
    for run in _runs(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"], start.date().isoformat()):
        a = _ts(run.get("run_started_at"))
        b = _ts(run.get("updated_at")) if run.get("status") == "completed" else now
        if a and b and b > a:
            used += math.ceil((b - a).total_seconds() / 60)

    elapsed = max((now - start).total_seconds() / 86400, 1.0)  # days, at least 1 (early-month runs are noisy)
    left = days - (now - start).total_seconds() / 86400
    projected = used + used / elapsed * left
    tight = projected > budget * safety
    limit = safe_limit if tight and normal > safe_limit else normal
    print(f"Actions minutes this month (this repo): ~{used} used, ~{projected:.0f} projected of {budget:.0f} "
          f"-> {limit} Shorts today{' (saving minutes)' if limit < normal else ''}")

    if limit < normal:
        lines = [f"YT_DAILY_LIMIT={limit}"]
        times = [t for t in (os.getenv("PUBLISH_TIMES") or "").split(",") if t.strip()]
        if len(times) > limit:
            lines.append("PUBLISH_TIMES=" + ",".join(times[:limit]))
        with open(os.environ["GITHUB_ENV"], "a") as f:
            f.write("\n".join(lines) + "\n")
        with open(os.environ.get("GITHUB_STEP_SUMMARY", os.devnull), "a") as f:
            f.write(f"Minutes guard: ~{used} min used, ~{projected:.0f} projected of {budget:.0f} -> "
                    f"{limit} Shorts today\n")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # the guard must never stop the day's Shorts
        print(f"Minutes guard skipped ({str(e)[:150]}) - normal daily limit")
