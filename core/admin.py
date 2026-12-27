"""Admin panel for the client: https://ggatebeds.io/admin  (served by webhook_server.py).

One login: ADMIN_USERNAME / ADMIN_PASSWORD in .env. Session cookie (signed, HttpOnly, Secure, SameSite=Strict,
12 hours). 5 wrong passwords from one address -> locked for 15 minutes. Every change is a POST with the header
X-Requested-With (other websites can't send it).

Pages (one HTML page, admin_panel.html) and the JSON API behind them:
  GET  /admin/api/me | dashboard | suppliers | products | activity | orders
  POST /admin/api/login | logout
  POST /admin/api/suppliers/<s>/settings     {"list_enabled"|"sync_enabled"|"ai_rewrite": true/false}
  POST /admin/api/suppliers/<s>/credentials  {"username", "password"}   (both required)
  POST /admin/api/jobs/start  {"job": "list"|"sync"|"orders", "supplier"}
  POST /admin/api/jobs/stop   {"job": "list"|"sync", "supplier"}
  POST /admin/api/schedule    {"job": "list"|"sync"|"orders", "on": true/false}
  GET/POST /admin/api/pricing  VAT %, profit margin %, delivery charges, weight steps
"""
import hashlib
import hmac
import json
import logging
import os
import time
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse

import config

log = logging.getLogger("admin")
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGE = os.path.join(HERE, "admin_panel.html")
VNC_PAGE = os.path.join(HERE, "admin_vnc.html")
VNC_JS = os.path.join(HERE, "admin_vnc.js")
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
TYPES = {".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
         ".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml",
         ".png": "image/png", ".ico": "image/x-icon", ".json": "application/json", ".wasm": "application/wasm"}
COOKIE = "gg_admin"
SESSION_HOURS = 12
NO_LOGIN = {"gfw"}                       # public catalogue, no supplier login
NAMES = {"beehive": "Beehive", "birlea": "Birlea", "julian_bowen": "Julian Bowen", "flair": "Flair", "gfw": "GFW"}
_fails = {}                              # ip -> [times of wrong logins]


# ------------------------------------------------------------------ auth
def enabled():
    return bool(config.ADMIN_USERNAME and config.ADMIN_PASSWORD)


def _secret():
    path = os.path.join(config.DATA_DIR, "session.key")
    if not os.path.exists(path):
        os.makedirs(config.DATA_DIR, exist_ok=True)
        with open(path, "wb") as f:
            f.write(os.urandom(32))
        os.chmod(path, 0o600)
    with open(path, "rb") as f:
        key = f.read()
    # changing the password in .env logs out every open session
    return hashlib.sha256(key + config.ADMIN_USERNAME.encode() + config.ADMIN_PASSWORD.encode()).digest()


def _token():
    exp = int(time.time()) + SESSION_HOURS * 3600
    sig = hmac.new(_secret(), f"{config.ADMIN_USERNAME}|{exp}".encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def _valid(token):
    try:
        exp, sig = token.split(".", 1)
        if int(exp) < time.time():
            return False
        good = hmac.new(_secret(), f"{config.ADMIN_USERNAME}|{exp}".encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(good, sig)
    except (ValueError, AttributeError):
        return False


def _cookie_token(h):
    for part in (h.headers.get("Cookie") or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == COOKIE:
            return v
    return ""


def _locked(ip):
    now = time.time()
    _fails[ip] = [t for t in _fails.get(ip, []) if now - t < 900]
    return len(_fails[ip]) >= 5


# ------------------------------------------------------------------ helpers
def _send(h, code, obj, headers=None):
    data = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
    h.send_response(code)
    h.send_header("Content-Type", "application/json; charset=utf-8")
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Cache-Control", "no-store")
    for k, v in (headers or {}).items():
        h.send_header(k, v)
    h.end_headers()
    h.wfile.write(data)


def _page(h):
    with open(PAGE, "rb") as f:
        data = f.read()
    h.send_response(200)
    h.send_header("Content-Type", "text/html; charset=utf-8")
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Cache-Control", "no-store")
    h.send_header("X-Frame-Options", "DENY")
    h.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                             "script-src 'self' 'unsafe-inline'; img-src 'self' data:")
    h.end_headers()
    h.wfile.write(data)


def _file(h, path, csp=None):
    """Send a file (live-view page, its script, noVNC files)."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        _send(h, 404, {"error": "not found"})
        return
    h.send_response(200)
    h.send_header("Content-Type", TYPES.get(os.path.splitext(path)[1].lower(), "application/octet-stream"))
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Cache-Control", "no-store" if csp else "private, max-age=3600")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.send_header("X-Frame-Options", "SAMEORIGIN")
    if csp:
        h.send_header("Content-Security-Policy", csp)
    h.end_headers()
    if h.command != "HEAD":
        h.wfile.write(data)


def _novnc_file(h, rel):
    """/admin/novnc/<rel> -> a file of the noVNC client (apt-get install -y novnc), never outside its folder."""
    rel = os.path.normpath(rel).lstrip("/\\")
    if not rel or rel.startswith("..") or os.path.isabs(rel) or "\0" in rel:
        _send(h, 404, {"error": "not found"})
        return
    full = os.path.join(config.NOVNC_DIR, rel)
    if not os.path.isfile(full):
        _send(h, 404, {"error": "noVNC is not installed: apt-get install -y novnc"})
        return
    _file(h, full)


def _unmask(data, mask):
    if not data:
        return data
    key = (mask * (len(data) // 4 + 1))[:len(data)]
    return (int.from_bytes(data, "big") ^ int.from_bytes(key, "big")).to_bytes(len(data), "big")


def _ws_proxy(h, port):
    """WebSocket (from the noVNC page) <-> the live view's x11vnc on 127.0.0.1:port. Only reached after the
    admin login cookie was checked; the page must come from this site (Origin)."""
    import base64
    import socket
    import struct
    import threading
    key = h.headers.get("Sec-WebSocket-Key") or ""
    if not key or "websocket" not in (h.headers.get("Upgrade") or "").lower():
        _send(h, 400, {"error": "WebSocket expected"})
        return
    origin = h.headers.get("Origin")
    if origin and urlparse(origin).netloc != (h.headers.get("Host") or ""):
        _send(h, 403, {"error": "forbidden"})
        return
    try:
        tcp = socket.create_connection(("127.0.0.1", port), timeout=5)
        tcp.settimeout(None)
    except OSError:
        _send(h, 502, {"error": "live view not reachable"})
        return
    h.send_response(101, "Switching Protocols")
    h.send_header("Upgrade", "websocket")
    h.send_header("Connection", "Upgrade")
    h.send_header("Sec-WebSocket-Accept",
                  base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode())
    offered = [x.strip() for x in (h.headers.get("Sec-WebSocket-Protocol") or "").split(",") if x.strip()]
    if "binary" in offered:
        h.send_header("Sec-WebSocket-Protocol", "binary")
    h.end_headers()
    h.wfile.flush()
    h.close_connection = True
    lock, stop = threading.Lock(), threading.Event()

    def frame(op, payload=b""):
        n = len(payload)
        head = bytes([0x80 | op]) + (bytes([n]) if n < 126 else bytes([126]) + struct.pack("!H", n) if n < 65536
                                      else bytes([127]) + struct.pack("!Q", n))
        with lock:
            h.wfile.write(head + payload)
            h.wfile.flush()

    def from_vnc():
        try:
            while not stop.is_set():
                d = tcp.recv(65536)
                if not d:
                    break
                frame(2, d)
        except OSError:
            pass
        stop.set()
        for step in (lambda: frame(8), lambda: h.connection.shutdown(socket.SHUT_RDWR)):
            try:
                step()
            except OSError:
                pass

    t = threading.Thread(target=from_vnc, daemon=True)
    t.start()

    def read(n):
        d = h.rfile.read(n)
        if len(d) < n:
            raise EOFError
        return d
    try:
        while not stop.is_set():
            b1, b2 = read(2)
            op, n = b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack("!H", read(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", read(8))[0]
            if n > 4 * 1024 * 1024:
                break
            mask = read(4) if b2 & 0x80 else b""
            payload = read(n)
            if mask:
                payload = _unmask(payload, mask)
            if op == 8:
                break
            if op == 9:
                frame(10, payload)
            elif op in (0, 1, 2) and payload:
                tcp.sendall(payload)
    except (EOFError, OSError, ValueError):
        pass
    finally:
        stop.set()
        try:
            tcp.close()
        except OSError:
            pass
        t.join(3)


def _db():
    from core.db import Database
    return Database(ensure_tables=False)


def _store_handle():
    store = config.SHOPIFY_ADMIN_STORE or config.SHOPIFY_STORE
    return store.replace("https://", "").replace(".myshopify.com", "").strip("/ ")


def _alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def _rows(db, sql, args=()):
    cur = db.execute(sql, args)
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


# ------------------------------------------------------------------ API: read
def api_dashboard(db):
    from core import proc
    runs = _rows(db, "SELECT * FROM job_runs WHERE status='running' ORDER BY started_at")
    running = []
    for r in runs:
        if _alive(r["pid"]):
            running.append(r)
        else:          # the process is gone (crash, reboot)
            db.execute("UPDATE job_runs SET status='ended' WHERE id=%s", (r["id"],))
    db.commit()
    last = {}
    for r in _rows(db, "SELECT * FROM job_runs WHERE status<>'running' ORDER BY id DESC LIMIT 200"):
        last.setdefault(f"{r['job']}:{r['supplier']}", r)
    counts = {}
    from core.db import table
    for s in config.SUPPLIERS:
        try:
            c = db.execute(
                f"SELECT COUNT(*), SUM(shopify_id<>''), SUM(shopify_id='' AND shopify_status NOT LIKE 'DUPLICATE%%'), "
                f"SUM(shopify_status LIKE '%%ERROR%%'), SUM(COALESCE(description_original,'')<>'') "
                f"FROM `{table(s)}`").fetchone()
            counts[s] = {"total": int(c[0] or 0), "in_shopify": int(c[1] or 0), "waiting": int(c[2] or 0),
                         "errors": int(c[3] or 0), "ai": int(c[4] or 0)}
        except Exception:
            counts[s] = {"total": 0, "in_shopify": 0, "waiting": 0, "errors": 0, "ai": 0}
    week = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
    today = datetime.now().strftime("%Y-%m-%d")
    o = db.execute("SELECT COUNT(*), SUM(created_at>=%s) FROM orders", (week,)).fetchone()
    a = db.execute("SELECT COUNT(*) FROM activity_log WHERE at>=%s", (today,)).fetchone()
    return {"running": running, "last": last, "counts": counts, "names": NAMES, "schedule": proc.schedule(),
            "orders_total": int(o[0] or 0), "orders_week": int(o[1] or 0), "activity_today": int(a[0] or 0),
            "now": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}


def api_suppliers(db):
    from core import control
    sets = control.all_settings(db=db) or {}
    out = []
    for s in config.SUPPLIERS:
        st = sets.get(s, {})
        out.append({"supplier": s, "name": NAMES.get(s, s), "list_enabled": bool(st.get("list_enabled", 1)),
                    "sync_enabled": bool(st.get("sync_enabled", 1)), "ai_rewrite": bool(st.get("ai_rewrite", 0)),
                    "needs_login": s not in NO_LOGIN})
    return {"suppliers": out, "ai_key": bool(config.ANTHROPIC_API_KEY)}


STATUS_FILTER = {
    "listed": "shopify_id<>'' AND shopify_status LIKE 'listed%%'",
    "linked": "shopify_id<>'' AND shopify_status LIKE '%%linked%%'",
    "in_shopify": "shopify_id<>''",
    "waiting": "shopify_id='' AND shopify_status NOT LIKE 'DUPLICATE%%'",
    "error": "shopify_status LIKE '%%ERROR%%'",
}


def api_products(db, q):
    from core.db import table
    s = (q.get("supplier") or [config.SUPPLIERS[0]])[0]
    if s not in config.SUPPLIERS:
        return {"error": "unknown supplier"}
    page = max(1, int((q.get("page") or ["1"])[0] or 1))
    where, args = ["1=1"], []
    term = (q.get("q") or [""])[0].strip()
    if term:
        where.append("(title LIKE %s OR sku LIKE %s OR shopify_id LIKE %s)")
        args += [f"%{term}%"] * 3
    stf = (q.get("status") or [""])[0]
    if stf in STATUS_FILTER:
        where.append(STATUS_FILTER[stf])
    w = " AND ".join(where)
    total = db.execute(f"SELECT COUNT(*) FROM `{table(s)}` WHERE {w}", tuple(args)).fetchone()[0]
    rows = _rows(db, f"SELECT id, title, sku, url, shopify_id, price, shopify_price, availability, shopify_status, "
                     f"synced_at, scraped_at, COALESCE(description_original,'')<>'' AS ai "
                     f"FROM `{table(s)}` WHERE {w} ORDER BY id DESC LIMIT 50 OFFSET %s",
                 tuple(args + [(page - 1) * 50]))
    return {"supplier": s, "page": page, "pages": max(1, -(-int(total) // 50)), "total": int(total),
            "rows": rows, "store": _store_handle()}


def api_activity(db, q):
    n = min(500, max(1, int((q.get("limit") or ["100"])[0] or 100)))
    return {"rows": _rows(db, "SELECT * FROM activity_log ORDER BY id DESC LIMIT %s", (n,)),
            "store": _store_handle(), "names": NAMES}


def api_orders(db, q):
    from core.db import table
    page = max(1, int((q.get("page") or ["1"])[0] or 1))
    total = db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    orders = _rows(db, "SELECT shopify_order_id, order_number, created_at, financial_status, fulfillment_status, "
                       "cancelled_at, total, currency, customer_name FROM orders ORDER BY created_at DESC "
                       "LIMIT 30 OFFSET %s", ((page - 1) * 30,))
    ids = [o["shopify_order_id"] for o in orders]
    items = []
    if ids:
        items = _rows(db, f"SELECT * FROM order_items WHERE shopify_order_id IN ({', '.join(['%s'] * len(ids))})",
                      tuple(ids))
    pids = list({i["product_id"] for i in items if i.get("product_id")})
    where = {}
    if pids:
        for s in config.SUPPLIERS:
            for r in _rows(db, f"SELECT shopify_id, url FROM `{table(s)}` WHERE shopify_id IN "
                               f"({', '.join(['%s'] * len(pids))})", tuple(pids)):
                where.setdefault(r["shopify_id"], {"supplier": s, "url": r["url"]})
    for o in orders:
        o["items"] = []
        for i in items:
            if i["shopify_order_id"] == o["shopify_order_id"]:
                i = dict(i)
                i.update(where.get(i.get("product_id"), {"supplier": "", "url": ""}))
                o["items"].append(i)
    return {"page": page, "pages": max(1, -(-int(total) // 30)), "total": int(total), "rows": orders,
            "store": _store_handle(), "names": NAMES}


def api_pricing_get(db):
    from core import control, pricing
    pricing._cfg_cache.clear()
    cur = pricing.settings()
    return {"current": cur, "defaults": pricing.env_settings(), "updated_at": control.pricing_updated_at(db=db),
            "big_keywords": pricing.BIG_KEYWORDS, "not_big": pricing.NOT_BIG, "medium_keywords": pricing.MEDIUM_KEYWORDS}


def _num(v, lo, hi, what):
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{what}: enter a number")
    if not lo <= f <= hi:
        raise ValueError(f"{what}: must be between {lo:g} and {hi:g}")
    return round(f, 2)


def api_pricing_save(db, body):
    from core import control, pricing
    try:
        vals = {
            "vat_percent": _num(body.get("vat_percent"), 0, 50, "VAT %"),
            "margin_percent": _num(body.get("margin_percent"), 0, 300, "Profit margin %"),
            "margin_on": "supplier_price" if str(body.get("margin_on")).startswith("supplier") else "total",
            "round_9_99": bool(body.get("round_9_99")),
            "delivery_min": _num(body.get("delivery_min"), 0, 1000, "Small item delivery"),
            "delivery_medium": _num(body.get("delivery_medium"), 0, 1000, "Medium item delivery"),
            "delivery_max": _num(body.get("delivery_max"), 0, 1000, "Big item delivery"),
        }
        steps = []
        for i, st in enumerate(body.get("weight_steps") or []):
            kg = _num(st[0], 0.1, 1000, f"Weight step {i + 1} (kg)")
            fee = _num(st[1], 0, 1000, f"Weight step {i + 1} (£)")
            steps.append([kg, fee])
        if len({kg for kg, _ in steps}) != len(steps):
            raise ValueError("Weight steps: each 'up to kg' value only once")
        vals["weight_steps"] = sorted(steps)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    old = pricing.settings()
    if not control.save_pricing(vals, db=db):
        return {"ok": False, "error": "could not save"}
    pricing._cfg_cache.clear()
    log.info("admin: pricing changed from %s to %s", {k: old.get(k) for k in vals}, vals)
    return {"ok": True, "message": "Saved. New listings use it straight away; all listed products get the new "
                                   "price at the next daily price + stock update."}


# ------------------------------------------------------------------ API: change
def api_settings(db, supplier, body):
    from core import control
    changed = []
    for k in ("list_enabled", "sync_enabled", "ai_rewrite"):
        if k in body:
            if control.set_setting(supplier, k, bool(body[k]), db=db):
                changed.append(k)
    log.info("admin: %s settings changed %s", supplier, {k: body[k] for k in changed})
    return {"ok": bool(changed)}


def api_credentials(db, supplier, body):
    from core import control
    user = str(body.get("username") or "").strip()
    pw = str(body.get("password") or "")
    if supplier in NO_LOGIN or not user or not pw:
        return {"ok": False, "error": "username and password are both required"}
    ok = control.set_credentials(supplier, user, pw, db=db)
    log.info("admin: %s login changed (username %s%s)", supplier, user, ", new password" if pw else "")
    return {"ok": bool(ok)}


def api_start(body):
    from core import proc
    job, s = body.get("job"), body.get("supplier") or ""
    if job == "orders":
        argv = ["orders"]
    elif job in ("list", "sync", "login") and s in config.SUPPLIERS:
        argv = [job, s]
    else:
        return {"ok": False, "error": "unknown job or supplier"}
    try:
        # started by a person: a login that needs a captcha / check waits up to 10 minutes for them
        proc.start(argv, env={"HUMAN_LOGIN_WAIT": "600", "MANUAL_RUN": "1"})
    except RuntimeError as e:
        return {"ok": False, "error": str(e)}
    log.info("admin: started %s", " ".join(argv))
    if job == "login":
        return {"ok": True, "message": "Logging in… if a check appears, it opens here for you to solve."}
    return {"ok": True, "message": "Started. If another run of the same kind is busy, it starts after that one."}


def api_stop(db, body):
    from core import control
    job, s = body.get("job"), body.get("supplier") or ""
    ok = control.request_stop(job, s, db=db)
    log.info("admin: stop requested %s %s", job, s)
    return {"ok": bool(ok), "message": "Stopping after the current product (within about a minute)."}


# ------------------------------------------------------------------ router
def handle(h, path, body):
    """Called by webhook_server for every /admin path. Returns True when handled."""
    if not (path == "/admin" or path.startswith("/admin/")):
        return False
    ip = h.headers.get("X-Forwarded-For") or h.client_address[0]
    if not enabled():
        _send(h, 503, {"error": "Admin panel is off: set ADMIN_USERNAME and ADMIN_PASSWORD in .env"})
        return True
    if path in ("/admin", "/admin/") and h.command == "GET":
        _page(h)
        return True
    if path in ("/admin/vnc", "/admin/vnc.js") or path.startswith("/admin/novnc/"):    # live view (noVNC)
        if not _valid(_cookie_token(h)):
            _send(h, 401, {"error": "login needed"})
        elif path == "/admin/vnc":
            host = h.headers.get("Host") or ""
            _file(h, VNC_PAGE, "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                               f"connect-src 'self' wss://{host} ws://{host}; frame-ancestors 'self'")
        elif path == "/admin/vnc.js":
            _file(h, VNC_JS)
        else:
            _novnc_file(h, path[len("/admin/novnc/"):])
        return True
    if not path.startswith("/admin/api/"):
        _send(h, 404, {"error": "not found"})
        return True
    ep = path[len("/admin/api/"):]
    if h.command == "POST" and h.headers.get("X-Requested-With") != "admin-panel":
        _send(h, 403, {"error": "forbidden"})
        return True
    try:
        data = json.loads(body or b"{}") if h.command == "POST" else {}
    except ValueError:
        data = {}

    if ep == "login" and h.command == "POST":
        if _locked(ip):
            _send(h, 429, {"error": "Too many wrong logins - try again in 15 minutes."})
            return True
        u_ok = hmac.compare_digest(str(data.get("username") or ""), config.ADMIN_USERNAME)
        p_ok = hmac.compare_digest(str(data.get("password") or ""), config.ADMIN_PASSWORD)
        if not (u_ok and p_ok):
            _fails.setdefault(ip, []).append(time.time())
            log.warning("admin: wrong login from %s", ip)
            time.sleep(1)
            _send(h, 401, {"error": "Wrong username or password."})
            return True
        _fails.pop(ip, None)
        log.info("admin: login from %s", ip)
        _send(h, 200, {"ok": True}, {"Set-Cookie": f"{COOKIE}={_token()}; Path=/admin; HttpOnly; Secure; "
                                                   f"SameSite=Strict; Max-Age={SESSION_HOURS * 3600}"})
        return True
    if ep == "logout" and h.command == "POST":
        _send(h, 200, {"ok": True}, {"Set-Cookie": f"{COOKIE}=; Path=/admin; HttpOnly; Secure; SameSite=Strict; "
                                                   f"Max-Age=0"})
        return True
    if not _valid(_cookie_token(h)):
        _send(h, 401, {"error": "login needed"})
        return True
    if ep == "me":
        _send(h, 200, {"ok": True, "user": config.ADMIN_USERNAME})
        return True
    if ep.startswith("live"):                     # a supplier login waiting for a person (captcha / check)
        from core import live
        parts = ep.split("/")
        if ep == "live" and h.command == "GET":
            _send(h, 200, {"waiting": live.all_states(),
                           "novnc": os.path.isfile(os.path.join(config.NOVNC_DIR, "core", "rfb.js"))})
        elif len(parts) == 3 and parts[1] in config.SUPPLIERS and parts[2] == "vnc-info" and h.command == "GET":
            info = live.vnc_info(parts[1])
            _send(h, 200 if info else 404, {"password": info["password"]} if info else {"error": "no live view"})
        elif len(parts) == 3 and parts[1] in config.SUPPLIERS and parts[2] == "vnc" and h.command == "GET":
            info = live.vnc_info(parts[1])
            if not info:
                _send(h, 404, {"error": "no live view"})
            else:
                log.info("admin: live view of %s opened", parts[1])
                _ws_proxy(h, info["port"])
        elif len(parts) == 3 and parts[1] in config.SUPPLIERS and parts[2] == "screen" and h.command == "GET":
            try:
                with open(live.screen_path(parts[1]), "rb") as f:
                    data = f.read()
            except OSError:
                _send(h, 404, {"error": "no screen"})
                return True
            h.send_response(200)
            h.send_header("Content-Type", "image/png" if data[:4] == b"\x89PNG" else "image/jpeg")
            h.send_header("Content-Length", str(len(data)))
            h.send_header("Cache-Control", "no-store")
            h.end_headers()
            h.wfile.write(data)
        elif len(parts) == 3 and parts[1] in config.SUPPLIERS and parts[2] == "cmd" and h.command == "POST":
            t = data.get("type")
            cmd = ({"type": "click", "x": float(data.get("x") or 0), "y": float(data.get("y") or 0)} if t == "click"
                   else {"type": "text", "text": str(data.get("text") or "")[:200]} if t == "text"
                   else {"type": "key", "key": str(data.get("key") or "")} if t == "key" else None)
            ok = bool(cmd) and live.send(parts[1], cmd)
            _send(h, 200, {"ok": ok})
        else:
            _send(h, 404, {"error": "not found"})
        return True

    q = parse_qs(urlparse(h.path).query)
    db = _db()
    try:
        if h.command == "GET" and ep == "dashboard":
            out = api_dashboard(db)
        elif h.command == "GET" and ep == "suppliers":
            out = api_suppliers(db)
        elif h.command == "GET" and ep == "products":
            out = api_products(db, q)
        elif h.command == "GET" and ep == "activity":
            out = api_activity(db, q)
        elif h.command == "GET" and ep == "orders":
            out = api_orders(db, q)
        elif h.command == "GET" and ep == "notifications":
            rows = _rows(db, "SELECT id, created_at, title, summary, read_at FROM notifications WHERE removed_at='' "
                             "ORDER BY id DESC LIMIT 100")
            out = {"rows": rows, "unread": sum(1 for r in rows if not r["read_at"])}
        elif h.command == "GET" and ep.startswith("notifications/") and ep.count("/") == 1:
            nid = ep.split("/")[1]
            r = _rows(db, "SELECT id, created_at, title, read_at, details_json FROM notifications WHERE id=%s "
                          "AND removed_at=''", (nid,))
            if r:
                if not r[0]["read_at"]:          # opened = read
                    db.execute("UPDATE notifications SET read_at=%s WHERE id=%s",
                               (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), nid))
                    db.commit()
                r[0]["details"] = json.loads(r[0].pop("details_json") or "{}")
                out = r[0]
            else:
                out = None
        elif h.command == "POST" and ep.startswith("notifications/") and ep.endswith("/remove"):
            nid = ep.split("/")[1]
            db.execute("UPDATE notifications SET removed_at=%s WHERE id=%s",
                       (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), nid))
            db.commit()
            out = {"ok": True}
        elif h.command == "GET" and ep == "pricing":
            out = api_pricing_get(db)
        elif h.command == "POST" and ep == "pricing":
            out = api_pricing_save(db, data)
        elif h.command == "POST" and ep == "jobs/start":
            out = api_start(data)
        elif h.command == "POST" and ep == "jobs/stop":
            out = api_stop(db, data)
        elif h.command == "POST" and ep == "schedule":
            from core import proc
            ok, msg = proc.set_schedule(str(data.get("job") or ""), bool(data.get("on")))
            log.info("admin: schedule %s -> %s (%s)", data.get("job"), data.get("on"), msg)
            out = {"ok": ok, "message": msg}
        elif h.command == "POST" and ep.startswith("suppliers/") and ep.count("/") == 2:
            _, s, what = ep.split("/")
            if s not in config.SUPPLIERS:
                out = {"ok": False, "error": "unknown supplier"}
            elif what == "settings":
                out = api_settings(db, s, data)
            elif what == "credentials":
                out = api_credentials(db, s, data)
            else:
                out = None
        else:
            out = None
        if out is None:
            _send(h, 404, {"error": "not found"})
        else:
            _send(h, 200, out)
    except Exception as e:
        log.exception("admin API %s failed", ep)
        _send(h, 500, {"error": f"server error: {e}"})
    finally:
        try:
            db.close()
        except Exception:
            pass
    return True
