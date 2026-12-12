#!/usr/bin/env bash
# Runs one scheduled job on the Linux server, e.g.:  ./run_job.sh sync all
#  * never two runs at the same time (a run still busy -> the new one waits up to 3 hours, then skips)
#  * one automatic retry 20 minutes later if the run ended with errors
#  * one log file per run in data/logs/, logs older than 60 days are deleted
#  * no garbage: old debug files (14 days), unused chromedriver versions (60 days) and browsers left
#    running by a crashed run are removed; Chrome's own temporary folders are removed by the program
cd "$(dirname "$0")" || exit 1
mkdir -p data/logs
LOG="data/logs/$(date +%Y-%m-%d_%H%M)-$1.log"
PY=".venv/bin/python"
[ -x "$PY" ] || PY="python3"
find data/logs -name '*.log' -mtime +60 -delete 2>/dev/null
find data/debug -type f -mtime +14 -delete 2>/dev/null          # debug screenshots/pages: 14 days
# chromedriver versions Selenium downloaded but has not used for 60 days
find "$HOME/.cache/selenium" -mindepth 3 -maxdepth 3 -type d -mtime +60 -exec rm -rf {} + 2>/dev/null

(
  if ! flock -w 10800 9; then
    echo "$(date) another run was still busy after 3 hours - skipped" >> "$LOG"
    exit 1
  fi
  # browsers left running by a crashed run (older than 12 hours) are closed
  ps -eo pid=,etimes=,args= | awk '$2 > 43200 && /scraper-chrome-/ {print $1}' | xargs -r kill 2>/dev/null
  echo "===== $(date) : $* =====" >> "$LOG"
  if ! "$PY" main.py "$@" >> "$LOG" 2>&1; then
    echo "===== $(date) : finished with errors - retrying in 20 minutes =====" >> "$LOG"
    sleep 1200
    "$PY" main.py "$@" >> "$LOG" 2>&1
    echo "===== $(date) : retry finished (exit code $?) =====" >> "$LOG"
  else
    echo "===== $(date) : finished OK =====" >> "$LOG"
  fi
) 9>/tmp/supplier-scraper.lock
