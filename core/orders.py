"""Stage 3 - Shopify orders -> MySQL tables `orders` and `order_items`.

`main.py orders` (every 10 minutes from cron) asks Shopify for the orders of the last ORDERS_DAYS days (7) and:
  * saves orders that are not in the table yet (+ one row per ordered item in `order_items`),
  * updates the status columns of orders already saved when Shopify changed them (paid, fulfilled, cancelled).
Nothing in Shopify is changed - orders are only read (permission read_orders).

Customer details (name, email, phone, address) are only given to apps with Shopify's "protected customer data"
access. Without it the orders are saved without those details (a warning says so once per run).
`on_new_order()` is the place for the actions on a new order (later).
"""
import json
import logging
import re
from datetime import datetime, timedelta, timezone

import config
from core.shopify import ShopifyError

log = logging.getLogger("orders")

_ITEMS = """lineItems(first: 100) { nodes { id title variantTitle sku quantity vendor
              originalUnitPriceSet { shopMoney { amount currencyCode } }
              product { id } variant { id } } }"""
_CUSTOMER = """email phone customer { id displayName }
               shippingAddress { name company address1 address2 city province zip country phone }"""
_QUERY = """query($q: String!, $after: String) {
  orders(first: 50, after: $after, query: $q, sortKey: CREATED_AT) {
    pageInfo { hasNextPage endCursor }
    nodes { id name createdAt updatedAt cancelledAt displayFinancialStatus displayFulfillmentStatus
            currentTotalPriceSet { shopMoney { amount currencyCode } }
            %s
            %s } } }"""


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _num(gid):
    return str(gid or "").rsplit("/", 1)[-1]


def _fetch(shop, since, with_customer):
    q = _QUERY % (_ITEMS, _CUSTOMER if with_customer else "")
    out, after = [], None
    while True:
        d = shop.gql(q, {"q": f"created_at:>='{since}'", "after": after})
        conn = d.get("orders") or {}
        out += conn.get("nodes") or []
        page = conn.get("pageInfo") or {}
        if not page.get("hasNextPage") or len(out) > 5000:
            return out
        after = page.get("endCursor")


def fetch_shopify_orders(shop, days):
    """Orders created in the last `days` days. Returns (orders, customer_details_included)."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    refreshed = False
    while True:
        try:
            return _fetch(shop, since, True), True
        except ShopifyError as e:
            msg = str(e)
            if re.search(r"read_orders|access denied for orders", msg, re.I):
                if shop.uses_client_credentials and not refreshed:   # new permissions only come with a new token
                    refreshed = True
                    log.info("No permission to read orders with the saved token - asking Shopify for a fresh token")
                    shop.token = shop._client_credentials_token()
                    continue
                raise ShopifyError("the app has no permission to read orders: add the 'read_orders' scope to the "
                                   "app in dev.shopify.com, release it and approve it in the store") from None
            if re.search(r"customer|protected|not approved|access denied", msg, re.I):
                log.warning("Shopify doesn't give this app customer details (name, email, phone, address) - "
                            "orders are saved without them. To get them, request 'Protected customer data' "
                            "access in the app's settings in dev.shopify.com.")
                return _fetch(shop, since, False), False
            raise


def _row(o):
    money = (o.get("currentTotalPriceSet") or {}).get("shopMoney") or {}
    items = []
    for li in (o.get("lineItems") or {}).get("nodes") or []:
        price = ((li.get("originalUnitPriceSet") or {}).get("shopMoney") or {}).get("amount") or ""
        items.append({"line_item_id": _num(li.get("id")), "product_id": _num((li.get("product") or {}).get("id")),
                      "variant_id": _num((li.get("variant") or {}).get("id")), "sku": li.get("sku") or "",
                      "title": li.get("title") or "", "variant_title": li.get("variantTitle") or "",
                      "vendor": li.get("vendor") or "", "quantity": int(li.get("quantity") or 0), "price": price})
    cust = o.get("customer") or {}
    addr = o.get("shippingAddress")
    return {
        "shopify_order_id": _num(o.get("id")), "order_number": o.get("name") or "",
        "created_at": o.get("createdAt") or "", "shopify_updated_at": o.get("updatedAt") or "",
        "financial_status": o.get("displayFinancialStatus") or "",
        "fulfillment_status": o.get("displayFulfillmentStatus") or "", "cancelled_at": o.get("cancelledAt") or "",
        "total": money.get("amount") or "", "currency": money.get("currencyCode") or "",
        "customer_name": (addr or {}).get("name") or cust.get("displayName") or "",
        "email": o.get("email") or "", "phone": o.get("phone") or (addr or {}).get("phone") or "",
        "shipping_address_json": json.dumps(addr, ensure_ascii=False) if addr else "",
        "line_items_json": json.dumps(items, ensure_ascii=False), "order_json": json.dumps(o, ensure_ascii=False),
    }, items


STATUS_COLS = ("shopify_updated_at", "financial_status", "fulfillment_status", "cancelled_at", "total",
               "currency", "order_json", "line_items_json")


def save_orders(db, orders, with_customer=True):
    """Insert new orders, update changed ones. Returns (new_rows, updated_count)."""
    new, updated = [], 0
    for o in orders:
        row, items = _row(o)
        oid = row["shopify_order_id"]
        if not oid:
            continue
        old = db.execute("SELECT shopify_updated_at FROM `orders` WHERE shopify_order_id=%s", (oid,)).fetchone()
        if old is None:
            row["first_seen"] = row["last_checked"] = _now()
            keys = list(row)
            db.execute(f"INSERT INTO `orders` ({', '.join('`%s`' % k for k in keys)}) "
                       f"VALUES ({', '.join(['%s'] * len(keys))})", tuple(row[k] for k in keys))
            for it in items:
                it = dict(it, shopify_order_id=oid)
                ks = list(it)
                ins = "INSERT IGNORE" if db.dialect == "mysql" else "INSERT OR IGNORE"
                db.execute(f"{ins} INTO `order_items` ({', '.join('`%s`' % k for k in ks)}) "
                           f"VALUES ({', '.join(['%s'] * len(ks))})", tuple(it[k] for k in ks))
            new.append(row)
        else:
            cols = list(STATUS_COLS)
            if with_customer:
                cols += ["customer_name", "email", "phone", "shipping_address_json"]
            if (old[0] or "") != row["shopify_updated_at"]:
                db.execute(f"UPDATE `orders` SET {', '.join('`%s`=%%s' % c for c in cols)}, `last_checked`=%s "
                           f"WHERE shopify_order_id=%s", tuple(row[c] for c in cols) + (_now(), oid))
                updated += 1
            else:
                db.execute("UPDATE `orders` SET `last_checked`=%s WHERE shopify_order_id=%s", (_now(), oid))
        db.commit()
    return new, updated


def on_new_order(row, db=None):
    """New order: log line + notification in the admin panel (bell icon) with the supplier products."""
    log.info("NEW ORDER %s  %s %s  %s  (%s)", row["order_number"], row["total"], row["currency"],
             row["financial_status"], row["customer_name"] or "no customer details")
    if db is not None:
        from core import notify
        notify.safe_create(db, notify.order_from_row(row))


def run(shop, db, days=None):
    days = days or config.ORDERS_DAYS
    orders, with_customer = fetch_shopify_orders(shop, days)
    new, updated = save_orders(db, orders, with_customer)
    for row in new:
        on_new_order(row, db)
    log.info("Orders of the last %d days: %d in Shopify, %d new saved, %d updated", days, len(orders), len(new),
             updated)
    return new, updated
