"""The two jobs of the project.

STEP 1  list  (first run now, then weekly on Sunday)
    Browse the supplier site, save every NEW product to its Excel tab, and list it in Shopify as ACTIVE (SHOPIFY_PRODUCT_STATUS) and publish it to the Online Store.
    Products are uploaded in batches: as soon as SHOPIFY_BATCH_SIZE (20) new products are waiting, that batch
    is created in Shopify and each product's Shopify ID is written to column A of its row. The last, smaller
    batch is uploaded at the end. Rows still without an ID from earlier runs are uploaded first.
    Duplicates are skipped: same product link or same SKU already in the tab, or SKU already in Shopify.

STEP 2  sync  (daily)
    No category browsing: every product that has a Shopify ID is opened directly by its link, its price and
    stock are read and only the changes are sent to Shopify (price, compare-at, cost, stock quantity).
"""
import json
import logging
import re
from datetime import datetime

import config
from core import control, excel
from core.excel import ORIGINAL_DESC_LABEL, SHOPIFY_ID_LABEL, STATUS_LABEL, SYNC_LABEL, URL_LABEL, product_from_row
from core.pricing import selling_price
from core.titles import proper_case
from core.shopify import ShopifyError, listing_status, money, stock_qty

log = logging.getLogger("jobs")


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------------------------------------- STEP 1
_warned_no_key = set()


def _ai_description(name, sheet, r, d, p):
    """New listings of the suppliers in AI_REWRITE_SUPPLIERS: rewrite the description with Claude once (original
    kept in its own column). Returns False when the product should wait (rewrite failed)."""
    from core import rewrite
    if not rewrite.wanted(name) or str(d.get(ORIGINAL_DESC_LABEL) or "").strip():
        return True
    if not rewrite.enabled():
        if name not in _warned_no_key:
            _warned_no_key.add(name)
            log.warning("[%s] AI description rewrite is on for %s but ANTHROPIC_API_KEY is not in .env - listed "
                        "with the supplier's description", name, name)
        return True
    try:
        new_html, text, meta = rewrite.rewrite(p)
    except rewrite.RewriteError as e:
        sheet.set(r, STATUS_LABEL, f"waiting for description rewrite ({_now()}): {e}")
        log.error("[%s]   description rewrite failed - not listed yet, tried again next run: %s (%s)", name,
                  p.title, e)
        return False
    sheet.set(r, ORIGINAL_DESC_LABEL, json.dumps({"short": p.short_description, "html": p.description,
                                                 "text": p.description_text, "meta": p.meta_description},
                                                ensure_ascii=False))
    sheet.set(r, "Description (HTML)", new_html)
    sheet.set(r, "Description (text)", text)
    sheet.set(r, "Short description", "")
    p.description, p.description_text, p.short_description = new_html, text, ""
    if meta:
        sheet.set(r, "Meta description", meta)
        p.meta_description = meta
    sheet.flush()
    log.info("[%s]   description rewritten for %s: %s", name, config.STORE_NAME, p.title)
    return True


def _priced_only(p):
    """Never list a product (or a variant) without a price (UK: a £0 price is a legal risk). Variants with no
    supplier price are left out; returns False when no variant has a price (then the product is not listed)."""
    def ok(v):
        m = money((v or {}).get("price") or p.price)
        return m is not None and float(m) > 0
    vs = list(p.variants or [])
    if not vs:
        return ok({})
    keep = [v for v in vs if ok(v)]
    if len(keep) != len(vs):
        p.variants = keep
    return bool(keep)


def upload_rows(name, sheet, shop, rows):
    """Create the products of these Excel rows in Shopify (ONE API call for the batch) and write their IDs
    to column A."""
    batch = []
    for r in rows:
        d = sheet.row(r)
        if str(d.get(SHOPIFY_ID_LABEL) or "").strip() or str(d.get(STATUS_LABEL) or "").startswith("DUPLICATE"):
            continue
        p = product_from_row(d)
        p.supplier = p.supplier or name
        n_var = len(p.variants or [])
        if not _priced_only(p):
            sheet.set(r, STATUS_LABEL, f"NO PRICE - not listed {_now()}")
            log.warning("[%s]   no price at the supplier - NOT listed: %s", name, p.title)
            continue
        if len(p.variants or []) < n_var:
            log.warning("[%s]   %d variant(s) without a price left out: %s", name, n_var - len(p.variants), p.title)
        if not _ai_description(name, sheet, r, d, p):
            continue                       # rewrite failed: waits, tried again on the next run
        batch.append((r, p))
    if not batch:
        return 0, 0
    if not shop.location_id():    # never list products without their stock (they would all show 0)
        raise ShopifyError("stock location unknown - nothing listed. Put SHOPIFY_LOCATION_ID=<number> in .env "
                           "(Shopify admin > Settings > Locations > the location's number in the address)")
    log.info("[%s] Shopify: listing a batch of %d products as %s", name, len(batch), config.SHOPIFY_PRODUCT_STATUS)
    try:
        results = shop.create_products([p for _, p in batch])
    except ShopifyError as e:
        for r, _ in batch:
            sheet.set(r, STATUS_LABEL, f"ERROR {_now()}: {e}")
        sheet.flush()
        log.error("[%s] Shopify batch failed (%s) - these %d products are retried on the next run",
                  name, e, len(batch))
        if "refused" in str(e) or "scope" in str(e).lower() or "login" in str(e).lower():
            raise   # wrong credentials / permission: no point trying more batches
        return 0, len(batch)
    ok = failed = 0
    for (r, p), (pid, note) in zip(batch, results):
        if pid:
            sheet.set(r, SHOPIFY_ID_LABEL, pid.rsplit("/", 1)[-1])
            sheet.set(r, STATUS_LABEL, f"{note} {_now()}")
            ok += 1
            if note == "listed":
                qtys = [stock_qty(v.get("in_stock"), p.availability, v.get("qty")) for v in (p.variants or [{}])]
                stock = (f"stock {qtys[0]}" if len(qtys) == 1 else f"stock {sum(qtys)} over {len(qtys)} variants") \
                    if shop.location_id() else "stock NOT set (no stock location)"
                draft = " as DRAFT (made to order - edit it, then set it Active)" if listing_status(p) == "DRAFT" else ""
                log.info("[%s]   listed%s (%s): %s", name, draft, stock, p.title)
            else:
                log.info("[%s]   %s: %s", name, note, p.title)
        else:
            sheet.set(r, STATUS_LABEL, f"{note} ({_now()})")
            failed += 1
            log.error("[%s]   not listed: %s -> %s", name, p.title, note)
    sheet.flush()
    log.info("[%s] Shopify batch done: %d listed, %d failed (failed ones are retried on the next run)",
             name, ok, failed)
    return ok, failed


def upload_waiting(name, sheet, shop):
    waiting = sheet.waiting_rows()
    if not waiting:
        return 0, 0
    log.info("[%s] %d products in Excel are not in Shopify yet - uploading them first", name, len(waiting))
    tot_ok = tot_failed = 0
    for i in range(0, len(waiting), config.SHOPIFY_BATCH_SIZE):
        ok, failed = upload_rows(name, sheet, shop, waiting[i:i + config.SHOPIFY_BATCH_SIZE])
        tot_ok, tot_failed = tot_ok + ok, tot_failed + failed
    return tot_ok, tot_failed


def run_list(name, scraper_cls, make_driver, shop, limit=None):
    """STEP 1 for one supplier. Returns the scraper (for the crawl report) and the sheet.
    limit = number of products NEW to the Shopify store: products that already exist in Shopify are linked
    (ID written to Excel) but not counted, and the run goes on until `limit` new ones are found."""
    sheet = excel.SupplierSheet(name)
    log.info("[%s] STEP 1: new products -> %s -> Shopify (%s, batches of %d)", name,
             f"database table {name}_products" if config.STORAGE == "mysql" else f"Excel tab '{name}'",
             config.SHOPIFY_PRODUCT_STATUS, config.SHOPIFY_BATCH_SIZE)
    upload_waiting(name, sheet, shop)

    run = control.Run("list", name)
    driver = make_driver(config.HEADLESS, block_images=getattr(scraper_cls, "block_images", False),
                         profile_name=name)
    scraper, pending, new, linked = None, [], 0, 0
    stopped = failed = False
    try:
        scraper = scraper_cls(driver)
        scraper.login()
        if name in config.PHOTOS_BEHIND_LOGIN:      # photo downloads need the logged-in session
            shop.set_image_cookies(driver.get_cookies())
        sheet.start()
        for p in scraper.crawl(limit=None, known_urls=sheet.known_urls):
            p.title = proper_case(p.title)
            run.add(p.title, checked=1)
            if run.stop_requested():
                log.warning("[%s] stopped from the admin panel", name)
                stopped = True
                break
            why = sheet.is_known(p)
            if why:
                log.info("[%s]   already in Excel (%s) - skipped: %s", name, why, p.title)
                continue
            parent = sheet.covered_by(p)
            if parent:
                log.info("[%s]   skipped: all its variants are already in '%s' - %s", name, parent, p.title)
                continue
            existing = shop.find_existing_many([p])[0] if limit else None
            row = sheet.add(p)             # saved to Excel now
            if existing:                   # already in the store: link it, don't count it towards --limit
                sheet.set(row, SHOPIFY_ID_LABEL, existing.rsplit("/", 1)[-1])
                sheet.set(row, STATUS_LABEL, f"already in Shopify - linked {_now()}", save=True)
                linked += 1
                log.info("[%s]   already in Shopify - linked (not counted): %s", name, p.title)
                continue
            pending.append(row)
            new += 1
            if limit:
                log.info("[%s]   new product %d of %d: %s", name, new, limit, p.title)
            for dup in sheet.mark_covered_rows(row, p):
                log.warning("[%s]   '%s' is a single-colour copy of '%s' - marked DUPLICATE in Excel; delete "
                            "its Shopify draft if it was listed", name, dup, p.title)
            if len(pending) >= config.SHOPIFY_BATCH_SIZE:
                ok, bad = upload_rows(name, sheet, shop, pending)
                run.add(listed=ok, errors=bad)
                pending = []
            if limit and new >= limit:
                log.info("[%s] %d new products found (%d already in Shopify were linked) - stopping", name,
                         new, linked)
                break
    except KeyboardInterrupt:
        log.warning("[%s] stopped by you", name)
        stopped = True
    except ShopifyError as e:
        log.error("[%s] Shopify problem - stopping this supplier: %s", name, e)
        failed = str(e)
    except Exception as e:
        log.error("[%s] failed: %s", name, e)
        failed = str(e)
    finally:
        try:
            driver.quit()
        except Exception:
            pass
        if pending:
            log.info("[%s] uploading the last %d new products to Shopify", name, len(pending))
            try:
                ok, bad = upload_rows(name, sheet, shop, pending)
                run.add(listed=ok, errors=bad)
            except (ShopifyError, KeyboardInterrupt) as e:
                log.error("[%s] last batch not uploaded (%s) - it is uploaded on the next run", name, e)
        sheet.close()
        listed = sum(1 for _, d in sheet.rows() if str(d.get(SHOPIFY_ID_LABEL) or "").strip())
        log.info("[%s] STEP 1 DONE: %d new products this run; %d of %d products in the tab are in Shopify",
                 name, new, listed, sheet.count)
        run.finish("stopped" if stopped else "failed" if failed else "finished",
                   _reason(failed) or f"{new} new products, {linked} linked; {listed} of {sheet.count} in Shopify")
        if new and config.SHOPIFY_PHOTO_CHECK_SECONDS > 0:
            # Shopify downloads the photos in the background; some downloads fail ("Media processing failed").
            # Wait a little, then re-add failed photos of the products listed today.
            today = datetime.now().strftime("%Y-%m-%d")
            ids = {str(d.get(SHOPIFY_ID_LABEL) or "").strip().rsplit("/", 1)[-1] for _, d in sheet.rows()
                   if str(d.get(STATUS_LABEL) or "").startswith(f"listed {today}")}
            ids.discard("")
            if ids:
                log.info("[%s] checking the photos of %d products listed today in %d seconds ...", name, len(ids),
                         config.SHOPIFY_PHOTO_CHECK_SECONDS)
                try:
                    import time
                    time.sleep(config.SHOPIFY_PHOTO_CHECK_SECONDS)
                    repair_media(name, sheet, shop, only_ids=ids)
                except (ShopifyError, KeyboardInterrupt) as e:
                    log.warning("[%s] photo check skipped (%s) - run: python main.py fix-photos %s", name, e, name)
    return scraper, sheet


def fix_stock(name, sheet, shop):
    """Set the stock quantity in Shopify for products THIS program listed (status 'listed ...'), from the
    numbers already in Excel (no browsing). Used when they were listed before the stock location was known."""
    if not shop.location_id():
        raise ShopifyError("no stock location - add the read_locations scope to the Shopify app or put "
                           "SHOPIFY_LOCATION_ID=<number> in .env")
    done = skipped = 0
    for r, d in sheet.rows():
        pid = str(d.get(SHOPIFY_ID_LABEL) or "").strip()
        if not pid or not str(d.get(STATUS_LABEL) or "").startswith("listed"):
            skipped += 1      # not created by this program (e.g. "already in Shopify - linked"): left alone
            continue
        p = product_from_row(d)
        if not re.search(r"\d+\s+in stock|out of stock|made to order|back\s*-?\s*order", p.availability or "", re.I) \
                and not any(v.get("in_stock") is False for v in p.variants or []):
            log.info("[%s]   no stock number in Excel (\"%s\") - left as is, the daily sync will set it: %s",
                     name, p.availability, d.get("Title"))
            skipped += 1
            continue
        gid = pid if pid.startswith("gid://") else f"gid://shopify/Product/{pid}"
        sp = shop.product_variants(gid)
        if not sp:
            log.warning("[%s]   not found in Shopify: %s", name, d.get("Title"))
            continue
        items = []
        for sv, v in _match(sp["variants"]["nodes"], p.variants or []):
            if v is None or v is SKIP:
                continue
            qty = stock_qty(v.get("in_stock"), p.availability, v.get("qty"))
            level = sv["inventoryItem"].get("inventoryLevel")
            if level is None:
                shop.activate_inventory(sv["inventoryItem"]["id"])
                cur = 0
            else:
                cur = (level.get("quantities") or [{}])[0].get("quantity")
            if cur != qty:
                items.append((sv["inventoryItem"]["id"], qty, cur))
        shop.set_quantities(items, note=f"{name}/fix-stock")
        done += 1
        log.info("[%s]   %s -> %s", name, d.get("Title"), ", ".join(str(q) for _, q, _ in items) or "already right")
    log.info("[%s] fix-stock done: %d products updated, %d left alone (not created by this program, or no stock "
             "number in Excel)",
             name, done, skipped)


# ---------------------------------------------------------------------------------------------- STEP 2
def _missing_runs(status):
    m = re.search(r"missing on supplier site \((\d+)", str(status or ""))
    return int(m.group(1)) if m else 0


SKIP = object()     # a Shopify variant that belongs to another supplier row - leave it alone


def _match(shop_variants, supplier_variants):
    """Pair Shopify variants with the supplier's variants: by SKU, else by position.
    One Shopify product can hold several supplier rows (e.g. an existing product "Bellevue Oak Bed" with the
    variants Double = BEVB46OAK and King = BEVB5OAK, which are two separate products at Birlea). A supplier row
    with ONE variant may only change the Shopify variant with ITS SKU; the other variants get SKIP (they are
    updated by their own row). Only a supplier product with several variants of its own (e.g. Flair sizes)
    marks a missing SKU as no longer offered (None -> stock 0)."""
    by_sku = {str(v.get("sku") or "").strip().lower(): v for v in supplier_variants if v.get("sku")}
    pairs = []
    for i, sv in enumerate(shop_variants):
        sku = str(sv.get("sku") or "").strip().lower()
        v = by_sku.get(sku) if sku else None
        if v is None:
            if sku and by_sku:                                   # another SKU than this supplier row has
                v = None if len(supplier_variants) > 1 else SKIP
            elif len(shop_variants) == len(supplier_variants):  # no SKUs to compare: same position
                v = supplier_variants[i]
            elif len(shop_variants) == 1 and len(supplier_variants) == 1:
                v = supplier_variants[0]
            else:
                v = SKIP
        pairs.append((sv, v))
    return pairs


def sync_product(name, shop, pid, p):
    """Compare one product with Shopify and send only the changes. Returns (price_changes, stock_changes)."""
    gid = pid if str(pid).startswith("gid://") else f"gid://shopify/Product/{pid}"
    sp = shop.product_variants(gid)
    if not sp:
        raise ShopifyError("product not found in Shopify (deleted there?)")
    updates, stock, n_price = [], [], 0
    for sv, v in _match(sp["variants"]["nodes"], p.variants or []):
        item = sv["inventoryItem"]
        if v is SKIP:
            continue
        if v is None:
            # this size/colour is no longer offered on the supplier page (sold out) -> stock 0 in Shopify
            level = item.get("inventoryLevel")
            cur = (level.get("quantities") or [{}])[0].get("quantity") if level else None
            if level is not None and cur != 0:
                stock.append((item["id"], 0, cur))
            continue
        upd = {"id": sv["id"]}
        cost = money(v.get("price") or p.price)
        if cost is not None and float(cost) > 0:
            price = selling_price(cost, p)
            if abs(float(sv["price"] or 0) - float(price)) > 0.004:
                upd["price"] = price
            old_cost = ((item.get("unitCost") or {}).get("amount"))
            if old_cost is None or abs(float(old_cost) - float(cost)) > 0.004:
                upd.setdefault("inventoryItem", {})["cost"] = cost
            rrp = money(v.get("compare_at_price") or (p.rrp if len(p.variants or []) <= 1 else ""))
            new_cmp = rrp if (rrp and float(rrp) > float(price)) else None
            old_cmp = sv.get("compareAtPrice")
            if (new_cmp or None) != (money(old_cmp) if old_cmp else None):
                upd["compareAtPrice"] = new_cmp
        if not item.get("tracked"):
            upd.setdefault("inventoryItem", {})["tracked"] = True
        if len(upd) > 1:
            updates.append(upd)
            if "price" in upd or "compareAtPrice" in upd:
                n_price += 1
        qty = stock_qty(v.get("in_stock"), p.availability, v.get("qty"))
        level = item.get("inventoryLevel")
        if level is None:
            shop.activate_inventory(item["id"])
            cur = 0
        else:
            cur = (level.get("quantities") or [{}])[0].get("quantity")
        if cur != qty:
            stock.append((item["id"], qty, cur))
    shop.update_variants(gid, updates)
    shop.set_quantities(stock, note=f"{name}/{datetime.now():%Y-%m-%d}")
    # activity log for the admin panel: one line per changed variant
    by_var = {sv["id"]: sv for sv in sp["variants"]["nodes"]}
    by_item = {sv["inventoryItem"]["id"]: sv for sv in sp["variants"]["nodes"]}
    lines = {}
    for u in updates:
        if "price" in u:
            sv = by_var.get(u["id"]) or {}
            lines.setdefault(sv.get("id"), {"sv": sv})["price"] = (sv.get("price"), u["price"])
    for item_id, qty, cur in stock:
        sv = by_item.get(item_id) or {}
        lines.setdefault(sv.get("id"), {"sv": sv})["stock"] = (cur, qty)
    for ln in lines.values():
        sv = ln["sv"]
        op, np_ = ln.get("price", ("", ""))
        os_, ns = ln.get("stock", ("", ""))
        opts = " / ".join(o.get("value") for o in sv.get("selectedOptions") or []
                          if o.get("value") and o.get("value") != "Default Title")
        control.activity(name, p.title + (f" ({opts})" if opts else ""),
                         sv.get("sku"), str(pid).rsplit("/", 1)[-1], op, np_, os_, ns)
    return n_price, len(stock)


def zero_stock(name, shop, pid):
    gid = pid if str(pid).startswith("gid://") else f"gid://shopify/Product/{pid}"
    sp = shop.product_variants(gid)
    if not sp:
        return 0
    items = []
    for sv in sp["variants"]["nodes"]:
        level = sv["inventoryItem"].get("inventoryLevel")
        cur = (level.get("quantities") or [{}])[0].get("quantity") if level else None
        if level and cur != 0:
            items.append((sv["inventoryItem"]["id"], 0, cur))
    shop.set_quantities(items, note=f"{name}/missing")
    return len(items)


def _reason(failed):
    """Short, plain reason for the admin panel when a run failed."""
    if not failed or failed is True:
        return ""
    t = str(failed)
    if "login paused" in t or "next automatic try" in t:
        return "LOGIN PAUSED after a failed login - press 'Log in' on the supplier card"
    if "needs a person" in t:
        return "LOGIN NEEDED - press 'Log in' on the supplier card and solve the check"
    if "login did not complete" in t or "login form" in t:
        return "LOGIN FAILED - check the supplier login (Suppliers > Change login)"
    if "could not be read" in t:
        return "PRODUCTS COULD NOT BE READ - the supplier site blocked or changed"
    return "FAILED: " + t[:200]


def run_sync(name, scraper_cls, make_driver, shop, limit=None):
    """STEP 2 for one supplier: open every listed product by its link and update Shopify."""
    if not config.SHOPIFY_ALLOW_SYNC:
        log.error("[%s] STEP 2 (stock/price updates) is switched OFF. When you allow it, set "
                  "SHOPIFY_ALLOW_SYNC=true in .env.", name)
        return None, None
    sheet = excel.SupplierSheet(name)
    todo = [(r, d) for r, d in sheet.rows() if str(d.get(SHOPIFY_ID_LABEL) or "").strip() and d.get(URL_LABEL)]
    # oldest check first: a cycle that was stopped (or took more than a day) carries on where it stopped.
    # Products already missing on the supplier site go LAST, so they can't block the others every day.
    todo.sort(key=lambda rd: (1 if str(rd[1].get(STATUS_LABEL) or "").startswith("missing") else 0,
                              str(rd[1].get(SYNC_LABEL) or "")))
    if limit:
        todo = todo[:limit]
    if not todo:
        log.warning("[%s] STEP 2: no products with a Shopify ID in tab '%s' - run STEP 1 (list) first", name, name)
        sheet.close()
        return None, sheet
    log.info("[%s] STEP 2: checking price + stock of %d listed products (direct links, no browsing)",
             name, len(todo))
    run = control.Run("sync", name)
    driver = make_driver(config.HEADLESS, block_images=getattr(scraper_cls, "block_images", False),
                         profile_name=name)
    scraper = None
    done = changed = missing = errors = bad_in_row = 0
    stopped = failed = False
    try:
        scraper = scraper_cls(driver)
        scraper.login()
        for r, d in todo:
            url, pid = d[URL_LABEL], str(d[SHOPIFY_ID_LABEL]).strip()
            run.add(d.get("Title") or url, checked=1)
            if run.stop_requested():
                log.warning("[%s] stopped from the admin panel", name)
                stopped = True
                break
            p = scraper.read_product(url)
            if p is None:
                missing += 1
                runs = _missing_runs(d.get(STATUS_LABEL)) + 1
                if runs == 1:              # only NEWLY missing products count for the "site down?" safety stop
                    bad_in_row += 1
                sheet.set(r, SYNC_LABEL, _now())    # checked now: goes to the back of the queue
                note = f"missing on supplier site ({runs} runs) {_now()}"
                if runs >= config.MISSING_RUNS_BEFORE_ZERO:
                    try:
                        zero_stock(name, shop, pid)
                        note += " - stock set to 0"
                    except ShopifyError as e:
                        note += f" - stock NOT set to 0: {e}"
                sheet.set(r, STATUS_LABEL, note, save=True)
                log.warning("[%s]   %s: %s", name, note, url)
                if bad_in_row >= 8:
                    log.error("[%s] 8 products in a row could not be read - the site changed or the login "
                              "stopped working. Stopping this supplier; nothing else is changed.", name)
                    failed = "products could not be read"
                    break
                continue
            bad_in_row = 0
            try:
                n_price, n_stock = sync_product(name, shop, pid, p)
                done += 1
                changed += 1 if (n_price or n_stock) else 0
                run.add(changed=1 if (n_price or n_stock) else 0)
                sheet.set(r, "Price (supplier)", p.price)
                sheet.set(r, "RRP / Was", p.rrp)
                sheet.set(r, "Availability", p.availability)
                if p.variants and len(p.variants) > 1:
                    import json
                    sheet.set(r, "Variants (JSON)", json.dumps(p.variants, ensure_ascii=False))
                sheet.set(r, SYNC_LABEL, _now())
                sheet.set(r, STATUS_LABEL, f"synced {_now()}: {n_price} price, {n_stock} stock changes", save=True)
                log.info("[%s]   %s  -> %d price, %d stock changes", name, p.title, n_price, n_stock)
            except ShopifyError as e:
                errors += 1
                run.add(errors=1)
                sheet.set(r, STATUS_LABEL, f"SYNC ERROR {_now()}: {e}", save=True)
                log.error("[%s]   Shopify update failed for %s: %s", name, p.title, e)
                if "refused" in str(e):
                    break
    except KeyboardInterrupt:
        log.warning("[%s] stopped by you", name)
        stopped = True
    except Exception as e:
        log.error("[%s] failed: %s", name, e)
        failed = str(e)
    finally:
        try:
            driver.quit()
        except Exception:
            pass
        sheet.close()
        log.info("[%s] STEP 2 DONE: %d checked, %d changed in Shopify, %d missing on supplier site, %d errors",
                 name, done, changed, missing, errors)
        run.finish("stopped" if stopped else "failed" if failed else "finished",
                   _reason(failed) or f"{done} checked, {changed} changed, {missing} missing, {errors} errors")
    return scraper, sheet


def activate(name, sheet, shop):
    """Set the products THIS program listed (status "listed ...", Shopify ID in column A) to ACTIVE and publish
    them to the Online Store. Products that were already in Shopify ("linked") and made-to-order products
    (SHOPIFY_DRAFT_TAGS) are left alone."""
    ids = []
    for r, d in sheet.rows():
        pid = str(d.get(SHOPIFY_ID_LABEL) or "").strip()
        if pid and str(d.get(STATUS_LABEL) or "").startswith("listed"):
            if listing_status(product_from_row(d)) == "DRAFT":
                continue          # made-to-order products stay DRAFT until edited by hand
            ids.append(pid if pid.startswith("gid://") else f"gid://shopify/Product/{pid}")
    ids = list(dict.fromkeys(ids))
    if not ids:
        log.info("[%s] activate: no products listed by this program in the Excel tab", name)
        return
    log.info("[%s] activate: setting %d listed products to ACTIVE", name, len(ids))
    n = shop.activate(ids)
    log.info("[%s] activate done: %d products ACTIVE", name, n)


def fix_variant_images(name, sheet, shop):
    """Give each colour/size variant of the products THIS program listed its own photo in Shopify
    (the supplier's photo of that colour, e.g. Flair). Products without separate variant photos are skipped."""
    done = products = 0
    for r, d in sheet.rows():
        pid = str(d.get(SHOPIFY_ID_LABEL) or "").strip()
        if not pid or not str(d.get(STATUS_LABEL) or "").startswith("listed"):
            continue
        p = product_from_row(d)
        imgs = {(v.get("sku") or "").strip().lower(): v.get("image") for v in p.variants or []
                if (v.get("sku") or "").strip() and (v.get("image") or "").startswith("http")}
        if len(p.variants or []) < 2 or not imgs:
            continue
        gid = pid if pid.startswith("gid://") else f"gid://shopify/Product/{pid}"
        try:
            n = shop.attach_variant_images(gid, imgs)
        except ShopifyError as e:
            log.warning("[%s]   %s: %s", name, p.title, str(e)[:150])
            continue
        if n:
            products += 1
            done += n
            log.info("[%s]   %d variant photos added: %s", name, n, p.title)
    log.info("[%s] variant photos: %d variants of %d products got their photo", name, done, products)


def repair_media(name, sheet, shop, only_ids=None):
    """Re-add photos Shopify failed to download ("Media processing failed") for products THIS program listed."""
    fixed = products = waiting = 0
    for r, d in sheet.rows():
        pid = str(d.get(SHOPIFY_ID_LABEL) or "").strip()
        if not pid or not str(d.get(STATUS_LABEL) or "").startswith("listed"):
            continue
        if only_ids is not None and pid.rsplit("/", 1)[-1] not in only_ids:
            continue
        p = product_from_row(d)
        imgs = {(v.get("sku") or "").strip().lower(): v.get("image") for v in p.variants or []
                if (v.get("sku") or "").strip() and (v.get("image") or "").startswith("http")}
        if len(p.variants or []) < 2:
            imgs = {}
        gid = pid if pid.startswith("gid://") else f"gid://shopify/Product/{pid}"
        try:
            n, proc = shop.repair_media(gid, p.images or [], imgs)
        except ShopifyError as e:
            log.warning("[%s]   %s: %s", name, p.title, str(e)[:150])
            continue
        waiting += 1 if proc else 0
        if n:
            products += 1
            fixed += n
            log.info("[%s]   %d failed photos added again: %s", name, n, p.title)
    log.info("[%s] photo check: %d failed photos re-added on %d products%s", name, fixed, products,
             f" ({waiting} products still processing photos - run 'fix-photos' again later)" if waiting else "")
