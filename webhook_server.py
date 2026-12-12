"""Webhook receiver (runs on the server all the time as the service "supplier-webhook").

    GET or POST https://ggatebeds.io/webhook   ->  200  "Pong"

Caddy (the web server, set up by setup_webhook.sh) handles HTTPS for ggatebeds.io and passes the requests to
this program on 127.0.0.1:8000 (not reachable from the internet directly). Every request is written to
data/logs/webhook.log (method, path, headers that matter, the first 5,000 characters of the body).
Shopify order webhooks will be added here later (e.g. /shopify/orders).
"""
import json
import logging
import os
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

HOST = os.getenv("WEBHOOK_HOST", "127.0.0.1")
PORT = int(os.getenv("WEBHOOK_PORT", "8000"))
MAX_BODY = 5 * 1024 * 1024      # refuse bodies larger than 5 MB


class Handler(BaseHTTPRequestHandler):
    server_version = "GGateWebhook/1.0"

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
        log.info("%s %s from %s %s body=%s", self.command, self.path, who, json.dumps(info),
                 body[:5000].decode("utf-8", "replace") if body else "-")
        if path == "/webhook":
            return self._reply(200, "Pong")
        if path == "/":
            return self._reply(200, "G-Gate Beds webhook service is running")
        return self._reply(404, "Not found")

    do_GET = do_POST = do_PUT = do_PATCH = do_HEAD = _handle

    def log_message(self, fmt, *args):     # requests are logged in _handle
        pass


def main():
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    log.info("Webhook service listening on http://%s:%d  (started %s)", HOST, PORT, datetime.now())
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
