"""Webhook receiver (runs on the server all the time as the service "supplier-webhook").

    GET or POST https://ggatebeds.io/webhook          ->  200  "Pong"   (test endpoint, e.g. Postman)
    POST        https://ggatebeds.io/shopify/webhook  ->  Shopify webhooks: signature checked (HMAC with the app
                secret), saved in the MySQL table `webhook` (once per webhook ID), reply 200 straight away.
                Wrong/missing signature -> 401, nothing saved.

Caddy (the web server, set up by setup_webhook.sh) handles HTTPS for ggatebeds.io and passes the requests to
this program on 127.0.0.1:8000 (not reachable from the internet directly). Every request is written to
data/logs/webhook.log (method, path, headers that matter, the first 5,000 characters of the body).
Actions on webhooks (e.g. a new order) come later - see PLANNING.md.
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, "data", "logs")
os.makedirs(LOG_DIR, exist_ok=True)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                    handlers=[RotatingFileHandler(os.path.join(LOG_DIR, "webhook.log"), maxBytes=5 * 1024 * 1024,
                                                  backupCount=5),   # at most 6 files of 5 MB
                              logging.StreamHandler()])
log = logging.getLogger("webhook")

sys.path.insert(0, HERE)
import config  # noqa: E402  (reads .env)

HOST = os.getenv("WEBHOOK_HOST", "127.0.0.1")
PORT = int(os.getenv("WEBHOOK_PORT", "8000"))
MAX_BODY = 5 * 1024 * 1024      # refuse bodies larger than 5 MB
_ai_calls = []                   # times of /ai/rewrite-test calls (rate limit)


def verify_shopify(body, signature):
    """Shopify signs every webhook: base64(HMAC-SHA256(app secret, raw body)) in X-Shopify-Hmac-Sha256."""
    if not (config.SHOPIFY_WEBHOOK_SECRET and signature):
        return False
    digest = base64.b64encode(hmac.new(config.SHOPIFY_WEBHOOK_SECRET.encode("utf-8"), body,
                                       hashlib.sha256).digest()).decode()
    return hmac.compare_digest(digest, signature.strip())


def save_webhook(headers, body, db=None):
    """Save one verified Shopify webhook in the `webhook` table. Returns True if new, False if already saved."""
    from core.db import Database
    own = db is None
    db = db or Database(ensure_tables=False)        # one short connection per webhook (thread-safe)
    try:
        wid = headers.get("X-Shopify-Webhook-Id") or None
        if wid and db.execute("SELECT id FROM `webhook` WHERE webhook_id=%s", (wid,)).fetchone():
            return False
        keep = {k: v for k, v in headers.items() if k.lower().startswith("x-shopify") or k.lower() == "content-type"}
        db.execute("INSERT INTO `webhook` (received_at, topic, webhook_id, shop, api_version, triggered_at, verified, "
                   "headers_json, payload) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                   (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), headers.get("X-Shopify-Topic") or "", wid,
                    headers.get("X-Shopify-Shop-Domain") or "", headers.get("X-Shopify-API-Version") or "",
                    headers.get("X-Shopify-Triggered-At") or "", 1, json.dumps(keep),
                    body.decode("utf-8", "replace")))
        db.commit()
        if (headers.get("X-Shopify-Topic") or "") == "orders/create":     # new order -> admin notification now
            try:
                from core import notify
                notify.safe_create(db, notify.order_from_webhook(json.loads(body or b"{}")))
            except ValueError:
                pass
        return True
    finally:
        if own:
            db.close()


class Handler(BaseHTTPRequestHandler):
    server_version = "GGateWebhook/1.0"

    def _json(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _ai_test(self, body):
        """POST /ai/rewrite-test - try the Claude description rewrite (nothing is saved or listed).
        Protected: the header x-api-key must be the ANTHROPIC_API_KEY from .env (so strangers can't spend the
        credits); max AI_TEST_PER_HOUR calls an hour."""
        token = config.ANTHROPIC_API_KEY
        if not token:
            return self._json(500, {"ok": False, "error": "ANTHROPIC_API_KEY is not in .env"})
        if not hmac.compare_digest((self.headers.get("x-api-key") or "").strip(), token):
            return self._json(401, {"ok": False, "error": "header x-api-key missing or not the key in .env"})
        now = time.time()
        _ai_calls[:] = [t for t in _ai_calls if now - t < 3600]
        if len(_ai_calls) >= int(os.getenv("AI_TEST_PER_HOUR", "30") or 30):
            return self._json(429, {"ok": False, "error": "too many test calls this hour"})
        _ai_calls.append(now)
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            return self._json(400, {"ok": False, "error": "body must be JSON: {\"title\": ..., \"description\": ...}"})
        from core import rewrite
        from core.models import Product
        if not rewrite.enabled():
            return self._json(500, {"ok": False, "error": "ANTHROPIC_API_KEY is not in .env"})
        p = Product(supplier="flair", url="", title=str(data.get("title") or "Test product"),
                    description=str(data.get("description") or ""))
        rewrite._broken.clear()          # each test call tries the API again
        t0 = time.time()
        try:
            new_html, text, meta = rewrite.rewrite(p)
        except rewrite.RewriteError as e:
            return self._json(502, {"ok": False, "model": config.AI_REWRITE_MODEL, "error": str(e)})
        return self._json(200, {"ok": True, "model": config.AI_REWRITE_MODEL, "seconds": round(time.time() - t0, 1),
                                "html": new_html, "meta": meta})

    def _reply(self, code, text):
        data = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            return None
        return self.rfile.read(n) if n else b""

    def _handle(self):
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        body = self._body() if self.command in ("POST", "PUT", "PATCH") else b""
        if body is None:
            return self._reply(413, "Body too large")
        who = self.headers.get("X-Forwarded-For") or self.client_address[0]
        info = {k: self.headers.get(k) for k in ("Content-Type", "User-Agent", "X-Shopify-Topic",
                                                   "X-Shopify-Shop-Domain") if self.headers.get(k)}
        if path == "/admin" or path.startswith("/admin/"):     # admin panel: never log bodies (passwords)
            if self.command == "POST" or path.startswith("/admin/api/login"):
                log.info("%s %s from %s", self.command, path, who)
            from core import admin
            admin.handle(self, path, body)
            return
        shown = "(saved in the database)" if path == "/shopify/webhook" else \
            (body[:5000].decode("utf-8", "replace") if body else "-")
        log.info("%s %s from %s %s body=%s", self.command, self.path, who, json.dumps(info), shown)
        if path == "/webhook":
            return self._reply(200, "Pong")
        if path == "/shopify/webhook" and self.command == "POST":
            if not verify_shopify(body, self.headers.get("X-Shopify-Hmac-Sha256")):
                log.warning("Shopify webhook REFUSED (signature missing or wrong) - not saved")
                return self._reply(401, "Invalid signature")
            try:
                is_new = save_webhook({k: v for k, v in self.headers.items()}, body)
            except Exception as e:          # database problem: 500 -> Shopify sends it again later
                log.error("Shopify webhook could not be saved: %s", e)
                return self._reply(500, "Not saved")
            log.info("Shopify webhook %s %s", self.headers.get("X-Shopify-Topic"),
                     "saved" if is_new else "already saved (duplicate)")
            return self._reply(200, "OK")
        if path == "/ai/rewrite-test" and self.command == "POST":
            return self._ai_test(body)
        if path == "/":
            return self._reply(200, "G-Gate Beds webhook service is running")
        return self._reply(404, "Not found")

    do_GET = do_POST = do_PUT = do_PATCH = do_HEAD = _handle

    def log_message(self, fmt, *args):     # requests are logged in _handle
        pass


def main():
    try:                     # create the `webhook` table if needed
        from core.db import Database
        Database().close()
    except BaseException as e:
        log.error("Database not available (%s) - Shopify webhooks will get 500 until it is", e)
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    log.info("Webhook service listening on http://%s:%d  (started %s)", HOST, PORT, datetime.now())
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
