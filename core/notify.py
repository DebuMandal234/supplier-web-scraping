"""Order notifications for the admin panel (bell icon).

A new order -> one notification with everything needed to order it from the supplier:
order number, date, totals, payment / fulfilment status, customer + delivery address (when Shopify gives them),
and per item: what was bought (title, variant, SKU, quantity, price), the Shopify product, and the SUPPLIER
product it comes from (supplier, product title, link, supplier SKU / price / stock at the last check, and the
matching supplier variant).

Created from two places (never twice for the same order):
  * the Shopify webhook orders/create  -> within seconds   (webhook_server.py)
  * the orders job every 10 minutes    -> backup           (core/orders.py)
Table `notifications`; the admin opens it (marked read) and can remove it (hidden, kept in the table).
"""
import json
import logging
from datetime import datetime

import config

log = logging.getLogger("notify")
NAMES = {"beehive": "Beehive", "birlea": "Birlea", "julian_bowen": "Julian Bowen", "flair": "Flair", "gfw": "GFW"}


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _num(gid):
    return str(gid or "").rsplit("/", 1)[-1]


# ------------------------------------------------------------------ one shape for both sources
def order_from_webhook(p):
    """Shopify webhook (REST JSON) -> common order dict."""
    cust = p.get("customer") or {}
    addr = p.get("shipping_address") or {}
    name = (addr.get("name") or " ".join(x for x in [cust.get("first_name"), cust.get("last_name")] if x)).strip()
    return {
        "order_id": str(p.get("id") or ""), "number": p.get("name") or "", "created_at": p.get("created_at") or "",
        "total": str(p.get("current_total_price") or p.get("total_price") or ""), "currency": p.get("currency") or "",
        "financial": (p.get("financial_status") or "").upper(),
        "fulfillment": (p.get("fulfillment_status") or "unfulfilled").upper(),
        "customer_name": name, "email": p.get("email") or cust.get("email") or "",
        "phone": p.get("phone") or addr.get("phone") or cust.get("phone") or "",
        "address": {k: addr.get(k) for k in ("name", "company", "address1", "address2", "city", "province", "zip",
                                              "country", "phone") if addr.get(k)},
        "note": p.get("note") or "",
        "items": [{"title": li.get("title") or "", "variant_title": li.get("variant_title") or "",
                   "sku": li.get("sku") or "", "quantity": int(li.get("quantity") or 0),
                   "price": str(li.get("price") or ""), "product_id": str(li.get("product_id") or ""),
                   "variant_id": str(li.get("variant_id") or "")} for li in p.get("line_items") or []],
    }


def order_from_row(row):
    """Row saved by core/orders.py (GraphQL) -> common order dict."""
    try:
        addr = json.loads(row.get("shipping_address_json") or "null") or {}
    except ValueError:
        addr = {}
    try:
        items = json.loads(row.get("line_items_json") or "[]")
    except ValueError:
        items = []
    return {
        "order_id": row.get("shopify_order_id") or "", "number": row.get("order_number") or "",
        "created_at": row.get("created_at") or "", "total": row.get("total") or "", "currency": row.get("currency") or "",
        "financial": row.get("financial_status") or "", "fulfillment": row.get("fulfillment_status") or "",
        "customer_name": row.get("customer_name") or "", "email": row.get("email") or "", "phone": row.get("phone") or "",
        "address": {k: v for k, v in addr.items() if v}, "note": "",
        "items": [{k: it.get(k, "") for k in ("title", "variant_title", "sku", "quantity", "price", "product_id",
                                               "variant_id")} for it in items],
    }


# ------------------------------------------------------------------ find the supplier product
def _supplier_for(db, item):
    from core.db import table
    pid, sku = str(item.get("product_id") or ""), str(item.get("sku") or "").strip()
    cols = "title, url, sku, price, availability, shopify_id, variants_json, synced_at"
    for s in config.SUPPLIERS:
        t = table(s)
        row = None
        if pid:
            row = db.execute(f"SELECT {cols} FROM `{t}` WHERE shopify_id=%s LIMIT 1", (pid,)).fetchone()
        if row is None and sku:
            row = db.execute(f"SELECT {cols} FROM `{t}` WHERE sku=%s OR variants_json LIKE %s LIMIT 1",
                             (sku, f'%"{sku}"%')).fetchone()
        if row is None:
            continue
        title, url, psku, price, avail, sid, vjson, synced = row
        out = {"supplier": s, "supplier_name": NAMES.get(s, s), "supplier_title": title or "", "supplier_url": url or "",
               "supplier_sku": psku or "", "supplier_price": price or "", "supplier_stock": avail or "",
               "checked_at": synced or "", "supplier_variant": ""}
        try:
            variants = json.loads(vjson or "[]") or []
        except ValueError:
            variants = []
        for v in variants:
            if sku and str(v.get("sku") or "").strip().lower() == sku.lower():
                out.update({"supplier_sku": v.get("sku") or psku or "",
                            "supplier_price": v.get("price") or price or "",
                            "supplier_variant": " / ".join(o for o in v.get("options") or [] if o),
                            "supplier_stock": ("in stock" if v.get("in_stock") else "out of stock")
                            if v.get("in_stock") is not None else (avail or "")})
                break
        return out
    return {"supplier": "", "supplier_name": "not from these suppliers"}


def details(db, order):
    store = (config.SHOPIFY_ADMIN_STORE or config.SHOPIFY_STORE).replace(".myshopify.com", "")
    d = dict(order)
    d["items"] = []
    for it in order.get("items") or []:
        it = dict(it)
        it["shopify_link"] = (f"https://admin.shopify.com/store/{store}/products/{it['product_id']}"
                              if it.get("product_id") else "")
        it.update(_supplier_for(db, it))
        d["items"].append(it)
    d["order_link"] = f"https://admin.shopify.com/store/{store}/orders/{order.get('order_id')}"
    return d


# ------------------------------------------------------------------ create / list / read / remove
def create(db, order):
    """One notification per order. Returns True when created now."""
    oid = str(order.get("order_id") or "")
    if not oid:
        return False
    ref = f"order:{oid}"
    if db.execute("SELECT id FROM notifications WHERE ref=%s", (ref,)).fetchone():
        return False
    d = details(db, order)
    suppliers = sorted({i["supplier_name"] for i in d["items"] if i.get("supplier")})
    title = f"New order {d.get('number') or oid} · {d.get('total')} {d.get('currency')}".strip()
    summary = ", ".join(f"{i.get('quantity')} × {i.get('title')}" for i in d["items"])[:400]
    if suppliers:
        summary += f" — from {', '.join(suppliers)}"
    db.execute("INSERT INTO notifications (ref, kind, created_at, title, summary, details_json, read_at, removed_at) "
               "VALUES (%s, %s, %s, %s, %s, %s, '', '')",
               (ref, "order", _now(), title[:250], summary[:500], json.dumps(d, ensure_ascii=False)))
    db.commit()
    log.info("notification created: %s", title)
    return True


def safe_create(db, order):
    try:
        return create(db, order)
    except Exception as e:                    # a notification must never break orders / webhooks
        log.warning("order notification not created: %s", e)
        try:
            if db.dialect == "mysql":
                db.conn.rollback()
        except Exception:
            pass
        return False
