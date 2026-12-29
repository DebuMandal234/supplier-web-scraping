"""
Supplier sites -> Excel (one tab per supplier) -> Shopify.

STEP 1 (now, then weekly on Sunday): new products -> Excel + Shopify (ACTIVE + Online Store, batches of 20)
  python main.py list flair                    # one supplier
  python main.py list all                      # every supplier, one after another
  python main.py list flair --limit 5          # small test

STEP 2 (daily): price + stock of listed products, opened directly by their link
  python main.py sync flair
  python main.py sync all

Other
  python main.py shopify-check                 # test the Shopify credentials / permissions
  python main.py upload all                    # only upload Excel rows that have no Shopify ID yet
  python main.py schedule                      # create the Windows tasks (Sunday list + daily sync)
  python main.py login birlea                  # just test the login (opens Chrome)
  python main.py scrape birlea --limit 5       # Excel only, no Shopify
  python main.py scrape birlea                 # full run (all categories, all pages)
  python main.py scrape beehive flair          # only these suppliers
  python main.py scrape all                    # every supplier, one after another
  python main.py scrape flair --fresh          # delete flair's tab and start over
  python main.py cleanup                       # delete old/unneeded files (old JSON, debug, caches)

Output: C:\\Users\\USER1\\Desktop\\WebScraping\\Supplier Data.xlsx
Crawl report: data\\<supplier>_crawl_report.txt
"""
import argparse
import glob
import logging
import os
import shutil
import sys

import config
from core import excel
from core.driver import make_driver

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")


class _ErrorCounter(logging.Handler):
    """Counts ERROR lines, so a scheduled run can report failure (exit code 1) and be retried."""
    errors = 0

    def emit(self, record):
        if record.levelno >= logging.ERROR:
            _ErrorCounter.errors += 1


logging.getLogger().addHandler(_ErrorCounter())
logging.getLogger("urllib3").setLevel(logging.ERROR)  # hide harmless "Retrying..." noise after Ctrl+C
log = logging.getLogger("main")

VERSION = "2026-12-29 r77"  # printed at every start: tells you which version of the code is running


def get_scraper_class(name):
    if name == "beehive":
        from suppliers.beehive import BeehiveScraper as C
    elif name == "birlea":
        from suppliers.birlea import BirleaScraper as C
    elif name == "julian_bowen":
        from suppliers.julian_bowen import JulianBowenScraper as C
    elif name == "flair":
        from suppliers.flair import FlairScraper as C
    elif name == "gfw":
        from suppliers.gfw import GfwScraper as C
    else:
        raise SystemExit(f"Unknown supplier '{name}'. Choose from: {', '.join(config.SUPPLIERS)}")
    return C


def suppliers_from(arg):
    """arg is a list like ["beehive", "flair"] or ["all"]."""
    arg = [arg] if isinstance(arg, str) else arg
    return config.SUPPLIERS if "all" in arg else list(dict.fromkeys(arg))


def switched_on(job, arg, retry=False):
    """'all' = the suppliers switched ON for this job in the admin panel; named suppliers always run.
    retry (the automatic second try 20 minutes later): only suppliers that did not finish OK today."""
    names = suppliers_from(arg)
    arg = [arg] if isinstance(arg, str) else arg
    from core import control
    if retry:
        done = [n for n in names if control.finished_today(job, n)]
        for n in done:
            log.info("[%s] already finished OK today - not repeated in the retry", n)
        names = [n for n in names if n not in done]
    if "all" not in arg:
        return names
    field = "list_enabled" if job == "list" else "sync_enabled"
    on = [n for n in names if control.settings(n).get(field, 1)]
    for n in names:
        if n not in on:
            log.info("[%s] %s is switched OFF in the admin panel - skipped", n,
                     "weekly listing" if job == "list" else "daily price + stock update")
    return on


def write_report(name, scraper, total):
    s = scraper.stats
    os.makedirs(config.DATA_DIR, exist_ok=True)
    lines = [
        f"Supplier: {name}",
        f"Pages visited: {s['pages']}  (listing/category pages: {s['listing_pages']})",
        f"URLs found in sitemap: {s['sitemap_urls']}",
        f"New products this run: {s['products']}   Total products in Excel tab: {total}",
        f"Failed pages: {len(s['failed'])}",
        "",
    ] + s["failed"]
    with open(os.path.join(config.DATA_DIR, f"{name}_crawl_report.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    log.info("[%s] pages=%d listing=%d sitemap=%d new=%d failed=%d total=%d", name, s["pages"],
             s["listing_pages"], s["sitemap_urls"], s["products"], len(s["failed"]), total)


def cmd_probe(args):
    """Open ONE page after login and show how the scraper reads it (for testing / fixing a supplier)."""
    log.info("Supplier scraper version %s", VERSION)
    driver = make_driver(config.HEADLESS)
    try:
        scraper = get_scraper_class(args.supplier)(driver)
        scraper.login()
        driver.get(args.url)
        scraper.pause()
        scraper.dismiss_cookies()
        is_prod = scraper.is_product_page()
        print("\nPAGE:", driver.current_url)
        print("SIGNALS:", getattr(scraper, "last_signals", {}))
        print("RECOGNISED AS PRODUCT PAGE:", is_prod)
        if is_prod:
            p = scraper.extract_product()
            for k in ("title", "brand", "sku", "price", "rrp", "category", "breadcrumbs", "availability", "weight"):
                print(f"  {k}: {getattr(p, k)}")
            print("  images:", len(p.images), "| option names:", p.option_names, "| variants:", len(p.variants))
            for v in p.variants[:3]:
                print("   variant:", v)
            print("  specs:", dict(list(p.specs.items())[:8]))
            if args.save:
                sheet = excel.SupplierSheet(args.supplier)
                sheet.start()
                sheet.add(p)
                sheet.close()
                print(f"  -> saved to tab '{args.supplier}' of {config.EXCEL_PATH}")
        scraper.dump_debug("probe")
        print("Screenshot + HTML saved in", os.path.join(config.DATA_DIR, "debug"), "(files *_probe.*)")
    except Exception as e:
        log.error("%s", e)
    finally:
        try:
            driver.quit()
        except Exception:
            pass


def cmd_scrape(args):
    log.info("Supplier scraper version %s", VERSION)
    for name in suppliers_from(args.supplier):
        try:
            sheet = excel.SupplierSheet(name, fresh=args.fresh)
        except PermissionError as e:
            log.error("%s", e)
            return
        log.info("[%s] every product is saved to tab '%s' of %s the moment it is scraped (SAVE_EVERY=%d)",
                 name, name, config.EXCEL_PATH, config.SAVE_EVERY)
        if sheet.count:
            log.info("[%s] %d products already in Excel - they will be skipped", name, sheet.count)
        driver = make_driver(config.HEADLESS)
        scraper = None
        try:
            scraper = get_scraper_class(name)(driver)
            scraper.login()
            sheet.start()  # the tab appears in Excel now, not only after the first product
            for p in scraper.crawl(limit=args.limit, known_urls=sheet.known_urls):
                why = sheet.is_known(p)
                if why:
                    log.info("[%s]   already in Excel (%s) - skipped: %s", name, why, p.title)
                    continue
                sheet.add(p)  # written + saved to Excel right now
        except KeyboardInterrupt:
            log.warning("[%s] stopped by you - %d products are in Excel (tab '%s')", name, sheet.count, name)
        except Exception as e:  # keep going with the next supplier
            log.error("[%s] failed: %s", name, e)
        finally:
            try:
                driver.quit()
            except Exception:
                pass
            sheet.close()
            if sheet.in_backup:
                log.error("[%s] DATA IS IN THE BACKUP FILE: %s  (Excel was open). Close Excel and run the "
                          "same command again - it will copy everything into the main file.", name, sheet.backup)
            elif sheet.count:
                log.info("[%s] DONE: %d products are in tab '%s' of %s", name, sheet.count, name, config.EXCEL_PATH)
            if scraper:
                write_report(name, scraper, sheet.count)


def _shop():
    from core.shopify import ShopifyClient, ShopifyError
    try:
        return ShopifyClient()
    except ShopifyError as e:
        log.error("Shopify is not set up: %s", e)
        return None


def cmd_shopify_check(args):
    from core.shopify import ShopifyError
    log.info("Supplier scraper version %s  (Shopify API %s)", VERSION, config.SHOPIFY_API_VERSION)
    shop = _shop()
    if not shop:
        return
    try:
        info, scopes, missing, loc = shop.check()
    except ShopifyError as e:
        log.error("Shopify check failed: %s", e)
        return
    log.info("Connected to %s (%s), currency %s", info["name"], info["myshopifyDomain"], info["currencyCode"])
    log.info("App permissions: %s", ", ".join(scopes))
    log.info("Stock location: %s", loc or "NOT AVAILABLE - products are listed without stock numbers "
             "(add the read_locations scope or set SHOPIFY_LOCATION_ID in .env)")
    if config.SHOPIFY_PRODUCT_STATUS == "ACTIVE" and config.SHOPIFY_PUBLISH_CHANNELS:
        pubs = shop.publications()
        log.info("Sales channels for new products: %s -> %s", ", ".join(config.SHOPIFY_PUBLISH_CHANNELS),
                 "OK" if pubs else "NOT AVAILABLE (products would get 0 channels)")
    if missing:
        log.error("MISSING permissions: %s - add them to the app in Shopify, then install/update it", ", ".join(missing))
    else:
        log.info("Shopify is ready. New products will be created as %s. Stock/price sync: %s. "
                 "Collections: %s.", config.SHOPIFY_PRODUCT_STATUS,
                 "ON" if config.SHOPIFY_ALLOW_SYNC else "OFF", "ON" if config.SHOPIFY_CREATE_COLLECTIONS else "OFF")


def cmd_list(args):
    """STEP 1: new products -> Excel -> Shopify (batches)."""
    from core import jobs
    log.info("Supplier scraper version %s - STEP 1 (list new products)", VERSION)
    shop = _shop()
    if not shop:
        return
    for name in switched_on("list", args.supplier, getattr(args, "retry", False)):
        try:
            scraper, sheet = jobs.run_list(name, get_scraper_class(name), make_driver, shop, limit=args.limit)
        except PermissionError as e:
            log.error("%s", e)
            return
        except KeyboardInterrupt:
            log.warning("stopped by you")
            return
        if scraper:
            write_report(name, scraper, sheet.count)


def _photo_login(name, shop):
    """Suppliers whose photos are behind their trade login (Julian Bowen): log in once so the program can
    download the photos. Returns False when that failed (then nothing is uploaded, to avoid photo-less products)."""
    if name not in config.PHOTOS_BEHIND_LOGIN:
        return True
    driver = make_driver(config.HEADLESS, profile_name=name)
    try:
        get_scraper_class(name)(driver).login()
        shop.set_image_cookies(driver.get_cookies())
        return True
    except Exception as e:
        log.error("[%s] login for the photo downloads failed (%s) - not uploading, so no product is listed "
                  "without photos", name, e)
        return False
    finally:
        try:
            driver.quit()
        except Exception:
            pass


def cmd_upload(args):
    """Only upload Excel rows that have no Shopify ID yet (no browsing)."""
    from core import jobs
    from core.shopify import ShopifyError
    log.info("Supplier scraper version %s - upload waiting rows", VERSION)
    shop = _shop()
    if not shop:
        return
    for name in suppliers_from(args.supplier):
        try:
            sheet = excel.SupplierSheet(name)
        except PermissionError as e:
            log.error("%s", e)
            return
        try:
            if sheet.waiting_rows() and not _photo_login(name, shop):
                continue
            ok, failed = jobs.upload_waiting(name, sheet, shop)
            log.info("[%s] upload done: %d listed, %d failed", name, ok, failed)
        except (ShopifyError, KeyboardInterrupt) as e:
            log.error("[%s] upload stopped: %s", name, e)
        finally:
            sheet.close()


def cmd_sync(args):
    """STEP 2: price + stock of listed products -> Shopify."""
    from core import jobs
    log.info("Supplier scraper version %s - STEP 2 (daily price + stock sync)", VERSION)
    if not config.SHOPIFY_ALLOW_SYNC:
        log.error("STEP 2 (stock/price updates in Shopify) is switched OFF. To allow it, set "
                  "SHOPIFY_ALLOW_SYNC=true in .env.")
        return
    shop = _shop()
    if not shop:
        return
    for name in switched_on("sync", args.supplier, getattr(args, "retry", False)):
        try:
            jobs.run_sync(name, get_scraper_class(name), make_driver, shop, limit=args.limit)
        except PermissionError as e:
            log.error("%s", e)
            return
        except KeyboardInterrupt:
            log.warning("stopped by you")
            return


def cmd_fix_stock(args):
    """Set Shopify stock for products this program already listed, from the numbers in Excel."""
    from core import jobs
    from core.shopify import ShopifyError
    log.info("Supplier scraper version %s - fix stock of listed products", VERSION)
    shop = _shop()
    if not shop:
        return
    for name in suppliers_from(args.supplier):
        try:
            sheet = excel.SupplierSheet(name)
        except PermissionError as e:
            log.error("%s", e)
            return
        try:
            jobs.fix_stock(name, sheet, shop)
        except (ShopifyError, KeyboardInterrupt) as e:
            log.error("[%s] fix-stock stopped: %s", name, e)
        finally:
            sheet.close()


def cmd_activate(args):
    """Set products this program listed (drafts) to ACTIVE and publish them to the Online Store."""
    from core import jobs
    from core.shopify import ShopifyError
    log.info("Supplier scraper version %s - activate listed products", VERSION)
    shop = _shop()
    if not shop:
        return
    for name in suppliers_from(args.supplier):
        try:
            sheet = excel.SupplierSheet(name)
        except PermissionError as e:
            log.error("%s", e)
            return
        try:
            jobs.activate(name, sheet, shop)
        except (ShopifyError, KeyboardInterrupt) as e:
            log.error("[%s] activate stopped: %s", name, e)
        finally:
            sheet.close()


def cmd_delete_drafts(args):
    """Delete DRAFT products of one vendor. Without --confirm it only LISTS what would be deleted."""
    from core.shopify import ShopifyError
    log.info("Supplier scraper version %s - delete draft products of vendor '%s'%s", VERSION, args.vendor,
             "" if args.confirm else " (preview only, nothing is deleted)")
    shop = _shop()
    if not shop:
        return
    vendor = args.vendor.replace("'", "\\'")
    try:
        found = [p for p in shop.find_products(f"status:draft AND vendor:'{vendor}'")
                 if p.get("status") == "DRAFT" and (p.get("vendor") or "").strip().lower() == args.vendor.strip().lower()]
    except ShopifyError as e:
        log.error("Could not search Shopify: %s", e)
        return
    for p in found:
        log.info("  %s  %s  (created %s)", p["id"].rsplit("/", 1)[-1], p["title"], (p.get("createdAt") or "")[:10])
    log.info("%d DRAFT products with vendor '%s'", len(found), args.vendor)
    if not found:
        return
    if not args.confirm:
        log.info("Nothing deleted. To delete these %d products PERMANENTLY (cannot be undone), run:", len(found))
        log.info('  python main.py delete-drafts "%s" --confirm', args.vendor)
        return
    deleted = shop.delete_products([p["id"] for p in found])
    log.info("DELETED %d of %d draft products from Shopify", len(deleted), len(found))
    # remove their rows from the supplier's Excel tab, so they can be listed again from scratch later
    gone = {d.rsplit("/", 1)[-1] for d in deleted}
    supplier = next((k for k, v in config.SUPPLIER_NAMES.items() if v.lower() == args.vendor.strip().lower()), None)
    if supplier and gone:
        try:
            sheet = excel.SupplierSheet(supplier)
        except PermissionError as e:
            log.error("%s  (Shopify products are deleted; their Excel rows were not removed)", e)
            return
        try:
            rows = [r for r, d in sheet.rows()
                    if str(d.get(excel.SHOPIFY_ID_LABEL) or "").strip().rsplit("/", 1)[-1] in gone]
            if rows:
                sheet.remove_rows(rows)
                log.info("[%s] removed %d rows from the Excel tab (a later 'list' run lists them again fresh)",
                         supplier, len(rows))
        finally:
            sheet.close()


def cmd_variant_images(args):
    """Attach each colour/size variant's own photo to products this program already listed."""
    from core import jobs
    from core.shopify import ShopifyError
    log.info("Supplier scraper version %s - variant photos for listed products", VERSION)
    shop = _shop()
    if not shop:
        return
    for name in suppliers_from(args.supplier):
        try:
            sheet = excel.SupplierSheet(name)
        except PermissionError as e:
            log.error("%s", e)
            return
        try:
            jobs.fix_variant_images(name, sheet, shop)
        except (ShopifyError, KeyboardInterrupt) as e:
            log.error("[%s] stopped: %s", name, e)
        finally:
            sheet.close()


def cmd_fix_photos(args):
    """Re-add photos Shopify failed to download ("Media processing failed") on products this program listed."""
    from core import jobs
    from core.shopify import ShopifyError
    log.info("Supplier scraper version %s - fix failed photos", VERSION)
    shop = _shop()
    if not shop:
        return
    for name in suppliers_from(args.supplier):
        try:
            sheet = excel.SupplierSheet(name)
        except PermissionError as e:
            log.error("%s", e)
            return
        if name in config.PHOTOS_BEHIND_LOGIN:      # log in once to get the session for the photo downloads
            driver = make_driver(config.HEADLESS)
            try:
                get_scraper_class(name)(driver).login()
                shop.set_image_cookies(driver.get_cookies())
            except Exception as e:
                log.warning("[%s] login for the photo downloads failed: %s", name, e)
            finally:
                try:
                    driver.quit()
                except Exception:
                    pass
        try:
            jobs.repair_media(name, sheet, shop)
        except (ShopifyError, KeyboardInterrupt) as e:
            log.error("[%s] stopped: %s", name, e)
        finally:
            sheet.close()


def cmd_rewrite_preview(args):
    """Rewrite one product's description with Claude and print before / after. Nothing is saved or listed."""
    import json as _json
    from core import excel, rewrite
    from core.excel import ORIGINAL_DESC_LABEL, product_from_row
    if not rewrite.enabled():
        log.error("ANTHROPIC_API_KEY is not in .env")
        return
    sheet = excel.SupplierSheet(args.supplier)
    rows = [(r, d) for r, d in sheet.rows() if not args.sku or str(d.get("SKU") or "").lower() == args.sku.lower()]
    if not rows:
        log.error("No product found%s", f" with SKU {args.sku}" if args.sku else "")
        return
    r, d = rows[-1]
    p = product_from_row(d)
    if str(d.get(ORIGINAL_DESC_LABEL) or "").strip():      # already rewritten: preview from the original
        o = _json.loads(d[ORIGINAL_DESC_LABEL])
        p.short_description, p.description, p.description_text = o.get("short", ""), o.get("html", ""), o.get("text", "")
    log.info("Product: %s  (model %s)", p.title, config.AI_REWRITE_MODEL)
    log.info("----- BEFORE -----\n%s", (p.short_description + "\n" if p.short_description else "") +
             (p.description or p.description_text))
    try:
        h, _, meta = rewrite.rewrite(p)
    except rewrite.RewriteError as e:
        log.error("Rewrite failed: %s", e)
        return
    log.info("----- AFTER -----\n%s\n----- META -----\n%s", h, meta)


def cmd_login(args):
    """Log in to the supplier site(s) only - the session is kept for the next runs. If the site asks for a
    captcha / check, a person solves it in the admin panel (Suppliers)."""
    from core import control, jobs
    for name in suppliers_from(args.supplier):
        run = control.Run("login", name)
        driver = make_driver(config.HEADLESS, profile_name=name)
        try:
            get_scraper_class(name)(driver).login()
            log.info("[%s] login OK - the session is kept for the next runs", name)
            run.finish("finished", "logged in")
        except Exception as e:
            log.error("[%s] login failed: %s", name, e)
            run.finish("failed", jobs._reason(str(e)) or str(e)[:200])
        finally:
            try:
                driver.quit()
            except Exception:
                pass


def cmd_orders(args):
    """STAGE 3: Shopify orders of the last N days -> table `orders` (new ones saved, changed ones updated)."""
    if not _need_mysql():
        return
    from core import db, orders
    from core.shopify import ShopifyError
    shop = _shop()
    if not shop:
        return
    try:
        orders.run(shop, db.database(), args.days)
    except ShopifyError as e:
        log.error("Orders could not be fetched: %s", e)


def cmd_webhooks(args):
    """STAGE 4: Shopify webhook subscriptions (they send events to WEBHOOK_URL)."""
    from core.shopify import ShopifyError
    shop = _shop()
    if not shop:
        return
    try:
        if args.action == "register":
            have = {(w["topic"], w["url"]) for w in shop.webhook_subscriptions()}
            for t in config.SHOPIFY_WEBHOOK_TOPICS:
                if (t, config.WEBHOOK_URL) in have:
                    log.info("  %-20s already registered -> %s", t, config.WEBHOOK_URL)
                    continue
                wid, err = shop.create_webhook(t, config.WEBHOOK_URL)
                if err:
                    log.error("  %-20s NOT registered: %s", t, err)
                else:
                    log.info("  %-20s registered -> %s (%s)", t, config.WEBHOOK_URL, wid.rsplit("/", 1)[-1])
        elif args.action == "delete":
            if not args.id:
                log.error("Give the ID to delete (see 'main.py webhooks list')")
                return
            log.info("Deleted webhook subscription %s", shop.delete_webhook(args.id))
            return
        subs = shop.webhook_subscriptions()
        log.info("Webhook subscriptions in the store: %d", len(subs))
        for w in subs:
            log.info("  %-12s %-20s %s", w["id"].rsplit("/", 1)[-1], w["topic"], w["url"])
    except ShopifyError as e:
        log.error("Webhooks: %s", e)


def cmd_status(args):
    """What is running now, the schedule, the webhook service."""
    import subprocess
    from core import proc
    jobs = proc.running()
    log.info("Running jobs: %s", "none" if not jobs else "")
    for j in jobs:
        log.info("  %-10s %-30s process %-7s since %s", j["cmd"], " ".join(j["suppliers"]) or "-", j["pid"],
                 j["started"])
    if os.name == "nt":
        return
    cron = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
    inside, lines = False, []
    for line in cron.splitlines():
        if "supplier scraper >>>" in line:
            inside = True
        elif "supplier scraper <<<" in line:
            inside = False
        elif inside:
            lines.append(line)
    log.info("Schedule: %s", "not installed (run 'main.py schedule')" if not lines else "")
    for line in lines:
        off = line.startswith("#OFF#")
        parts = line.replace("#OFF#", "").split()
        log.info("  %-4s %-14s %s", "OFF" if off else "ON", " ".join(parts[:5]), " ".join(parts[6:]))
    try:
        st = subprocess.run(["systemctl", "is-active", "supplier-webhook"], capture_output=True, text=True).stdout
        log.info("Webhook service: %s", st.strip() or "unknown")
    except FileNotFoundError:
        pass


def cmd_stop(args):
    from core import proc
    proc.stop(args.job, args.supplier)


def cmd_start(args):
    from core import proc
    bad = [x for x in args.supplier or [] if x not in config.SUPPLIERS + ["all"]]
    if bad:
        log.error("Unknown supplier %s - choose from: %s, all", ", ".join(bad), ", ".join(config.SUPPLIERS))
        return
    argv = [args.job] + list(args.supplier or [])
    if args.job in ("list", "sync", "upload", "fix-photos") and not args.supplier:
        log.error("Say which supplier(s), e.g.  main.py start %s flair   or   main.py start %s all", args.job, args.job)
        return
    if args.limit:
        argv += ["--limit", str(args.limit)]
    try:
        logs = proc.start(argv)
    except RuntimeError as e:
        log.error("%s", e)
        return
    log.info("Started in the background: main.py %s  (log: %s, see it with 'main.py status')", " ".join(argv),
             logs)


def _schedule_linux(args, here, logs):
    """Linux server (VPS): two cron jobs, run through run_job.sh (no overlapping runs, one retry, logs).
    cron starts by itself when the server boots, so the jobs keep running after a restart."""
    import subprocess
    job = os.path.join(here, "run_job.sh")
    os.chmod(job, 0o755)
    begin, end = "# >>> supplier scraper >>>", "# <<< supplier scraper <<<"
    old = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
    if args.off or args.on:                 # switch one scheduled job off / on (the line is kept, commented)
        from core import proc
        ok, msg = proc.set_schedule(args.on or args.off, bool(args.on))
        (log.info if ok else log.error)("Schedule: %s", msg)
        return
    lh, lm = args.list_time.split(":")
    sh, sm = args.sync_time.split(":")
    block = "\n".join([
        begin,
        f"{int(lm)} {int(lh)} * * 1 {job} list all",
        f"{int(sm)} {int(sh)} * * * {job} sync all",
        f"*/10 * * * * {job} orders",
        end])
    keep, skip = [], False
    for line in old.splitlines():
        if line.strip() == begin:
            skip = True
        elif line.strip() == end:
            skip = False
        elif not skip:
            keep.append(line)
    new = "\n".join([l for l in keep if l.strip()] + [block]) + "\n"
    r = subprocess.run(["crontab", "-"], input=new, text=True, capture_output=True)
    if r.returncode != 0:
        log.error("Could not install the cron jobs: %s", (r.stderr or r.stdout).strip())
        return
    log.info("Scheduled on this server (server time %s):", time_zone())
    log.info("  STAGE 1 list all : every Monday at %s", args.list_time)
    log.info("  STAGE 2 sync all : every day at %s (a cycle still running carries on; oldest checks first)",
             args.sync_time)
    log.info("  STAGE 3 orders   : every 10 minutes (orders of the last %d days)", config.ORDERS_DAYS)
    if config.STORAGE != "mysql":
        log.warning("  'orders' needs STORAGE=mysql - it will only log errors until then")
    log.info("Logs: %s  (one file per run). See the jobs with: crontab -l", logs)


def time_zone():
    try:
        return open("/etc/timezone").read().strip()
    except OSError:
        return os.getenv("TZ", "local")


def _need_mysql():
    if config.STORAGE != "mysql":
        log.error("This command needs STORAGE=mysql in .env (now: STORAGE=%s)", config.STORAGE)
        return False
    return True


def cmd_delete_untracked(args):
    """ONE-TIME clean-up: delete Shopify products that are in none of the supplier tables (old products this
    program doesn't know). Step 1 (no --confirm): only lists them and saves the list. Step 2 (--confirm):
    PERMANENTLY deletes exactly the products of that saved list that are still untracked."""
    import csv
    import json as _json
    import time
    from core.shopify import ShopifyError
    if not _need_mysql():
        return
    from core import db
    preview = os.path.join(config.DATA_DIR, "untracked_products.json")
    log.info("Supplier scraper version %s - delete untracked Shopify products%s", VERSION,
             "" if args.confirm else " (preview only, nothing is deleted)")

    def tracked_ids():
        """Shopify IDs and SKUs of every row of the supplier tables (+ IDs used by more than one row)."""
        d = db.database()
        ids, skus, seen, twice = set(), {}, {}, set()
        for name in config.SUPPLIERS:     # any read error stops everything (raises): never delete blind
            for sid, sku, vjson in d.execute(f"SELECT shopify_id, sku, variants_json FROM `{db.table(name)}`").fetchall():
                for part in str(sid or "").replace(",", " ").split():
                    num = part.rsplit("/", 1)[-1].strip()
                    if num.isdigit():
                        if num in seen:
                            twice.add(num)
                        seen[num] = name
                        ids.add(num)
                found = [str(sku or "")]
                try:
                    found += [str(v.get("sku") or "") for v in _json.loads(vjson or "[]") or [] if isinstance(v, dict)]
                except ValueError:
                    pass
                for k in found:
                    k = k.strip().lower()
                    if k:
                        skus.setdefault(k, (name, str(sid or "").strip()))
        return ids, skus, twice

    try:
        tracked, tracked_skus, twice = tracked_ids()
    except Exception as e:
        log.error("Could not read the supplier tables (%s) - nothing deleted", e)
        return
    if len(tracked) < 50:
        log.error("Only %d tracked products found in the database - that looks wrong, nothing deleted", len(tracked))
        return
    shop = _shop()
    if not shop:
        return

    if not args.confirm:
        try:
            allp = shop.find_products("")
        except ShopifyError as e:
            log.error("Could not read the Shopify products: %s", e)
            return
        old = [p for p in allp if p["id"].rsplit("/", 1)[-1] not in tracked]
        # 2nd check: an untracked product whose variant SKU is in a supplier table is NOT deleted (it may be
        # a product the program knows under another ID) - it is reported instead
        sku_hits, keep = {}, set()
        try:
            ids = [p["id"] for p in old]
            for k in range(0, len(ids), 25):
                d = shop.gql("query($ids: [ID!]!) { nodes(ids: $ids) { ... on Product { id "
                             "variants(first: 30) { nodes { sku } } } } }", {"ids": ids[k:k + 25]})
                for n in d.get("nodes") or []:
                    for v in ((n or {}).get("variants") or {}).get("nodes") or []:
                        hit = tracked_skus.get(str(v.get("sku") or "").strip().lower())
                        if hit:
                            sku_hits[n["id"]] = f"SKU {v['sku']} is in {hit[0]} table" + \
                                (f" (row's Shopify ID {hit[1]})" if hit[1] else " (row has no Shopify ID)")
                            keep.add(n["id"])
                            break
        except ShopifyError as e:
            log.error("Could not check the SKUs of the untracked products (%s) - nothing listed for deletion", e)
            return
        alive = {p["id"].rsplit("/", 1)[-1] for p in allp}
        stale = tracked - alive
        log.info("Checks: %d database rows point to a Shopify product that no longer exists; %d Shopify IDs are used "
                 "by more than one row; %d untracked products have a SKU that IS in a supplier table (kept, not "
                 "deleted)", len(stale), len(twice), len(keep))
        for p in old:
            if p["id"] in keep:
                log.warning("  KEPT %s  %s - %s", p["id"].rsplit("/", 1)[-1], (p.get("title") or "")[:60],
                            sku_hits[p["id"]])
        store = (config.SHOPIFY_ADMIN_STORE or config.SHOPIFY_STORE).replace("https://", "") \
            .replace(".myshopify.com", "").strip("/ ")
        csv_path = os.path.join(config.DATA_DIR, "untracked_products.csv")
        with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["product_id", "title", "vendor", "status", "created", "link", "action"])
            for p in old:
                pid = p["id"].rsplit("/", 1)[-1]
                w.writerow([pid, p.get("title"), p.get("vendor"), p.get("status"), (p.get("createdAt") or "")[:10],
                            f"https://admin.shopify.com/store/{store}/products/{pid}",
                            f"KEEP - {sku_hits[p['id']]}" if p["id"] in keep else "delete"])
        if getattr(args, "include_sku_matches", False):
            log.info("--include-sku-matches: the %d products kept because of their SKU are ALSO on the delete list",
                     len(keep))
            keep = set()
        kept_n = len(keep)
        old = [p for p in old if p["id"] not in keep]
        with open(preview, "w", encoding="utf-8") as f:
            _json.dump({"made": time.time(), "ids": [p["id"] for p in old]}, f)
        for p in old[:30]:
            log.info("  %s  %-60s %-18s %s", p["id"].rsplit("/", 1)[-1], (p.get("title") or "")[:60],
                     (p.get("vendor") or "")[:18], p.get("status"))
        if len(old) > 30:
            log.info("  ... and %d more (all in the file below)", len(old) - 30)
        log.info("Shopify products: %d in total, %d tracked in the database, %d NOT tracked (+ %d kept because "
                 "of their SKU)", len(allp), len(allp) - len(old) - kept_n, len(old), kept_n)
        log.info("Full list saved: %s", csv_path)
        if old:
            log.info("Nothing deleted. Check the list, then to delete these %d products PERMANENTLY (cannot be "
                     "undone) run within 24 hours:", len(old))
            log.info("  .venv/bin/python main.py delete-untracked --confirm")
        return

    try:
        with open(preview, encoding="utf-8") as f:
            saved = _json.load(f)
    except (OSError, ValueError):
        log.error("No preview list found - run  main.py delete-untracked  first and check the list")
        return
    if time.time() - float(saved.get("made") or 0) > 24 * 3600:
        log.error("The preview list is older than 24 hours - run  main.py delete-untracked  again and check it")
        return
    ids = [i for i in saved.get("ids") or [] if i.rsplit("/", 1)[-1] not in tracked]   # tracked meanwhile: kept
    skipped = len(saved.get("ids") or []) - len(ids)
    if skipped:
        log.info("%d products of the list are tracked now - they are kept", skipped)
    if not ids:
        log.info("Nothing to delete")
        return
    log.info("Deleting %d untracked products PERMANENTLY ...", len(ids))
    try:
        deleted = shop.delete_products(ids)
    except ShopifyError as e:
        log.error("Stopped: %s", e)
        return
    log.info("DELETED %d of %d untracked products from Shopify", len(deleted), len(ids))
    left = [i for i in ids if i not in set(deleted)]
    with open(preview, "w", encoding="utf-8") as f:     # what failed can be tried again with --confirm
        _json.dump({"made": saved.get("made"), "ids": left}, f)
    if left:
        log.info("%d could not be deleted (see the warnings above); run --confirm again to retry them", len(left))


def cmd_reset_all(args):
    """FULL RESET (owner's decision 2026-12-28): delete EVERY product in the Shopify store. The supplier tables
    KEEP all product data; only their Shopify link (shopify_id, shopify_status) is cleared, so
    `upload <supplier>` lists everything again from the database (no scraping). --empty-tables instead empties
    the tables completely. Without --confirm: only shows what would happen. With --confirm (within 24 h of the
    preview): backs up the tables, saves the Shopify product list, deletes all Shopify products, and only when
    none are left changes the tables. Orders are not touched."""
    import csv
    import json as _json
    import time
    from datetime import datetime
    from core import proc
    from core.shopify import ShopifyError
    if not _need_mysql():
        return
    from core import db
    d = db.database()
    stamp_file = os.path.join(config.DATA_DIR, "reset_all_preview.json")
    log.info("Supplier scraper version %s - FULL RESET%s", VERSION,
             "" if args.confirm else " (preview only, nothing is deleted)")
    busy = [j for j in proc.running() if j.get("pid") != os.getpid()]
    if busy:
        log.error("A job is running (%s) - stop it first (admin panel Stop, or main.py stop), nothing done",
                  ", ".join(f"{j.get('cmd')} {' '.join(j.get('suppliers') or [])}".strip() for j in busy))
        return
    shop = _shop()
    if not shop:
        return
    try:
        count = shop.gql("{ productsCount(limit: null) { count } }")["productsCount"]["count"]
    except (ShopifyError, KeyError, TypeError) as e:
        log.error("Could not read the Shopify store: %s", e)
        return
    rows = {}
    for name in config.SUPPLIERS:
        rows[name] = d.execute(f"SELECT COUNT(*) FROM `{db.table(name)}`").fetchone()[0]

    if not args.confirm:
        log.info("Shopify store: %d products - ALL would be deleted PERMANENTLY", count)
        for name in config.SUPPLIERS:
            log.info("  table %-28s %5d rows - %s (a backup copy is kept)", db.table(name), rows[name],
                     "would be EMPTIED" if args.empty_tables else "product data kept, only the Shopify link cleared")
        log.info("Not touched: orders, order items, notifications, settings, logins, pricing, logs")
        with open(stamp_file, "w", encoding="utf-8") as f:
            _json.dump({"made": time.time(), "count": count, "empty_tables": bool(args.empty_tables)}, f)
        log.info("Nothing deleted. To really do it (cannot be undone in Shopify) run within 24 hours:")
        log.info("  .venv/bin/python main.py reset-all --confirm%s", " --empty-tables" if args.empty_tables else "")
        return

    try:
        with open(stamp_file, encoding="utf-8") as f:
            saved = _json.load(f)
    except (OSError, ValueError):
        log.error("Run  main.py reset-all  (the preview) first")
        return
    if time.time() - float(saved.get("made") or 0) > 24 * 3600:
        log.error("The preview is older than 24 hours - run  main.py reset-all  again first")
        return
    if bool(saved.get("empty_tables")) != bool(args.empty_tables):
        log.error("The preview was made %s --empty-tables - run the preview again with the same options",
                  "with" if saved.get("empty_tables") else "without")
        return

    # 1. backup copy of each table (kept in MySQL as <table>_bak_YYYYMMDD); an empty table is not backed up,
    #    so running --confirm again never overwrites a good backup with an empty one
    day = datetime.now().strftime("%Y%m%d")
    for name in config.SUPPLIERS:
        t = db.table(name)
        if not rows[name]:
            continue
        bak = f"{t}_bak_{day}"
        d.execute(f"DROP TABLE IF EXISTS `{bak}`")
        d.execute(f"CREATE TABLE `{bak}` LIKE `{t}`")
        d.execute(f"INSERT INTO `{bak}` SELECT * FROM `{t}`")
        d.commit()
        log.info("Backup: %s -> %s (%d rows)", t, bak, rows[name])

    # 2. the list of every Shopify product (id, handle, title...) before deleting, for reference / redirects
    try:
        allp = shop.find_products("")
    except ShopifyError as e:
        log.error("Could not read the Shopify products: %s - nothing deleted", e)
        return
    csv_path = os.path.join(config.DATA_DIR, f"shopify_products_before_reset_{day}.csv")
    if allp:
        with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["product_id", "handle", "title", "vendor", "status", "created"])
            for p in allp:
                w.writerow([p["id"].rsplit("/", 1)[-1], p.get("handle"), p.get("title"), p.get("vendor"),
                            p.get("status"), (p.get("createdAt") or "")[:10]])
        log.info("Saved the list of %d Shopify products: %s", len(allp), csv_path)

    # 3. delete every Shopify product (3 rounds, in case some fail)
    left = allp
    for rnd in range(3):
        if not left:
            break
        log.info("Deleting %d Shopify products PERMANENTLY (round %d) ...", len(left), rnd + 1)
        try:
            done = shop.delete_products([p["id"] for p in left])
        except ShopifyError as e:
            log.error("Stopped: %s", e)
            break
        log.info("  deleted %d", len(done))
        try:
            left = shop.find_products("")
        except ShopifyError as e:
            log.error("Could not re-check the store: %s", e)
            break
    try:
        remaining = shop.gql("{ productsCount(limit: null) { count } }")["productsCount"]["count"]
    except (ShopifyError, KeyError, TypeError):
        remaining = len(left or [])
    if remaining:
        log.error("%d products are still in Shopify - the tables were NOT emptied. Run  main.py reset-all "
                  "--confirm  again (within 24 h of the preview).", remaining)
        return

    # 4. the supplier tables
    for name in config.SUPPLIERS:
        t = db.table(name)
        if args.empty_tables:
            d.execute(f"DELETE FROM `{t}`")
            log.info("Emptied table %s", t)
        else:            # keep the data; DUPLICATE rows keep their mark so they are still never listed
            d.execute(f"UPDATE `{t}` SET shopify_id='', shopify_status='' WHERE shopify_status NOT LIKE 'DUPLICATE%%'")
            d.execute(f"UPDATE `{t}` SET shopify_id='' WHERE shopify_status LIKE 'DUPLICATE%%'")
            log.info("Table %s: Shopify links cleared, product data kept", t)
        d.commit()
    try:
        os.remove(stamp_file)
    except OSError:
        pass
    if args.empty_tables:
        log.info("FULL RESET DONE: Shopify store has 0 products, all supplier tables are empty "
                 "(backups: <table>_bak_%s). Orders were not touched.", day)
        log.info("Next: list again with  main.py list <supplier>  or the admin panel's 'Find new' buttons.")
    else:
        log.info("RESET DONE: Shopify store has 0 products; the supplier tables still have all products "
                 "(backups: <table>_bak_%s). Orders were not touched.", day)
        log.info("Next: list them again from the database with  main.py upload <supplier>  (no scraping).")


def cmd_delete_zero_price(args):
    """ONE-TIME clean-up of £0 prices (owner, 2026-12-29): reads every variant in Shopify; a product whose
    variants are ALL £0 is deleted (and its supplier table rows), a product with only SOME £0 variants loses
    just those variants. Supplier table rows with no price that were never listed are deleted too.
    Without --confirm: only shows the list."""
    import json as _json
    from core import db
    from core.shopify import ShopifyError, money
    if not _need_mysql():
        return
    shop = _shop()
    if not shop:
        return
    log.info("Supplier scraper version %s - products with a £0 price%s", VERSION,
             "" if args.confirm else " (preview only, nothing is deleted)")
    zero, total = {}, {}
    cur = None
    try:
        while True:
            dd = shop.gql("query($a: String) { productVariants(first: 250, after: $a) { nodes { id sku price "
                          "product { id title status } } pageInfo { hasNextPage endCursor } } }", {"a": cur})
            pv = dd["productVariants"]
            for v in pv["nodes"]:
                pid = v["product"]["id"]
                total[pid] = total.get(pid, 0) + 1
                m = money(v.get("price"))
                if m is None or float(m) <= 0:
                    zero.setdefault(pid, {"title": v["product"]["title"], "status": v["product"]["status"],
                                          "variants": []})["variants"].append((v["id"], v.get("sku") or ""))
            if not pv["pageInfo"]["hasNextPage"]:
                break
            cur = pv["pageInfo"]["endCursor"]
    except (ShopifyError, KeyError, TypeError) as e:
        log.error("Could not read the Shopify variants: %s - nothing done", e)
        return
    whole = [pid for pid, z in zero.items() if len(z["variants"]) >= total.get(pid, 0)]
    part = [pid for pid in zero if pid not in whole]
    d = db.database()
    never = []      # supplier table rows without a Shopify product and without any price
    for name in config.SUPPLIERS:
        t = db.table(name)
        for rid, price, vjson in d.execute(f"SELECT id, price, variants_json FROM `{t}` WHERE shopify_id=''").fetchall():
            prices = [price]
            try:
                prices += [v.get("price") for v in _json.loads(vjson or "[]") or [] if isinstance(v, dict)]
            except ValueError:
                pass
            if not any(float(money(x) or 0) > 0 for x in prices):
                never.append((t, rid))
    import csv
    csv_path = os.path.join(config.DATA_DIR, "zero_price_products.csv")
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["product_id", "title", "status", "action", "zero_price_skus"])
        for pid in whole + part:
            w.writerow([pid.rsplit("/", 1)[-1], zero[pid]["title"], zero[pid]["status"],
                        "delete product" if pid in whole else f"remove {len(zero[pid]['variants'])} variant(s)",
                        " ".join(sk for _, sk in zero[pid]["variants"])])
    log.info("Full list saved: %s", csv_path)
    for pid in whole[:40]:
        log.info("  DELETE product %s  %-60s %s", pid.rsplit("/", 1)[-1], zero[pid]["title"][:60], zero[pid]["status"])
    if len(whole) > 40:
        log.info("  ... and %d more products", len(whole) - 40)
    for pid in part[:40]:
        log.info("  remove %d £0 variant(s) of %s  %s", len(zero[pid]["variants"]), pid.rsplit("/", 1)[-1],
                 zero[pid]["title"][:60])
    log.info("Shopify: %d products are £0 in every variant (deleted with their table rows), %d products have "
             "some £0 variants (only those variants removed). Tables: %d never-listed rows without a price.",
             len(whole), len(part), len(never))
    if not args.confirm:
        log.info("Nothing changed. To do it run:  .venv/bin/python main.py delete-zero-price --confirm")
        return
    try:
        done = shop.delete_products(whole) if whole else []
    except ShopifyError as e:
        log.error("Stopped: %s", e)
        return
    log.info("Deleted %d of %d £0 products from Shopify", len(done), len(whole))
    gone = {x.rsplit("/", 1)[-1] for x in done}
    for name in config.SUPPLIERS:
        t = db.table(name)
        for num in gone:
            d.execute(f"DELETE FROM `{t}` WHERE shopify_id=%s", (num,))
        d.commit()
    for t, rid in never:
        d.execute(f"DELETE FROM `{t}` WHERE id=%s", (rid,))
    d.commit()
    log.info("Deleted the table rows of those products + %d never-listed rows without a price", len(never))
    fixed = 0
    for pid in part:
        try:
            r = shop.gql("mutation($p: ID!, $v: [ID!]!) { productVariantsBulkDelete(productId: $p, variantsIds: $v) "
                         "{ userErrors { field message } } }", {"p": pid, "v": [v for v, _ in zero[pid]["variants"]]})
            errs = r["productVariantsBulkDelete"]["userErrors"]
            if errs:
                log.warning("  %s: %s", zero[pid]["title"][:60], errs[0].get("message"))
            else:
                fixed += 1
        except (ShopifyError, KeyError, TypeError) as e:
            log.warning("  %s: %s", zero[pid]["title"][:60], e)
    log.info("Removed the £0 variants of %d of %d products", fixed, len(part))
    log.info("Done. From now on products / variants without a price are never listed.")


def cmd_db_check(args):
    """Test the MySQL connection and show how many products each supplier has in the database."""
    if not _need_mysql():
        return
    from core import db
    d = db.database()
    log.info("Connected to MySQL database '%s' on %s", config.MYSQL_DATABASE, config.MYSQL_HOST)
    for name in config.SUPPLIERS:
        n = d.execute(f"SELECT COUNT(*), SUM(shopify_id<>'') FROM `{db.table(name)}`").fetchone()
        log.info("  %-24s %5d products, %5d in Shopify", db.table(name), n[0] or 0, int(n[1] or 0))
    for t in ("orders", "order_items", "webhook"):
        log.info("  %-24s %5d rows", t, d.execute(f"SELECT COUNT(*) FROM `{t}`").fetchone()[0] or 0)


def cmd_import_excel(args):
    """Copy all supplier tabs of the Excel file into the MySQL database (one time, when moving to MySQL)."""
    if not _need_mysql():
        return
    from core import db
    path = args.file or config.EXCEL_PATH
    if not os.path.exists(path):
        log.error("Excel file not found: %s", path)
        return
    done = db.import_excel(path, replace=args.replace)
    log.info("Import done: %s", ", ".join(f"{k} {v}" for k, v in done.items()) or "nothing imported")


def cmd_export_excel(args):
    """Write the database into an Excel file (to open on a PC)."""
    if not _need_mysql():
        return
    from datetime import datetime
    from core import db
    path = args.file or os.path.join(config.BASE_DIR, f"Supplier Data - export {datetime.now():%Y-%m-%d}.xlsx")
    db.export_excel(path)
    log.info("Excel file written: %s", path)


def cmd_schedule(args):
    """Create (or replace) the scheduled runs: Windows Task Scheduler on a PC, cron on a Linux server."""
    import subprocess
    here = os.path.dirname(os.path.abspath(__file__))
    if os.name != "nt":
        logs = os.path.join(config.DATA_DIR, "logs")
        os.makedirs(logs, exist_ok=True)
        return _schedule_linux(args, here, logs)
    py = os.path.join(here, ".venv", "Scripts", "python.exe")
    if not os.path.exists(py):
        py = sys.executable
    main_py = os.path.join(here, "main.py")
    logs = os.path.join(config.DATA_DIR, "logs")
    os.makedirs(logs, exist_ok=True)
    tasks = [
        ("Supplier scraper - STEP 1 weekly list", f'cmd /c ""{py}" "{main_py}" list all >> "{logs}\\list.log" 2>&1"',
         ["/sc", "weekly", "/d", "MON", "/st", args.list_time]),
        ("Supplier scraper - STEP 2 daily sync", f'cmd /c ""{py}" "{main_py}" sync all >> "{logs}\\sync.log" 2>&1"',
         ["/sc", "daily", "/st", args.sync_time]),
    ]
    for name, cmd, when in tasks:
        full = ["schtasks", "/create", "/f", "/tn", name, "/tr", cmd] + when
        try:
            r = subprocess.run(full, capture_output=True, text=True)
            if r.returncode == 0:
                log.info("Scheduled: %s (%s)", name, " ".join(when[1:]))
            else:
                log.error("Could not create '%s': %s", name, (r.stderr or r.stdout).strip())
        except FileNotFoundError:
            log.error("schtasks not found - this command works on Windows only")
            return
    log.info("Logs of scheduled runs go to %s. Change or delete the tasks in Windows Task Scheduler.", logs)


def cmd_cleanup(args):
    """Delete files the program no longer needs: old JSON data, debug screenshots, test files, caches."""
    here = os.path.dirname(os.path.abspath(__file__))
    data = os.path.join(here, config.DATA_DIR)
    targets = (glob.glob(os.path.join(data, "*.json")) + [os.path.join(data, "shopify_payloads"),
               os.path.join(data, "debug"), os.path.join(here, "test_flair.bat")]
               + glob.glob(os.path.join(here, "**", "__pycache__"), recursive=True))
    removed = 0
    for t in targets:
        if ".venv" in t or not os.path.exists(t):
            continue
        try:
            shutil.rmtree(t) if os.path.isdir(t) else os.remove(t)
            removed += 1
            log.info("deleted %s", os.path.relpath(t, here))
        except OSError as e:
            log.warning("could not delete %s (%s)", t, e)
    log.info("cleanup done: %d items deleted. Your Excel file, code and .env were not touched.", removed)


def main():
    ap = argparse.ArgumentParser(description="Supplier scraper -> Excel -> Shopify")
    sub = ap.add_subparsers(dest="cmd", required=True)
    choices = config.SUPPLIERS + ["all"]

    s = sub.add_parser("probe", help="test ONE page: how is it read? (add --save to put it in Excel)")
    s.add_argument("supplier", choices=config.SUPPLIERS)
    s.add_argument("url")
    s.add_argument("--save", action="store_true")
    s.set_defaults(fn=cmd_probe)

    s = sub.add_parser("scrape", help="log in and scrape products into the Excel file")
    s.add_argument("supplier", nargs="+", choices=choices, help="one or more suppliers, or: all")
    s.add_argument("--limit", type=int, default=None, help="stop after N new products (for testing)")
    s.add_argument("--fresh", action="store_true", help="delete this supplier's Excel tab and start over")
    s.set_defaults(fn=cmd_scrape)

    s = sub.add_parser("list", help="STEP 1: new products -> Excel -> Shopify (ACTIVE + Online Store, batches of 20)")
    s.add_argument("supplier", nargs="+", choices=choices, help="one or more suppliers, or: all")
    s.add_argument("--limit", type=int, default=None, help="stop after N new products (for testing)")
    s.add_argument("--retry", action="store_true", help=argparse.SUPPRESS)
    s.set_defaults(fn=cmd_list)

    s = sub.add_parser("sync", help="STEP 2: price + stock of listed products -> Shopify")
    s.add_argument("supplier", nargs="+", choices=choices, help="one or more suppliers, or: all")
    s.add_argument("--limit", type=int, default=None, help="only the first N products (for testing)")
    s.add_argument("--retry", action="store_true", help=argparse.SUPPRESS)
    s.set_defaults(fn=cmd_sync)

    s = sub.add_parser("upload", help="upload Excel rows that have no Shopify ID yet (no browsing)")
    s.add_argument("supplier", nargs="+", choices=choices, help="one or more suppliers, or: all")
    s.set_defaults(fn=cmd_upload)

    s = sub.add_parser("fix-stock", help="set Shopify stock of products this program listed (from Excel)")
    s.add_argument("supplier", nargs="+", choices=choices, help="one or more suppliers, or: all")
    s.set_defaults(fn=cmd_fix_stock)

    s = sub.add_parser("delete-drafts", help="delete DRAFT products of one vendor (preview first; --confirm deletes)")
    s.add_argument("vendor", help='vendor name as in Shopify, e.g. "Julian Bowen"')
    s.add_argument("--confirm", action="store_true", help="really delete (permanent)")
    s.set_defaults(fn=cmd_delete_drafts)

    s = sub.add_parser("delete-untracked", help="ONE-TIME: delete Shopify products that are in no supplier table "
                                                 "(preview first; --confirm deletes permanently)")
    s.add_argument("--confirm", action="store_true", help="really delete the products of the preview list (permanent)")
    s.add_argument("--include-sku-matches", action="store_true",
                   help="preview: also put products whose SKU is in a supplier table (duplicates) on the delete list")
    s.set_defaults(fn=cmd_delete_untracked)

    s = sub.add_parser("reset-all", help="FULL RESET: delete ALL Shopify products, keep the table data (Shopify "
                                          "links cleared) - preview first; --confirm does it")
    s.add_argument("--confirm", action="store_true", help="really do it (permanent in Shopify)")
    s.add_argument("--empty-tables", action="store_true", help="also empty the supplier tables completely")
    s.set_defaults(fn=cmd_reset_all)

    s = sub.add_parser("delete-zero-price", help="ONE-TIME: delete £0 products from Shopify + the tables, remove "
                                                  "£0 variants (preview first; --confirm does it)")
    s.add_argument("--confirm", action="store_true", help="really delete (permanent)")
    s.set_defaults(fn=cmd_delete_zero_price)

    s = sub.add_parser("fix-photos", help="re-add photos Shopify failed to download on listed products")
    s.add_argument("supplier", nargs="+", choices=choices, help="one or more suppliers, or: all")
    s.set_defaults(fn=cmd_fix_photos)

    s = sub.add_parser("variant-images", help="give each colour/size variant of listed products its own photo")
    s.add_argument("supplier", nargs="+", choices=choices, help="one or more suppliers, or: all")
    s.set_defaults(fn=cmd_variant_images)

    s = sub.add_parser("activate", help="set products this program listed (drafts) to ACTIVE + Online Store")
    s.add_argument("supplier", nargs="+", choices=choices, help="one or more suppliers, or: all")
    s.set_defaults(fn=cmd_activate)

    s = sub.add_parser("shopify-check", help="test the Shopify connection and permissions")
    s.set_defaults(fn=cmd_shopify_check)

    s = sub.add_parser("schedule", help="schedule: list every Monday, sync every day, orders every 10 min (cron)")
    s.add_argument("--list-time", default="02:00", help="Monday start time for STAGE 1 (default 02:00)")
    s.add_argument("--sync-time", default="06:00", help="daily start time for STAGE 2 (default 06:00)")
    s.add_argument("--off", choices=["list", "sync", "orders"], help="switch one scheduled job off")
    s.add_argument("--on", choices=["list", "sync", "orders"], help="switch one scheduled job on again")
    s.set_defaults(fn=cmd_schedule)

    s = sub.add_parser("db-check", help="MySQL: test the connection and show products per supplier")
    s.set_defaults(fn=cmd_db_check)

    s = sub.add_parser("import-excel", help="MySQL: copy the Excel file's supplier tabs into the database")
    s.add_argument("file", nargs="?", help="Excel file (default: Supplier Data.xlsx)")
    s.add_argument("--replace", action="store_true", help="overwrite suppliers that are already in the database")
    s.set_defaults(fn=cmd_import_excel)

    s = sub.add_parser("export-excel", help="MySQL: write the database into an Excel file")
    s.add_argument("file", nargs="?", help="output file (default: 'Supplier Data - export <date>.xlsx')")
    s.set_defaults(fn=cmd_export_excel)

    s = sub.add_parser("login", help="log in to supplier site(s) only; the session is kept for the next runs")
    s.add_argument("supplier", nargs="+", choices=choices)
    s.set_defaults(fn=cmd_login)

    s = sub.add_parser("rewrite-preview", help="show the AI-rewritten description of one product (changes nothing)")
    s.add_argument("supplier", choices=config.SUPPLIERS)
    s.add_argument("--sku", default="", help="product SKU (default: the newest product of that supplier)")
    s.set_defaults(fn=cmd_rewrite_preview)

    s = sub.add_parser("orders", help="STAGE 3: save new Shopify orders (last 7 days) in the orders table")
    s.add_argument("--days", type=int, default=None, help="how many days back (default ORDERS_DAYS = 7)")
    s.set_defaults(fn=cmd_orders)

    s = sub.add_parser("webhooks", help="STAGE 4: Shopify webhooks: list | register | delete <id>")
    s.add_argument("action", choices=["list", "register", "delete"])
    s.add_argument("id", nargs="?", help="webhook subscription ID (for delete)")
    s.set_defaults(fn=cmd_webhooks)

    s = sub.add_parser("status", help="what is running now, the schedule and the webhook service")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("stop", help="stop a running job: stop list|sync|orders|... [supplier ...]")
    s.add_argument("job", choices=["list", "sync", "orders", "upload", "fix-photos", "scrape", "variant-images",
                                   "fix-stock", "activate"])
    s.add_argument("supplier", nargs="*", help="only this supplier's run (default: every run of that job)")
    s.set_defaults(fn=cmd_stop)

    s = sub.add_parser("start", help="start a job in the background: start list flair --limit 5 | start sync all | "
                                     "start orders")
    s.add_argument("job", choices=["list", "sync", "orders", "upload", "fix-photos"])
    s.add_argument("supplier", nargs="*", default=[], help="supplier(s) or all")
    s.add_argument("--limit", type=int, default=None)
    s.set_defaults(fn=cmd_start)

    s = sub.add_parser("cleanup", help="delete old JSON / debug / test files")
    s.set_defaults(fn=cmd_cleanup)

    args = ap.parse_args()
    from core import proc
    proc.register(args.cmd, getattr(args, "supplier", None) or [])
    args.fn(args)
    return 1 if _ErrorCounter.errors else 0


if __name__ == "__main__":
    sys.exit(main())
