#!/usr/bin/env bash
# Runs one job on the Linux server (from cron, or from 'main.py start'), e.g.:  ./run_job.sh sync all
#  * each kind of job has its own lock: list, sync and orders can run at the same time, but never two of the
#    same kind:
#      - list   : waits up to 3 hours for the previous list run, then skips
#      - sync   : if the previous sync cycle is still busy it just carries on - this start is skipped
#      - orders : (every 10 minutes) skipped if the previous one is still busy
#  * list / sync: one automatic retry 20 minutes later if the run ended with errors
#  * one log file per run in data/logs/ (orders: one file per day), logs older than 60 days are deleted
#  * no garbage: old debug files (14 days), unused chromedriver versions (60 days) and browsers left
#    running by a crashed run are removed; Chrome's own temporary folders are removed by the program
cd "$(dirname "$0")" || exit 1
mkdir -p data/logs
JOB="$1"
# started by cron (not by a person in the admin panel): automatic run -> the login guard applies
[ -z "$MANUAL_RUN" ] && export AUTO_RUN=1
PY=".venv/bin/python"
[ -x "$PY" ] || PY="python3"

if [ "$JOB" = "orders" ]; then
  LOG="data/logs/orders-$(date +%Y-%m-%d).log"
  (
    flock -n 9 || exit 0
    "$PY" main.py "$@" >> "$LOG" 2>&1
  ) 9>/tmp/supplier-scraper-orders.lock
  exit 0
fi

LOG="data/logs/$(date +%Y-%m-%d_%H%M)-$JOB.log"
find data/logs -name '*.log' -mtime +60 -delete 2>/dev/null
find data/debug -type f -mtime +14 -delete 2>/dev/null          # debug screenshots/pages: 14 days
# chromedriver versions Selenium downloaded but has not used for 60 days
find "$HOME/.cache/selenium" -mindepth 3 -maxdepth 3 -type d -mtime +60 -exec rm -rf {} + 2>/dev/null

case "$JOB" in
  sync) WAIT="-n" ;;           # a sync cycle still running continues; don't start a second one
  *)    WAIT="-w 10800" ;;
esac

(
  if ! flock $WAIT 9; then
    echo "$(date) a previous '$JOB' run is still busy - this start was skipped" >> "$LOG"
    exit 0
  fi
  # browsers/chromedrivers left behind by a crashed run (their program is gone, older than 1 hour) are closed;
  # browsers of jobs that are still running are not touched
  ps -eo pid=,ppid=,etimes=,args= | awk '$2 == 1 && $3 > 3600 && /chromedriver|scraper-chrome-/ {print $1}' \
    | xargs -r kill 2>/dev/null
  echo "===== $(date) : $* =====" >> "$LOG"
  if ! "$PY" main.py "$@" >> "$LOG" 2>&1 && { [ "$JOB" = "list" ] || [ "$JOB" = "sync" ]; } \
     && [ -z "$MANUAL_RUN" ]; then
    echo "===== $(date) : finished with errors - retrying in 20 minutes =====" >> "$LOG"
    sleep 1200
    # only the suppliers that did not finish OK; suppliers whose login just failed are not tried again
    "$PY" main.py "$@" --retry >> "$LOG" 2>&1
    echo "===== $(date) : retry finished (exit code $?) =====" >> "$LOG"
  else
    echo "===== $(date) : finished OK =====" >> "$LOG"
  fi
) 9>"/tmp/supplier-scraper-$JOB.lock"
