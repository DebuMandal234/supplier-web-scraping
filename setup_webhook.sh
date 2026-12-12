#!/usr/bin/env bash
# One-time: put the webhook online at https://ggatebeds.io/webhook   ->  bash setup_webhook.sh
#  * Caddy web server: gets and renews the free HTTPS certificate for the domain by itself
#  * service "supplier-webhook": runs webhook_server.py all the time, restarts after a crash or a reboot
# The domain must already point to this server (DNS A record @ -> server IP).
set -e
cd "$(dirname "$0")"
DIR="$(pwd)"
DOMAIN="${1:-ggatebeds.io}"
export DEBIAN_FRONTEND=noninteractive

echo "== 1/4 Caddy web server"
if ! command -v caddy >/dev/null; then
  apt-get update -y
  if ! apt-get install -y caddy; then
    apt-get install -y debian-keyring debian-archive-keyring apt-transport-https curl gnupg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' > /etc/apt/sources.list.d/caddy-stable.list
    apt-get update -y
    apt-get install -y caddy
  fi
fi

echo "== 2/4 HTTPS site $DOMAIN -> webhook service"
cat > /etc/caddy/Caddyfile <<CADDY
$DOMAIN, www.$DOMAIN {
    reverse_proxy 127.0.0.1:8000
}
CADDY
systemctl enable caddy
systemctl restart caddy

echo "== 3/4 webhook service (always running)"
cat > /etc/systemd/system/supplier-webhook.service <<UNIT
[Unit]
Description=G-Gate Beds webhook receiver
After=network.target

[Service]
WorkingDirectory=$DIR
ExecStart=$DIR/.venv/bin/python $DIR/webhook_server.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now supplier-webhook
systemctl restart supplier-webhook

echo "== 4/4 firewall"
if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  ufw allow 80/tcp && ufw allow 443/tcp
fi

sleep 3
apt-get clean       # remove downloaded install packages (frees disk space)
echo
echo "Local test: $(curl -s http://127.0.0.1:8000/webhook)"
echo "Webhook URL: https://$DOMAIN/webhook   (GET or POST -> Pong)"
echo "The HTTPS certificate is fetched on the first visit; if the domain was changed recently, wait a few minutes."
echo "Logs: tail -f $DIR/data/logs/webhook.log     Service: systemctl status supplier-webhook"
