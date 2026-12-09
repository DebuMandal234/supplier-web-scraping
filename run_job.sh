#!/usr/bin/env bash
# Runs one scheduled job on the Linux server, e.g.:  ./run_job.sh sync all
#  * never two runs at the same time (a run still busy -> the new one waits up to 3 hours, then skips)
#  * one automatic retry 20 minutes later if the run ended with errors
#  * one log file per run in data/logs/, logs older than 60 days are deleted
cd "$(dirname "$0")" || exit 1
mkdir -p data/logs
LOG="data/logs/$(date +%Y-%m-%d_%H%M)-$1.log"
PY=".venv/bin/python"
[ -x "$PY" ] || PY="python3"
find data/logs -name '*.log' -mtime +60 -delete 2>/dev/null

(
  if ! flock -w 10800 9; then
    echo "$(date) another run was still busy after 3 hours - skipped" >> "$LOG"
    exit 1
  fi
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
