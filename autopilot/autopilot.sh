#!/bin/bash
# PurffleShorts autopilot control:  ./autopilot/autopilot.sh start|stop|restart|status|logs
LABEL="com.nkzynvero.purffle-shorts"
SRC="$(cd "$(dirname "$0")" && pwd)/$LABEL.plist"
DST="$HOME/Library/LaunchAgents/$LABEL.plist"
case "$1" in
  start)   mkdir -p "$HOME/Library/LaunchAgents" "$(dirname "$SRC")/../data/logs"
           cp "$SRC" "$DST"
           launchctl bootstrap "gui/$(id -u)" "$DST" 2>/dev/null || launchctl kickstart -k "gui/$(id -u)/$LABEL"
           echo "Autopilot started." ;;
  stop)    launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null; rm -f "$DST"; echo "Autopilot stopped and removed from login." ;;
  restart) "$0" stop; sleep 2; "$0" start ;;
  status)  launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null | grep -E "state|pid|last exit" || echo "Not running." ;;
  logs)    tail -f "$(dirname "$SRC")/../data/logs/autopilot.log" "$(dirname "$SRC")/../data/logs/autopilot.err.log" ;;
  *)       echo "Usage: $0 start|stop|restart|status|logs" ;;
esac
