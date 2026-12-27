#!/usr/bin/env bash
# One-time setup of the Linux server (Ubuntu 24.04, Hostinger VPS). Run inside the project folder:
#     bash setup_vps.sh
# Installs Python, Google Chrome and the program's packages, sets the server clock to UK time,
# and makes sure the scheduler (cron) starts by itself whenever the server boots.
set -e
cd "$(dirname "$0")"
export DEBIAN_FRONTEND=noninteractive

echo "== 1/5 system packages"
apt-get update -y
apt-get install -y git python3 python3-venv python3-pip wget ca-certificates fonts-liberation cron util-linux unzip xvfb xdotool x11vnc novnc

echo "== 2/5 Google Chrome"
if ! command -v google-chrome >/dev/null; then
  wget -q -O /tmp/chrome.deb https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
  apt-get install -y /tmp/chrome.deb
  rm -f /tmp/chrome.deb
fi
google-chrome --version

echo "== 3/5 server clock: UK time (Sunday 02:00 / daily 06:00 are UK times)"
timedatectl set-timezone Europe/London || ln -sf /usr/share/zoneinfo/Europe/London /etc/localtime
echo "Europe/London" > /etc/timezone

echo "== 4/5 Python packages"
python3 -m venv .venv
.venv/bin/pip install --upgrade pip -q
.venv/bin/pip install -r requirements.txt -q

echo "== 5/5 scheduler"
systemctl enable --now cron
chmod +x run_job.sh
mkdir -p data/logs

apt-get clean       # remove downloaded install packages (frees disk space)
echo
echo "Setup done. Next:"
echo "  nano .env                                        (paste your settings - .env is never in GitHub)"
echo "  .venv/bin/python main.py shopify-check"
echo "  .venv/bin/python main.py list gfw --limit 5     (and each other supplier)"
echo "  .venv/bin/python main.py schedule"
