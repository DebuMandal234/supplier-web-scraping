#!/usr/bin/env bash
# Update the server to the newest code from GitHub:   bash update_vps.sh
#  * .env, Supplier Data.xlsx, access token.txt and data/ are never in GitHub, so they are never touched
#  * new Python packages (requirements.txt) are installed
#  * shows which settings are in .env.example but missing in your .env (add them by hand with: nano .env)
set -e
cd "$(dirname "$0")"
git pull --ff-only
.venv/bin/pip install -r requirements.txt -q
chmod +x run_job.sh setup_vps.sh update_vps.sh 2>/dev/null || true
if [ -f .env ] && [ -f .env.example ]; then
  missing=$(grep -oE '^[A-Z_]+=' .env.example | tr -d '=' | while read -r k; do grep -qE "^$k=" .env || echo "$k"; done)
  if [ -n "$missing" ]; then
    echo "Settings in .env.example that are not in your .env (defaults are used; add them only if needed):"
    echo "$missing" | sed 's/^/  /'
  fi
fi
if systemctl is-active --quiet supplier-webhook 2>/dev/null; then
  systemctl restart supplier-webhook && echo "Webhook service restarted with the new code"
fi
.venv/bin/python -c "import main; print('Now running version', main.VERSION)"
