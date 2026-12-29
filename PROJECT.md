# PROJECT.md – Supplier Web Scraping → Shopify (G-Gate Beds)

The full picture of this project: what it is, how it works, where it runs, the decisions taken, and a log of
every change the owner asked for. **This file is kept up to date with every new request** (see the change
log at the end). For day-to-day commands see `README.md`.

---

## 1. Goal

G-Gate Beds (Glasgow furniture and bed business, Shopify store `efurnituredirect.myshopify.com`, website
ggatebeds.co.uk) sells products of UK furniture suppliers. This program:

1. reads every product from the suppliers' trade websites (title, photos, description, specs, variants,
   trade price, stock),
2. lists the new ones in Shopify with the shop's own selling price, and
3. keeps price and stock up to date every day.

The aim is to sell UK-wide with as little manual work as possible. Later: receive Shopify orders through a
webhook for further automation.

## 2. Suppliers

| Supplier | Site | Login | How it's read | Approx. products |
|---|---|---|---|---|
| Beehive | portal.beehivefurniture.co.uk (Shopify store) | yes | portal product feed + Stock Feed API / product pages | ~920 |
| Birlea | Sana Commerce trade shop | yes | JSON in every page, menu categories | ~655 |
| Julian Bowen | GOb2b trade shop | yes | shop's own data services (`jb_product.js`) | ~875 |
| Flair | trade website | yes | category pages, own option data | – |
| GFW | public Salsify catalogue | no | JSON API | ~590 |

Code: one file per supplier in `suppliers/` (`beehive.py`, `birlea.py`, `julian_bowen.py` + `jb_product.js`,
`flair.py`, `gfw.py`). Supplier logins are only in `.env`.

## 3. The stages (full plan: `PLANNING.md`)

| Stage | Command | Schedule (UK time) | What it does |
|---|---|---|---|
| 1 – list | `main.py list all` | every **Monday 02:00** | browses supplier sites, saves new products to the database, lists them in Shopify in batches of 20 (one API call per batch), ACTIVE and published to the Online Store; then checks photos after 60 s and re-adds failed ones |
| 2 – sync | `main.py sync all` | **every day 06:00** | no browsing: opens each listed product by its link (oldest check first), reads price + stock, sends only the changes to Shopify. A cycle longer than a day carries on (the next start is skipped while one runs). Needs `SHOPIFY_ALLOW_SYNC=true` |
| 3 – orders | `main.py orders` | **every 10 minutes** | Shopify orders of the last 7 days → tables `orders` + `order_items` (new saved, changed updated); `on_new_order()` in `core/orders.py` is where later actions go |
| 4 – webhooks | service `supplier-webhook` | always | `POST https://ggatebeds.io/shopify/webhook`: Shopify signature checked, saved once in table `webhook`; registered with `main.py webhooks register` |

`--limit N` = stop after N products that are **new to Shopify** (for tests).
No duplicates: a product whose link/SKU is already known is skipped; one whose SKU is already in Shopify is
linked, not created again.

**Admin panel for the client** (r57): https://ggatebeds.io/admin, one login from `.env` (`ADMIN_USERNAME`,
`ADMIN_PASSWORD`). Dashboard (running jobs + progress, totals, last runs, schedule), Suppliers (switches for weekly
listing / daily update / AI description, start + stop buttons, supplier logins saved encrypted), Products, Price &
stock log (last 100), Orders (items + supplier). Tables `supplier_settings`, `supplier_credentials`, `job_runs`,
`activity_log`.

**Job control**: `main.py status` (running jobs, schedule, webhook service), `stop <job> [supplier]` (clean
stop like Ctrl+C, no automatic retry), `start <job> [suppliers] [--limit N]` (background, server),
`schedule --off|--on list|sync|orders`. Each kind of job has its own lock (list, sync, orders can run at the
same time, never two of one kind).

## 4. Business rules

**Price** = (X + 20% VAT + delivery charge) × 1.35, rounded **up** to …9.99 (X = supplier trade price).
The client changes VAT %, margin % and delivery charges in the admin panel's **Pricing** tab (table
`pricing_settings`, overrides `.env`); all listed products are repriced at the next daily update.
- Delivery charge: big items (sofa, bed, wardrobe, mattress, dining set …) £80; otherwise by weight
  ≤15 kg £40, ≤25 kg £50, ≤35 kg £60, ≤50 kg £70, heavier £80; no weight: medium furniture £60, small £40.
- Alternative `PRICE_MARGIN_ON=supplier_price` (margin on X only).
- Compare-at = supplier RRP when higher; cost per item = supplier price. Every variant priced separately.

**Listing**
- Status **ACTIVE**, published to the **Online Store** sales channel.
- Exception: Beehive's made-to-order range ("Choose your Colour, Choose your Fabric", tag `Made to order`,
  e.g. the Zara sofas) is listed as **DRAFT** on purpose, for manual checking (`SHOPIFY_DRAFT_TAGS`).
- Titles in Proper Case. The supplier's main photo is the first photo. Each colour/size variant gets its
  own photo where the supplier has one (Flair, Julian Bowen).
- Bed sizes renamed for every supplier: Small Single → 2'6 Small Single, Single → 3'0 Single,
  Small Double → 4'0 Small Double, Double → 4'6 Double, King → 5'0 King, Superking → 6'0 Superking
  (synonyms King Size / Super King accepted). Anything else (colours) unchanged.
- Product type = most specific supplier category; vendor = supplier (or brand); supplier metafields kept.
- **Same structure as the supplier site**: one supplier product = one Shopify product. Variants only when the
  supplier product itself has them (e.g. Flair sizes/colours); separate supplier products (e.g. Birlea 135cm and
  150cm Bellevue) are never merged into one product. An existing Shopify product that merges several supplier
  products is not linked.

**Descriptions (AI)**: new listings of the suppliers in `AI_REWRITE_SUPPLIERS` (now: Flair) are rewritten
once by Claude (Sonnet 5.5) as G-Gate Beds' own product page – supplier/trade wording removed, all facts kept,
plus an SEO meta description. Original kept in `description_original`; existing listings untouched; if the API
fails the product waits for the next run. Preview: `main.py rewrite-preview flair`.

**Stock**: exact numbers where the supplier shows them; "in stock" without a number = 5; back order = 0;
a product missing from the supplier site for 2 daily runs in a row → 0 (never deleted).

**Photos (Flair)**: Flair blocks fast bursts of photo downloads, so the program downloads them itself, one
every 1.5 s (back-off 15/30/60/90 s), and uploads them to Shopify (staged uploads). The browser doesn't load
photos for Flair.

**Photos (Julian Bowen)**: its photos sit on the trade site, which Shopify can't download from ("Image failed
to process because it could not be downloaded from the source"). The program always downloads them itself
with the logged-in browser's session (0.3 s apart) and uploads the files to Shopify. `fix-photos julian_bowen`
logs in first and repairs products listed before this change.

**Safety**
- The program only changes products it created. Nothing else in the Shopify account is touched without the
  owner's permission.
- Permanent deletes need a preview first and `--confirm`.
- A supplier whose site can't be read stops its own sync and changes nothing.

## 5. Architecture

```
main.py            commands (list, sync, activate, fix-photos, schedule, db-check …), version number
config.py          all settings, read from .env
core/
  base.py          common login / browsing for suppliers
  driver.py        Selenium Chrome: temp profile per run, small cache, cleanup, virtual screen (Xvfb)
  jobs.py          STEP 1 / STEP 2 and the repair jobs
  shopify.py       Shopify Admin GraphQL (productSet, publish, staged uploads, variant media …)
  db.py            MySQL storage, one table per supplier
  excel.py         storage factory (MySQL or the old Excel file)
  pricing.py       price formula      sizes.py  bed-size names      titles.py  Proper Case
  variants.py / variant_sources.py   reading sizes/colours/options
suppliers/         one scraper per supplier
webhook_server.py  HTTPS webhook (behind Caddy)
run_job.sh         wrapper for scheduled runs (lock, retry, logs, cleanup)
setup_vps.sh / setup_mysql.sh / setup_webhook.sh / update_vps.sh   server scripts
```

**Shopify**: Admin GraphQL API 2026-10, custom app with client ID + secret (client-credentials token kept in
`access token.txt`, refreshed automatically). Scopes: write_products, write_inventory, read_locations,
read_publications, write_publications, and (for orders) read_orders. Customer details in orders need
Shopify's "Protected customer data" access.

**Storage**: MySQL database `supplier_scraper` (user `scraper`), tables `beehive_products`,
`birlea_products`, `julian_bowen_products`, `flair_products`, `gfw_products`, plus `orders`, `order_items`
and `webhook`. Column `shopify_id` links each
row to its Shopify product. Excel is no longer used; old Excel data was **not** imported (fresh start).

## 6. Where it runs

- **Server**: Hostinger VPS KVM 2 (Ubuntu 26.04 LTS, Düsseldorf), hostname `srv2257757`, runs 24×7.
  Code in `/root/WebScraping`, cloned from GitHub `DebuMandal234/supplier-web-scraping` with a read-only
  deploy key.
- **Chrome on the server**: normal (not headless) Chrome on an invisible virtual screen
  (`VIRTUAL_DISPLAY=true`, Xvfb), because Birlea refuses headless Chrome (403).
- **Live view for logins**: when a supplier login needs a person, x11vnc shares that screen (localhost only)
  and the admin panel shows it with noVNC (`apt-get install -y x11vnc novnc`; files in `/usr/share/novnc`).
- **Webhook**: https://ggatebeds.io/webhook → "Pong" (GET/POST), service `supplier-webhook`, Caddy with
  automatic HTTPS. Domain ggatebeds.io (free first year; auto-renew should be off).
- **Database access from the PC**: MySQL Workbench, Standard TCP/IP over SSH.
- **PC** (`C:\Users\USER1\Desktop\WebScraping`): development copy. Old Windows scheduled tasks must be
  deleted once the server schedule is on.
- **Secrets**: only in `.env` on the server (and `access token.txt`). Both are in `.gitignore` and never go
  to GitHub; `git pull` never changes them.

**Updating the server** (always this way):
```
cd /root/WebScraping
git pull
# plus, only when mentioned: .venv/bin/pip install -r requirements.txt
#                            systemctl restart supplier-webhook
#                            a new line in .env
```

**No garbage**: per-run Chrome profile deleted on exit (cache max 50 MB), leftovers cleaned after 24 h,
logs kept 60 days, debug files 14 days, webhook log max 6 × 5 MB, `apt-get clean` after installs.

## 7. Current status (2026-12-13)

- Server set up: Chrome, MySQL, webhook, Shopify connection all OK.
- Schedule installed on the server (2026-12-13): list Monday 02:00, sync daily 06:00, orders every 10 min.
- Stage 3 verified: `orders --days 60` saved 19 orders (#1132–#1150) with their items. Customer details are
  missing until the app gets Shopify's "Protected customer data" access.
- Stage 4 webhooks registered (2026-12-13): ORDERS_CREATE, ORDERS_UPDATED, ORDERS_CANCELLED ->
  https://ggatebeds.io/shopify/webhook.
- Server tests with `--limit 5`: GFW OK, Birlea OK (after the virtual screen fix), Julian Bowen, Flair and
  Beehive run; Beehive Zara sofas came out as Draft as intended.

**Next** (full plan with stages 1–4 and the future order flow: `PLANNING.md`)
- Check the results of the Julian Bowen / Flair / Beehive tests; run `fix-photos julian_bowen` for the 5 Julian
  Bowen products listed without photos.
- Request "Protected customer data" access (name, email, phone, address) for the app; set
  `SHOPIFY_ALLOW_SYNC=true` in `.env`; delete the old Windows tasks on the PC.
- Future order flow (supplier check, cancel/refund or order from the supplier) – only when the owner says
  (`PLANNING.md`).

---

## 8. Change log

Newest first. Each entry: date – what was asked – what changed.

- **2026-12-29 (r78)** – Owner: make sure no product is ever listed at £0, even by mistake. Added a last safety
  check in the Shopify layer itself: before any product is created, every variant must have a price above £0,
  otherwise that product is not sent at all ("NO PRICE - not listed"); and any price update to £0 / empty is
  refused (the old price stays). This is on top of the r77 check in the listing step.

- **2026-12-29 (r77)** – Owner: some products were listed at £0 (legal risk in the UK) - delete them from the
  store and the database now, and never list a product without a price again. Listing now leaves out variants
  without a supplier price and does not list a product with no priced variant at all (status "NO PRICE - not
  listed"). New one-time command `delete-zero-price`: reads every variant in Shopify; products £0 in every
  variant are deleted with their table rows, products with only some £0 variants lose just those variants,
  never-listed rows without a price are deleted. The daily price update already never sends a £0 price.

- **2026-12-28 (r76)** – After the reset the store was empty, and the app has no read_locations permission:
  the stock location was taken from existing products, so Beehive's relisting said "stock NOT set (no stock
  location)" (products created without stock). Now the location is remembered in `data/shopify_location.txt`,
  `SHOPIFY_LOCATION_ID` in .env is recommended (11505991716), and listing STOPS with a clear error instead of
  creating products without stock.

- **2026-12-28 (r75)** – Owner: delete all Shopify products but nothing from the database tables. `reset-all`
  now keeps all product data and only clears the Shopify link (`shopify_id`, `shopify_status`; DUPLICATE rows
  keep their mark), so `upload <supplier>` relists everything from the database without scraping (Beehive
  too). `--empty-tables` gives the old behaviour (empty the tables). `upload julian_bowen` now logs in first
  for the photo downloads and uploads nothing if that login fails (no photo-less products).

- **2026-12-28 (r74)** – Owner's final decision: delete every product in the Shopify store, empty the supplier
  product tables, and list everything again from the start. New command `reset-all`: preview shows the counts;
  `reset-all --confirm` (within 24 h) refuses while a job runs, copies each table to `<table>_bak_YYYYMMDD`,
  saves `data/shopify_products_before_reset_YYYYMMDD.csv` (id, handle, title, vendor, status), deletes all
  Shopify products (3 rounds) and empties the five tables only when the store has 0 products. Orders,
  notifications, settings, logins, pricing and logs are not touched.

- **2026-12-27 (r73)** – 52 supplier rows (48 Birlea, 4 Flair, + 3 Julian Bowen earlier) were never listed:
  Shopify refused a photo link ("input.files.N.originalSource: File URL is invalid") and refuses the whole
  product then; every Monday it failed again. Owner asked whether to delete those rows - no, they are real
  products. Now: photo links are encoded (spaces etc.), and when Shopify still refuses a photo, exactly that
  photo is left out and the product is created with the others (up to 3 tries). Failed rows are retried by
  `upload <supplier>` or the next list run.

- **2026-12-27 (r72)** – After deleting 296 untracked products, 49 were left (kept because their SKU is in a
  supplier table row that has another Shopify product = duplicates). Owner chose to delete them too:
  `delete-untracked --include-sku-matches` puts them on the preview list, then `--confirm` deletes.

- **2026-12-27 (r71)** – Owner: make sure the tracking record is right before deleting. `delete-untracked`
  preview now also (1) checks the variant SKUs of every untracked product against the `sku` column and the
  variant SKUs of all supplier tables - a match is KEPT (never deleted) and reported, (2) reports database rows
  whose Shopify product no longer exists and Shopify IDs used by more than one row. CSV has an `action` column
  (delete / KEEP - reason).

- **2026-12-27 (r70)** – Owner: delete all old Shopify products that the program has no record of (in no
  supplier table) - delete, not archive; build only, don't run. New one-time command `delete-untracked`:
  without `--confirm` it lists them and saves `data/untracked_products.csv` (id, title, vendor, status, created,
  link) + the exact ID list; `delete-untracked --confirm` (within 24 h) permanently deletes only the products
  of that list that are still untracked. Stops if a supplier table can't be read or fewer than 50 tracked
  products are found. Past orders keep their lines in Shopify.

- **2026-12-27 (r69)** – Owner: the live login window (picture every second, clicks relayed) is not reliable
  for Beehive's puzzle. Added a real live view, like remote desktop: when a login needs a person, the job
  shares the server's virtual screen with x11vnc (127.0.0.1 only, random password per login) and the admin
  panel shows it with noVNC; the admin uses the server browser directly with mouse and keyboard. The noVNC
  connection goes through the admin panel's own login-protected WebSocket (`/admin/api/live/<s>/vnc`, cookie +
  same-site check); no extra port or Caddy change. Falls back to the picture view when x11vnc/noVNC are not
  installed ("Use the picture view instead" link too). Needs `apt-get install -y x11vnc novnc`; `LIVE_VIEW=false`
  turns it off. Note: it can't change Beehive's own decision - if Beehive's captcha rejects the server browser,
  Beehive's permission is still needed.

- **2026-12-25 (r68)** – New-order notifications in the admin panel: bell icon with unread count; each new order
  shows order details, customer/address and, per item, the supplier product it comes from (supplier, parent
  product link, supplier SKU / variant / price / stock). Opened = read; Remove hides it. Created from the
  orders/create webhook (seconds) and the 10-minute orders job (backup). Table `notifications`.

- **2026-12-24 (r67)** – Owner: make sure the system doesn't make too many login attempts. Login guard:
  automatic runs try a failed supplier login at most once per 20 h and pause after 3 failures in a row until a
  person presses Log in; the 20-minute retry only repeats suppliers that didn't finish OK; panel-started runs
  are never auto-retried. (Beehive's "Captcha failed": Beehive must allow the account/server, see chat.)

- **2026-12-24 (r66)** – Live login test: clicks landed exactly on the hCaptcha frame but the puzzle ignored
  browser-made click events. Clicks from the panel are now made with the server screen's real mouse pointer
  (xdotool on the virtual screen, like a remote-desktop session). Needs `apt-get install -y xdotool`.

- **2026-12-24 (r64)** – Live login window: clicks seemed to do nothing. Clicks now show a red dot where clicked,
  the window shows "N click(s) received" from the server, each click is logged ("admin panel click at x,y"), and
  the click is sent with full mouse-button state.

- **2026-12-24 (r63)** – Fix: r62 added a second `login` command next to the old test command, so main.py
  refused to start ("conflicting subparser: login") – every job failed until this fix. Old test command removed.

- **2026-12-24 (r62)** – Beehive's portal now shows an hCaptcha picture puzzle at login (seen in
  data/debug/beehive_login_failed.png), so the daily update failed since 18 Dec. Owner wants scraping only (no
  API) and two buttons per supplier: **Log in** (login only; a person solves the check if asked) and **Update
  price & stock**. Built: lasting browser session per supplier (data/profiles), live view of the server browser in
  the admin panel when a login needs a person (click/typing passed through), new `main.py login <supplier>`.
  The program never solves captchas itself.

- **2026-12-23 (r61)** – Bug: Birlea and Flair daily updates checked 0 products for days. Products that are gone
  from the supplier site were never marked as checked, so "oldest first" put the same 8 at the front every day,
  they failed, and the safety stop ("8 in a row") ended the run. Fix: missing products go to the back of the
  queue, and only newly missing products count for the safety stop. Unreadable runs now show red in the panel.

- **2026-12-23** – Beehive's daily update had failed every day since 18 Dec: "login did not complete". The admin
  Dashboard now shows a failed run in red with the reason (e.g. "LOGIN FAILED - check the supplier login").

- **2026-12-23** – Admin panel: the browser's own "ggatebeds.io says" confirm boxes replaced by the panel's own
  styled pop-ups (blue for start/save, red for stop).

- **2026-12-22** – Admin panel made simpler and colourful: less text everywhere, supplier logins never shown
  (only a "Change login" form with empty fields), coloured dashboard tiles and supplier cards.

- **2026-12-22 (r60)** – Admin panel **Pricing** tab: the client changes VAT, profit margin, delivery charges and
  weight steps (to compete on price); "Try it" calculator; saved in table `pricing_settings`; applied to new
  listings immediately and to all listed products at the next daily price + stock update.

- **2026-12-22** – Admin panel Products page: new column "Our store" with the link
  https://admin.shopify.com/store/efurnituredirect/products/<Shopify ID> (store name: `SHOPIFY_ADMIN_STORE`).

- **2026-12-22** – Admin panel supplier login form: username and password fields start empty; both must be
  filled to save.

- **2026-12-22 (r59)** – Admin panel: on/off switch for each scheduled job (weekly listing, daily price + stock,
  orders) on the Dashboard.

- **2026-12-22 (r58)** – Fix: `db-check` failed on MySQL creating the new tables (index definition "KEY KEY").

- **2026-12-22 (r57)** – Admin web panel for the client (non-technical): see products per supplier with IDs and
  links, orders, what is processing now, last 100 price/stock updates; stop/start per supplier; AI description
  on/off per supplier; change supplier logins. One user, login from `.env`. New tables supplier_settings,
  supplier_credentials, job_runs, activity_log; jobs report progress and honour the switches; needs the
  `cryptography` package (requirements.txt).

- **2026-12-22** – Test endpoint for the AI rewrite (for Postman): `POST https://ggatebeds.io/ai/rewrite-test`,
  protected by header `x-api-key` (= the `ANTHROPIC_API_KEY` in `.env`, no extra token), max 30 calls/hour,
  nothing saved.

- **2026-12-21 (r55)** – Flair descriptions confused customers (written as the supplier's site). Claude API
  rewrite for NEW listings only, Flair only, other suppliers addable via `AI_REWRITE_SUPPLIERS`; model Sonnet 5.5;
  original kept in new column `description_original` (added to existing tables automatically);
  `rewrite-preview` command. Needs `ANTHROPIC_API_KEY` in `.env`.

- **2026-12-14 (r54)** – Owner: keep products exactly as on the supplier site, never merge separate supplier
  products (same SKU family) into variants of one product - for every supplier. Linking to an existing Shopify
  product now only happens when that product has no more variants than the supplier product; otherwise the
  supplier product is listed as its own product.

- **2026-12-14 (r53)** – Owner found "Bellevue Oak Bed" (an existing Shopify product, ID 15842392932732, with
  variants Double = BEVB46OAK and King = BEVB5OAK) showing the same price and stock for both sizes. Cause: the
  two Birlea products were linked to that one Shopify product by SKU, and the daily sync gave each row's price
  and stock to ALL variants (the last row won: £569.99, 20+20 stock). Fix: a supplier row with one variant now
  only changes the Shopify variant with its own SKU; the next sync corrects the prices/stock.

- **2026-12-12 (r52)** – Built PLANNING.md stages 1–4 (not the future order flow): Stage 1 moved to Monday;
  Stage 2 checks the oldest first and a long cycle carries on; Stage 3 `orders` every 10 minutes into tables
  `orders` + `order_items` (table named `orders` because `order` is reserved in MySQL); Stage 4
  `/shopify/webhook` with signature check into table `webhook` and `webhooks list|register|delete`; commands
  `status`, `start`, `stop`, `schedule --off/--on`; separate locks per job kind; orphan browsers only closed
  when their program is gone.

- **2026-12-12** – Owner's overall plan written to `PLANNING.md` (not built yet): Stage 1 weekly on Monday,
  Stage 2 daily and continuous until a cycle is complete, Stage 3 orders of the last 7 days every 10 minutes
  into an orders table, Stage 4 Shopify webhooks saved to a `webhook` table, start/stop/status commands, and
  the future order flow (check supplier availability, cancel + refund or order from the supplier).

- **2026-12-12 (r51)** – `fix-photos` stopped with "Access denied for fileDelete (write_files)". Now, when the
  app may not delete files, the program tries the product-media removal instead, and if that is refused too it
  still adds the photos again (failed ones can be deleted by hand). New listings don't need this: Julian
  Bowen and Flair photos are uploaded as files, so they don't fail in the first place.

- **2026-12-12 (r50)** – Julian Bowen products had no photos ("could not be downloaded from the source").
  Owner suggested listing one by one with a time gap; the cause was that Shopify can't fetch photos from
  Julian Bowen's site, so instead the program now downloads Julian Bowen photos itself (logged-in session) and
  uploads them to Shopify; `fix-photos julian_bowen` repairs existing ones. Log now says "database table"
  instead of "Excel tab".

- **2026-12-12** – Asked for this `PROJECT.md` with the full project details, kept up to date with every new
  request.
- **2026-12-12** – README note: why Beehive made-to-order products (Zara sofas) are Draft.
- **2026-12-12 (r49)** – Run Chrome non-headless but hidden on the server: `VIRTUAL_DISPLAY=true` starts an
  invisible Xvfb screen; `setup_vps.sh` installs xvfb. Fixed Birlea's 403 on the server.
- **2026-12-12 (r48)** – Login waits longer for the password field (`LOGIN_FORM_WAIT`).
- **2026-12-12 (r47)** – No garbage on the server: temp Chrome profile per run, small cache, cleanup of
  leftovers, logs and debug files.
- **2026-12-12 (r46)** – One MySQL table per supplier (instead of one `products` table).
- **2026-12-12 (r45)** – Webhook endpoint https://ggatebeds.io/webhook → "Pong" (Caddy + systemd).
- **2026-12-12 (r44)** – MySQL storage instead of Excel (`STORAGE=mysql`); no import of old Excel data.
- **Server deployment** – Hostinger KVM 2, GitHub deploy key, `.env` only on the server, cron schedule
  (then Sunday 02:00 list, daily 06:00 sync), `run_job.sh` with lock + retry + logs.
- **Bed-size names** – Double → 4'6 Double etc. for every supplier; colours unchanged.
- **Flair photos** – downloaded gently by the program and uploaded to Shopify; repair of failed photos
  after listing (`fix-photos`); Flair description reader updated for the site redesign.
- **Variant photos** – each colour/size variant gets its own photo (`variant-images`).
- **Listing status** – ACTIVE + Online Store (not draft); made-to-order Beehive range stays Draft;
  `activate` command; `SHOPIFY_LISTING_STATUS` replaces the old setting.
- **Pricing** – (X + VAT + delivery £40–80) × 1.35, rounded up to …9.99.
- **Titles / photos** – Proper Case titles, main photo first.
- **Tools** – `delete-drafts` (preview + `--confirm`), `fix-stock`, `shopify-check`, `db-check`.
- **Start** – scrapers for Beehive, Birlea, Julian Bowen, Flair, GFW; STEP 1 weekly list, STEP 2 daily sync.
