"""Settings and live status shared between the jobs and the admin panel (MySQL tables).

  supplier_settings     per supplier: weekly listing on/off, daily update on/off, AI description on/off,
                        "stop now" requests
  supplier_credentials  supplier logins changed in the admin panel (password encrypted; overrides .env)
  job_runs              one row per supplier per run: running / finished, progress counters, current product
  activity_log          every price / stock change sent to Shopify (the panel shows the newest 100)

Everything here is best-effort: if the database can't be reached the jobs carry on exactly as before.
"""
import logging
import os
import time
from datetime import datetime

import config

log = logging.getLogger("control")
_cache = {}


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _db(db=None):
    if db is not None:
        return db
    if config.STORAGE != "mysql":
        return None
    from core import db as D
    return D.database()


def _safe(default=None):
    def wrap(fn):
        def inner(*a, **kw):
            try:
                return fn(*a, **kw)
            except Exception as e:                  # never let the panel bookkeeping break a job
                log.debug("control.%s failed: %s", fn.__name__, e)
                try:
                    d = _db(kw.get("db"))
                    if d is not None and d.dialect == "mysql":
                        d.conn.rollback()
                except Exception:
                    pass
                return default
        return inner
    return wrap


# ---------------------------------------------------------------- settings
def _defaults(supplier):
    return {"supplier": supplier, "list_enabled": 1, "sync_enabled": 1,
            "ai_rewrite": 1 if supplier in config.AI_REWRITE_SUPPLIERS or "all" in config.AI_REWRITE_SUPPLIERS else 0,
            "stop_list_at": "", "stop_sync_at": "", "updated_at": ""}


def _ensure_row(d, supplier):
    if d.execute("SELECT id FROM supplier_settings WHERE supplier=%s", (supplier,)).fetchone() is None:
        row = _defaults(supplier)
        row["updated_at"] = _now()
        keys = list(row)
        d.execute(f"INSERT INTO supplier_settings ({', '.join(keys)}) VALUES ({', '.join(['%s'] * len(keys))})",
                  tuple(row[k] for k in keys))
        d.commit()


@_safe(default=None)
def all_settings(db=None):
    d = _db(db)
    if d is None:
        return {s: _defaults(s) for s in config.SUPPLIERS}
    out = {}
    cols = list(_defaults("x"))
    for s in config.SUPPLIERS:
        _ensure_row(d, s)
        r = d.execute(f"SELECT {', '.join(cols)} FROM supplier_settings WHERE supplier=%s", (s,)).fetchone()
        out[s] = dict(zip(cols, r))
    return out


def settings(supplier, db=None):
    """Cached 30 s in job processes."""
    key = ("settings", supplier)
    hit = _cache.get(key)
    if db is None and hit and time.time() - hit[0] < 30:
        return hit[1]
    allset = all_settings(db=db) or {}
    val = allset.get(supplier) or _defaults(supplier)
    _cache[key] = (time.time(), val)
    return val


@_safe(default=False)
def set_setting(supplier, field, value, db=None):
    if field not in ("list_enabled", "sync_enabled", "ai_rewrite") or supplier not in config.SUPPLIERS:
        return False
    d = _db(db)
    _ensure_row(d, supplier)
    d.execute(f"UPDATE supplier_settings SET {field}=%s, updated_at=%s WHERE supplier=%s",
              (1 if value else 0, _now(), supplier))
    d.commit()
    return True


@_safe(default=False)
def request_stop(job, supplier, db=None):
    """The running job of this supplier stops after the product it is working on."""
    if job not in ("list", "sync") or supplier not in config.SUPPLIERS:
        return False
    d = _db(db)
    _ensure_row(d, supplier)
    d.execute(f"UPDATE supplier_settings SET stop_{job}_at=%s WHERE supplier=%s", (_now(), supplier))
    d.commit()
    return True


@_safe(default=False)
def stop_requested(job, supplier, since):
    """True when 'Stop now' was pressed for this job + supplier after `since` (the run's start time)."""
    key = ("stop", job, supplier)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < 10:
        val = hit[1]
    else:
        d = _db()
        if d is None:
            return False
        r = d.execute(f"SELECT stop_{job}_at FROM supplier_settings WHERE supplier=%s", (supplier,)).fetchone()
        d.commit()
        val = (r[0] if r else "") or ""
        _cache[key] = (time.time(), val)
    return bool(val) and val >= since


# ---------------------------------------------------------------- job runs
class Run:
    """Progress of one job for one supplier, written to job_runs (at most every 5 seconds)."""

    def __init__(self, job, supplier):
        self.job, self.supplier, self.id = job, supplier, None
        self.started = _now()
        self.counts = {"checked": 0, "listed": 0, "changed": 0, "errors": 0}
        self.current, self._last = "", 0
        self._start()

    @_safe()
    def _start(self):
        d = _db()
        if d is None:
            return
        # runs of this job + supplier left "running" by a crash are closed
        d.execute("UPDATE job_runs SET status='ended', finished_at=%s WHERE job=%s AND supplier=%s AND "
                  "status='running'", (self.started, self.job, self.supplier))
        cur = d.execute("INSERT INTO job_runs (job, supplier, pid, started_at, status, updated_at) "
                        "VALUES (%s, %s, %s, %s, 'running', %s)",
                        (self.job, self.supplier, os.getpid(), self.started, self.started))
        self.id = cur.lastrowid
        d.commit()

    def add(self, item="", **inc):
        for k, v in inc.items():
            self.counts[k] = self.counts.get(k, 0) + v
        if item:
            self.current = str(item)[:490]
        if time.time() - self._last >= 5:
            self._write()

    @_safe()
    def _write(self, status="running", summary=None):
        self._last = time.time()
        d = _db()
        if d is None or not self.id:
            return
        sql = ("UPDATE job_runs SET checked=%s, listed=%s, changed=%s, errors=%s, current_item=%s, status=%s, "
               "updated_at=%s")
        args = [self.counts["checked"], self.counts["listed"], self.counts["changed"], self.counts["errors"],
                self.current, status, _now()]
        if status != "running":
            sql += ", finished_at=%s, summary=%s"
            args += [_now(), summary or ""]
        d.execute(sql + " WHERE id=%s", tuple(args + [self.id]))
        d.commit()

    def stop_requested(self):
        return stop_requested(self.job, self.supplier, self.started)

    def finish(self, status="finished", summary=""):
        self.current = ""
        self._write(status=status, summary=summary)


# ---------------------------------------------------------------- activity
@_safe()
def activity(supplier, title, sku, shopify_id, old_price="", new_price="", old_stock="", new_stock=""):
    d = _db()
    if d is None:
        return
    d.execute("INSERT INTO activity_log (at, supplier, title, sku, shopify_id, old_price, new_price, old_stock, "
              "new_stock) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
              (_now(), supplier, str(title)[:490], str(sku or "")[:190], str(shopify_id or ""),
               str(old_price if old_price is not None else ""), str(new_price if new_price is not None else ""),
               str(old_stock if old_stock is not None else ""), str(new_stock if new_stock is not None else "")))
    d.commit()
    _cache["act_n"] = _cache.get("act_n", 0) + 1
    if _cache["act_n"] % 500 == 0:          # keep the table small: newest 5000 rows
        r = d.execute("SELECT id FROM activity_log ORDER BY id DESC LIMIT 1 OFFSET 5000").fetchone()
        if r:
            d.execute("DELETE FROM activity_log WHERE id<=%s", (r[0],))
            d.commit()


# ---------------------------------------------------------------- supplier logins (encrypted)
def _fernet():
    from cryptography.fernet import Fernet
    path = os.path.join(config.DATA_DIR, "admin.key")
    if not os.path.exists(path):
        os.makedirs(config.DATA_DIR, exist_ok=True)
        with open(path, "wb") as f:
            f.write(Fernet.generate_key())
        os.chmod(path, 0o600)
    with open(path, "rb") as f:
        return Fernet(f.read().strip())


@_safe(default=False)
def set_credentials(supplier, username, password, db=None):
    if supplier not in config.SUPPLIERS:
        return False
    d = _db(db)
    enc = _fernet().encrypt(password.encode()).decode() if password else None
    row = d.execute("SELECT password_enc FROM supplier_credentials WHERE supplier=%s", (supplier,)).fetchone()
    if row is None:
        d.execute("INSERT INTO supplier_credentials (supplier, username, password_enc, updated_at) "
                  "VALUES (%s, %s, %s, %s)", (supplier, username, enc or "", _now()))
    else:
        d.execute("UPDATE supplier_credentials SET username=%s, password_enc=%s, updated_at=%s WHERE supplier=%s",
                  (username, enc if enc is not None else row[0], _now(), supplier))
    d.commit()
    return True


@_safe(default=None)
def get_credentials(supplier, db=None):
    """(username, password) saved in the admin panel, or None (then .env is used)."""
    d = _db(db)
    if d is None:
        return None
    r = d.execute("SELECT username, password_enc FROM supplier_credentials WHERE supplier=%s",
                  (supplier,)).fetchone()
    d.commit()
    if not r or not r[0] or not r[1]:
        return None
    return r[0], _fernet().decrypt(r[1].encode()).decode()


@_safe(default=None)
def credentials_info(supplier, db=None):
    """For the panel: which username is used and where it comes from (never the password)."""
    d = _db(db)
    r = d.execute("SELECT username, password_enc, updated_at FROM supplier_credentials WHERE supplier=%s",
                  (supplier,)).fetchone() if d else None
    if r and r[0] and r[1]:
        return {"username": r[0], "source": "admin panel", "updated_at": r[2], "needs_login": True}
    user, pw = config.env_credentials(supplier)
    return {"username": user, "source": ".env" if user else "", "updated_at": "", "needs_login": True}


# ---------------------------------------------------------------- pricing (admin panel "Pricing" tab)
@_safe(default=None)
def pricing_saved(db=None):
    """{name: value} saved in the admin panel (values stored as JSON)."""
    import json
    d = _db(db)
    if d is None:
        return None
    rows = d.execute("SELECT name, value FROM pricing_settings").fetchall()
    d.commit()
    out = {}
    for name, value in rows:
        try:
            out[name] = json.loads(value)
        except (TypeError, ValueError):
            pass
    return out


@_safe(default=False)
def save_pricing(values, db=None):
    import json
    d = _db(db)
    for name, value in values.items():
        v = json.dumps(value)
        if d.execute("SELECT id FROM pricing_settings WHERE name=%s", (name,)).fetchone():
            d.execute("UPDATE pricing_settings SET value=%s, updated_at=%s WHERE name=%s", (v, _now(), name))
        else:
            d.execute("INSERT INTO pricing_settings (name, value, updated_at) VALUES (%s, %s, %s)",
                      (name, v, _now()))
    d.commit()
    return True


@_safe(default="")
def pricing_updated_at(db=None):
    d = _db(db)
    r = d.execute("SELECT MAX(updated_at) FROM pricing_settings").fetchone()
    return (r[0] or "") if r else ""
