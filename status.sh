#!/bin/bash
# One-command health check for PurffleShorts / NK_Zynvero.   Usage: ./status.sh
cd "$(dirname "$0")" || exit 1
PY=purffle_shorts/venv/bin/python
b=$'\e[1m'; g=$'\e[32m'; r=$'\e[31m'; y=$'\e[33m'; n=$'\e[0m'

echo "${b}== Autopilot${n}"
if [ "$(uname)" = "Linux" ]; then
  systemctl is-active --quiet purffle-shorts && echo "  ${g}running${n} (systemd)" || echo "  ${r}Not running${n} — sudo systemctl start purffle-shorts"
elif launchctl print "gui/$(id -u)/com.nkzynvero.purffle-shorts" >/dev/null 2>&1; then
  launchctl print "gui/$(id -u)/com.nkzynvero.purffle-shorts" | grep -E "^\s*(state|pid) =" | sed 's/^\s*/  /'
else
  echo "  ${r}Not running${n} — start it: ./autopilot/autopilot.sh start"
fi

echo "${b}== Ollama${n}"
if curl -s -m 3 http://localhost:11434/api/tags >/dev/null; then echo "  ${g}running${n}"; else echo "  ${r}NOT running${n} — open the Ollama app (scripts will fail)"; fi

echo "${b}== Videos${n}"
PYTHONWARNINGS=ignore "$PY" - <<'PY'
import os, sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from dotenv import dotenv_values
env = dotenv_values(".env")
limit = int((env.get("YT_DAILY_LIMIT") or "6").split()[0])
ist = ZoneInfo(env.get("TIMEZONE") or "Asia/Kolkata")
pt = datetime.now(ZoneInfo("America/Los_Angeles")).replace(hour=0, minute=0, second=0, microsecond=0)
start = pt.astimezone(timezone.utc).isoformat(timespec="seconds")
c = sqlite3.connect("file:data/history.db?mode=ro", uri=True)
used = c.execute("SELECT COUNT(*) FROM videos WHERE uploaded_at >= ?", (start,)).fetchone()[0]
reset = (pt.timestamp() + 86400)
print(f"  Uploads today: {used}/{limit}  (left: {max(0, limit-used)}; resets {datetime.fromtimestamp(reset, ist):%d %b %H:%M} IST)")
for st in ("queued", "rendered", "failed"):
    rows = c.execute("SELECT id, title FROM videos WHERE status=? ORDER BY id", (st,)).fetchall()
    if rows:
        print(f"  {st} ({len(rows)}):")
        for i, t in rows[-5:]:
            print(f"    #{i} {t.replace(' #shorts','')}")
rows = c.execute("SELECT id, title, publish_at FROM videos WHERE status='scheduled' ORDER BY publish_at").fetchall()
future = [(i, t, p) for i, t, p in rows if p and p > datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')]
if future:
    print(f"  scheduled to go public ({len(future)}):")
    for i, t, p in future:
        when = datetime.strptime(p, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(ist)
        print(f"    {when:%d %b %H:%M}  #{i} {t.replace(' #shorts','')}")
tf = env.get("TOPICS_FILE") or "topics.txt"
if os.path.exists(tf):
    lines = [l.strip() for l in open(tf, encoding="utf-8") if l.strip() and not l.startswith("#")]
    done = {k for (k,) in c.execute("SELECT key FROM topics_used WHERE key LIKE 'file:%'")}
    print(f"  topics.txt: {sum(1 for l in lines if f'file:{l}'.lower() not in done)} unused of {len(lines)}")
PY

echo "${b}== Checks${n}"
m=$(ls music 2>/dev/null | grep -ciE '\.(mp3|m4a|wav)$'); [ "$m" -gt 0 ] && echo "  music tracks: $m" || echo "  ${y}music/ is empty${n} — videos have no background music"
[ -f token.json ] && echo "  YouTube login: token.json present (app In production — login does not expire weekly)" || echo "  ${r}token.json missing${n} — run: python -m purffle_shorts auth"

echo "${b}== Last log lines${n}"
tail -6 data/logs/autopilot.log 2>/dev/null | sed 's/^/  /'
last=$(stat -f %m data/logs/autopilot.log 2>/dev/null || stat -c %Y data/logs/autopilot.log 2>/dev/null || echo 0); age=$(( ($(date +%s) - last) / 60 ))
[ "$age" -gt 90 ] && echo "  ${y}Log quiet for ${age} min${n} — normal if sleeping until the quota reset; otherwise run ./autopilot/autopilot.sh restart"
