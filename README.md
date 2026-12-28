# Supplier scraper → Excel → Shopify

Logs in to each supplier site (Beehive, Birlea, Julian Bowen, Flair; GFW needs no login), saves every product to
`Supplier Data.xlsx` (one tab per supplier, saved the moment each product is read) and lists the products in
Shopify. Column **A** of every tab is the **Shopify product ID**.

## The two steps

| Step | Command | When | What it does |
|---|---|---|---|
| 1 – list | `python main.py list all` | now, then **every Monday** | browses the supplier sites, saves **new** products to Excel and creates them in Shopify as **ACTIVE** and publishes them to the **Online Store**, in batches of 20 – **one API call per batch** (plus one quick duplicate check). The last, smaller batch is uploaded at the end. The Shopify ID goes to column A. |
| 2 – sync | `python main.py sync all` | **every day** | no browsing: opens each listed product **directly by its link**, reads price + stock and sends only the changes to Shopify. Oldest check first, so a cycle that takes longer than a day carries on where it stopped. Needs `SHOPIFY_ALLOW_SYNC=true`. |
| 3 – orders | `python main.py orders` | **every 10 minutes** | Shopify orders of the last 7 days → MySQL tables `orders` + `order_items` (new ones saved, changed ones updated). Needs the `read_orders` permission. |
| 4 – webhooks | (service) | always | Shopify webhooks to https://ggatebeds.io/shopify/webhook are checked (signature) and saved in the table `webhook`. |

**No duplicates:** a product is skipped when its link or its SKU is already in the supplier's tab, and it is
linked (not created again) when its SKU is already in Shopify as the same product. **One supplier product = one
Shopify product, as on the supplier site:** an existing Shopify product that combines several supplier products
as variants (e.g. "Bellevue Oak Bed" with Double + King, two products at Birlea) is not linked - the supplier
product gets its own Shopify product. Rows that failed to upload are retried on the
next run.

## Run (VS Code → Terminal, or Command Prompt)

```
cd C:\Users\USER1\Desktop\WebScraping
.venv\Scripts\activate

python main.py shopify-check              # 1st: test the Shopify key + permissions
python main.py list flair --limit 5       # small test: 5 new Flair products -> Excel + Shopify
python main.py list flair                 # STEP 1, one supplier
python main.py list all                   # STEP 1, all five one after another
python main.py sync flair --limit 5       # small test of STEP 2
python main.py sync all                   # STEP 2, all suppliers
python main.py upload all                 # only upload Excel rows without a Shopify ID (no browsing)
python main.py fix-stock beehive         # set Shopify stock of drafts this program listed, from Excel
python main.py activate beehive          # set drafts this program listed to ACTIVE + Online Store
python main.py variant-images flair      # give each colour/size variant of listed products its own photo
python main.py fix-photos flair          # re-add photos Shopify failed to download ("Media processing failed")
python main.py delete-drafts "Julian Bowen"            # LIST draft products of that vendor (nothing deleted)
python main.py delete-drafts "Julian Bowen" --confirm  # PERMANENTLY delete them (+ their Excel rows)
python main.py delete-untracked             # ONE-TIME: list Shopify products in no supplier table -> data/untracked_products.csv
python main.py delete-untracked --confirm   # PERMANENTLY delete exactly that list (within 24 h)
python main.py reset-all                    # FULL RESET preview: counts of Shopify products + table rows
python main.py reset-all --confirm          # delete ALL Shopify products; tables keep their data (links cleared)
python main.py reset-all --confirm --empty-tables   # ... and empty the supplier tables too
python main.py schedule                   # server: list Monday 02:00, sync daily 06:00, orders every 10 min
python main.py orders                     # STAGE 3 now: new orders of the last 7 days -> orders table
python main.py webhooks register          # STAGE 4: register the Shopify order webhooks (list | delete <id>)
python main.py status                     # what is running, the schedule, the webhook service
python main.py stop sync                  # stop a running job (list | sync | orders ...), optionally: stop sync flair
python main.py start sync all             # start a job in the background (server), e.g. start list flair --limit 5
python main.py schedule --off orders      # switch a scheduled job off (--on orders switches it back on)
```
Other: `scrape <supplier>` (Excel only, no Shopify), `login <supplier>`, `probe <supplier> <url>`, `cleanup`.
Every start prints `Supplier scraper version ...` – it should say **r68**.

- **Keep the Excel file closed while it runs.** If it is open, data goes to `Supplier Data - backup.xlsx` and is
  copied into the main file on the next run.
- Stop any time with `Ctrl+C`; the products scraped so far are in Excel and the waiting batch is uploaded.
- Scheduled runs write their log to `data\logs\list.log` and `data\logs\sync.log`.

## Shopify set-up (once)

1. Shopify admin → Settings → Apps → Develop apps (or the Dev Dashboard) → create an app for your store.
2. Admin API scopes: `write_products`, `write_inventory`, `read_locations` (without it products are listed
   without stock numbers – or put `SHOPIFY_LOCATION_ID=<number>` in `.env`), and `read_publications` +
   `write_publications` (without them ACTIVE products are created but not shown in the Online Store).
3. Put the credentials in `.env` (never in the code, never on GitHub):
   ```
   SHOPIFY_STORE=yourstore.myshopify.com
   SHOPIFY_CLIENT_ID=...
   SHOPIFY_CLIENT_SECRET=shpss_...
   SHOPIFY_LISTING_STATUS=ACTIVE
   ```
   Every API call uses the token in **`access token.txt`**. When Shopify refuses it (tokens expire after ~24 h),
   a new one is requested with the client ID + secret and written into `access token.txt`.
   Changed the credentials? Empty or delete `access token.txt`.
4. `python main.py shopify-check` must say "Shopify is ready".

**Safety switches in `.env`** – what the program may change in your store:

| Setting | Default | Allows |
|---|---|---|
| (always) | – | creating new products as `SHOPIFY_LISTING_STATUS` (ACTIVE, published to `SHOPIFY_PUBLISH_CHANNELS` = Online Store) |
| `SHOPIFY_ALLOW_SYNC` | false | STEP 2: price/stock updates of the products it listed |
| `SHOPIFY_CREATE_COLLECTIONS` | false | creating one collection per supplier and adding its products |

Product type = what the product is (the most specific category of the supplier's breadcrumb, e.g. "Ottoman & Storage Beds"); the supplier name is the vendor (unless a brand is shown) and a tag. All product photos are listed (column "Image URLs", comma separated).

## Prices and stock (settings in `.env`)

**Shopify price = (X + 20% VAT + delivery charge £40–80) + 35% profit margin, rounded UP to ...9.99** (X = supplier price)
e.g. X = £100, small item: 100 + 20 = 120 → + 40 delivery = 160 → + 35% = 216 → **£219.99**.
Delivery charge by size: sofas, beds, wardrobes, mattresses, dining sets … = £80; otherwise by weight
(≤15 kg £40, ≤25 kg £50, ≤35 kg £60, ≤50 kg £70, heavier £80); no weight known: medium furniture (sideboard, chest,
desk, …) £60, small items £40. Each size/colour gets its own price from its own supplier price.
Compare-at price = the supplier's RRP when it is higher. Cost per item = the supplier price.
Beehive's made-to-order range ("Choose your Colour, Choose your Fabric" – tag `Made to order`) is always
listed as **DRAFT** for manual editing (`SHOPIFY_DRAFT_TAGS`); everything else is ACTIVE.

> **Why are some products Draft (e.g. Beehive "Zara" sofas)?** They are Beehive's made-to-order range
> (tag `Made to order`), which is listed as Draft on purpose so colours/fabrics can be checked first.
> To make one live, set its Status to Active in Shopify (`activate` skips these on purpose).
> To list this range as Active from now on, put `SHOPIFY_DRAFT_TAGS=` (empty) in `.env`.

Flair photos are downloaded by the program and uploaded to Shopify as files (`SHOPIFY_UPLOAD_IMAGES_FOR=flair`),
because Flair's server blocks fast bursts of photo downloads (Shopify downloads all photos at once and gets
"Media processing failed"). The program downloads them one at a time (`PHOTO_DOWNLOAD_PAUSE`, 1.5 s) and waits
15–90 s and retries when Flair refuses. Julian Bowen photos are always uploaded the same way (Shopify can't
download them from the trade site), using the logged-in browser's session.
Bed-size variants are shown with their size in feet for every supplier (`core/sizes.py`): Double → 4'6 Double,
King → 5'0 King, Single → 3'0 Single, Small Double → 4'0 Small Double, Superking → 6'0 Superking,
Small Single → 2'6 Small Single; any other value (colours etc.) stays as the supplier wrote it.
Titles are written in Proper Case ("Anya 150cm Integrated Storage Ottoman Bed White"). The first photo of the
product (the supplier's main photo) is the product's main photo in Shopify, and every colour/size variant gets
its own photo when the supplier has one (Flair colours, Julian Bowen finishes).

| Setting | Meaning | Default |
|---|---|---|
| `PRICE_VAT_PERCENT` | VAT added to the supplier price | 20 |
| `PROFIT_MARGIN_PERCENT` | profit margin | 35 |
| `PRICE_MARGIN_ON` | `total` = margin on (X + VAT + delivery); `supplier_price` = margin on X only | total |
| `DELIVERY_MIN` / `DELIVERY_MEDIUM` / `DELIVERY_MAX` | delivery charge small / medium (no weight) / big | 40 / 60 / 80 |
| `DELIVERY_WEIGHT_STEPS` | delivery charge by weight `kg:charge,…` | 15:40,25:50,35:60,50:70 |
| `BIG_DELIVERY_KEYWORDS` / `NOT_BIG_KEYWORDS` | words that always mean "big" / never "big" | sofa, bed, wardrobe, … / bedside, … |
| `PRICE_ROUND_TO_9_99` | round up to ...9.99 | true |
| `STOCK_IN_STOCK_QTY` | quantity used when the supplier only says "in stock" | 5 |
| `STOCK_BUFFER` | subtracted when the supplier shows a real number ("12 in stock" → 12 − buffer) | 0 |
| `MISSING_RUNS_BEFORE_ZERO` | a product missing on the supplier site this many daily runs in a row gets stock 0 | 2 |
| `SHOPIFY_BATCH_SIZE` | products per upload batch | 20 |
| `SHOPIFY_LOCATION_ID` | stock location (empty = the store's first location) | – |

Each product is listed with: supplier collection (e.g. "Flair"), vendor, product type, tags, description +
specs, images, options/variants with own SKU and price, cost per item (supplier price), compare-at (RRP),
weight, stock tracked with "stop selling when out of stock", and `supplier.*` metafields (name, SKU, source URL).

**Stock per supplier** (each size/colour gets its own number in Shopify):
- Beehive: exact stock number of every product (Stock Feed API, or the product page).
- Flair: exact number when a size/colour is running low ("Only 2 left"); otherwise in stock = `STOCK_IN_STOCK_QTY`;
  a size/colour that is sold out disappears from Flair's page and is set to 0 by the daily sync.
- Birlea: exact stock number of every product (the shop's own product data, e.g. 201).
- Julian Bowen: exact free stock of every finish/size (e.g. 35); "Back Order" = 0.
- GFW: exact "Free Stock" of every product.

**GFW** (`suppliers/gfw.py`): public Salsify customer catalogue (no login), read through its JSON API - about 590
products. Per product: SKU (product code), EAN barcode, trade price (`GFW_PRICE=standard` = Standard Price, default;
`GFW_PRICE=direct` = Direct Fulfilment Price), exact Free Stock, description + USP bullet points, every photo in full
size (main, roomset, cut-out, detail; no instruction PDFs), colour / materials / assembled dimensions / weight /
assembly / number of boxes as specs, product type = GFW's Product Type (e.g. "Ottoman Bed"), Product Group and colour
as tags. Colours and sizes are separate products (own code) at GFW.

**Julian Bowen** (`suppliers/julian_bowen.py` + `suppliers/jb_product.js`, GOb2b trade shop): the product list comes
from every menu category with the shop's own paging (about 875 products, ~3 minutes). Each product is read with
the same data services the shop's product page uses: every finish/size as a Shopify variant with its own SKU,
trade price (ex VAT), exact stock and photos (1200 x 1200), plus the description, dimensions, weight (from the
description), product type = its category (e.g. "Dining Chairs") and the category path as tags.

**Birlea** (`suppliers/birlea.py`, Sana Commerce shop): every page carries its full product data as JSON. The
scraper reads the whole product list from the menu categories (about 655 products), then for each product:
title, SKU, description, ALL photos (large size), exact stock, trade price (ex VAT), barcode (GTIN), weight
(Gross Weight), product type = its category (e.g. "Console Tables"), Range + Colour as tags, and the spec table.
Colours/sizes are separate products with their own SKU on Birlea.

**Safety:** if a supplier's site can't be read (8 products in a row fail, login broken), the daily sync stops
for that supplier and changes nothing else. A product that disappears is set to 0 only after
`MISSING_RUNS_BEFORE_ZERO` runs, never deleted.

## Variants (sizes / colours / options) – all suppliers

Read in this order, the first that works wins (`core/variant_sources.py`):
1. Shopify stores (Beehive): the product's `.js` data – real option names, SKU, price, stock per variant.
2. WooCommerce sites: the variation form, or the radio-button variation list.
3. schema.org `hasVariant` data in the page.
4. Any other site: the option dropdowns / radio buttons next to "Add to basket" are
   switched one by one (max 40 combinations) and the price, SKU and stock shown are read.
Flair: its own option data first (Size first, then Color – e.g. Margot: 2 sizes x 3 colours = 6 variants in
ONE Shopify product), then the above. Flair also has single-colour copies of such products (e.g. "Margot
Ottoman Bed Green Velvet"); they are skipped when their variants are already in the main product, or marked
DUPLICATE in Excel when they were found first (delete that draft in Shopify).

Each variant gets its own SKU, price (pricing formula), stock and photo in Shopify. When a product clearly has
options but none could be read, the page is saved as `data/debug/<supplier>_variants_missing_N.html` and the
log says so – send that file to Claude to adjust the reader.

## Supplier notes

**Beehive** (portal.beehivefurniture.co.uk, a Shopify store): after login the whole catalogue (about 920
products) is read from the portal's product feed – trade price, SKU, all images, description – no category
browsing. Stock: exact numbers from Beehive's Stock Feed API when `BEEHIVE_STOCK_TOKEN` is in `.env` (also RRP
and specs), otherwise from each product page ("14 in stock"). Dimensions come from each page (bundles list
every piece). "Special Order" sofas are made to order (4–6 weeks): one variant, tagged "Made to order".

Per-supplier rules live in `suppliers\<supplier>.py`. Flair: on each category page every product link is opened,
read and saved straight away, then the next page; filter links are ignored; prices are trade prices ex VAT.
Please check each supplier allows you to copy their images and descriptions to your store.

## If something does not work

| Problem | What to do |
|---|---|
| "Shopify is not set up" / "refused the request" | check `SHOPIFY_STORE`, `SHOPIFY_CLIENT_ID`, `SHOPIFY_CLIENT_SECRET` in `.env`; run `shopify-check` |
| "MISSING permissions" | add the listed scopes to the app in Shopify and update/reinstall it |
| a row's "Shopify status" says ERROR | it is retried on the next `list` / `upload`; send Claude the message if it repeats |
| "the website rejected the login" | supplier email/password in `.env` is wrong or locked |
| "Cannot open ... Close it in Excel" | close the Excel file and run again |


## Running on a Linux server (Hostinger VPS, Ubuntu 26.04 LTS)

The server runs 24x7; the jobs start by themselves (cron starts automatically when the server boots).
The code comes from GitHub. **`.env`, `Supplier Data.xlsx`, `access token.txt` and `data/` are never in GitHub**
(`.gitignore`), so `git pull` never touches them.

1. Give the server read access to the GitHub repo (deploy key), on the server:
   ```
   ssh-keygen -t ed25519 -C "vps" -N "" -f ~/.ssh/id_ed25519
   cat ~/.ssh/id_ed25519.pub
   ```
   GitHub → repo **supplier-web-scraping → Settings → Deploy keys → Add deploy key**: paste it, leave
   "Allow write access" OFF.
2. Get the code and set up the server (Python, Google Chrome, UK time zone, packages, scheduler):
   ```
   git clone git@github.com:DebuMandal234/supplier-web-scraping.git /root/WebScraping
   cd /root/WebScraping
   bash setup_vps.sh
   ```
3. Put `.env` on the server (`nano .env`, paste, Ctrl+O Enter Ctrl+X) and copy `Supplier Data.xlsx` into
   `/root/WebScraping` (VS Code Remote-SSH: drag the file into the folder).
4. Test, then schedule (STAGE 1 every Monday 02:00, STAGE 2 every day 06:00, STAGE 3 every 10 minutes, UK time):
   ```
   .venv/bin/python main.py shopify-check
   .venv/bin/python main.py list gfw --limit 5        # and each other supplier
   .venv/bin/python main.py schedule
   ```
5. Later updates: `bash update_vps.sh` (= git pull + new packages + shows new settings for .env).

Each scheduled run goes through `run_job.sh`: never two runs at once, one automatic retry 20 minutes later
when a run ends with errors, one log file per run in `data/logs/` (kept 60 days).
See the jobs: `crontab -l`. Latest log: `ls -t data/logs | head` then `tail -50 data/logs/<file>`.
On a server Chrome runs without a window: headless by default, or with `VIRTUAL_DISPLAY=true` in `.env` the normal
Chrome on an invisible virtual screen (Xvfb, installed by setup_vps.sh / `apt-get install -y xvfb`).

**Only one place may run the scheduled jobs.** Once the server is scheduled, delete the Windows tasks on the PC
(Task Scheduler → "Supplier scraper - …" → Delete), otherwise both would list the same products.

## MySQL instead of Excel (server)

`STORAGE=mysql` in `.env` keeps all product data in the MySQL database `supplier_scraper`, one table per supplier
(`beehive_products`, `birlea_products`, `julian_bowen_products`, `flair_products`, `gfw_products`; same columns as
the Excel tabs). The PC can keep `STORAGE=excel`.

```
bash setup_mysql.sh                              # once: install MySQL, create database + user, write .env
.venv/bin/python main.py db-check                # connection + products per supplier
.venv/bin/python main.py import-excel            # once: copy Supplier Data.xlsx into the database
.venv/bin/python main.py export-excel            # any time: database -> 'Supplier Data - export <date>.xlsx'
```
MySQL only listens on the server itself. To look at the data from the PC with MySQL Workbench:
connection method **Standard TCP/IP over SSH** – SSH host = server IP, SSH user `root` (your root password),
MySQL host `127.0.0.1`, port 3306, user `scraper`, password = `MYSQL_PASSWORD` from the server's `.env`.

## Webhook (https://ggatebeds.io/webhook)

`webhook_server.py` runs all the time as the service `supplier-webhook` (restarts after a crash or reboot);
Caddy serves it over HTTPS (free certificate, renewed automatically).
```
bash setup_webhook.sh                     # once (the domain must point to the server)
curl https://ggatebeds.io/webhook         # -> Pong   (GET or POST)
tail -f data/logs/webhook.log             # every request, with its body
systemctl restart supplier-webhook        # after 'bash update_vps.sh' changed webhook_server.py
```

## Admin panel for the client – https://ggatebeds.io/admin

One login, set in `.env`: `ADMIN_USERNAME` / `ADMIN_PASSWORD` (panel off while empty; changing the password logs
everyone out). Served by the webhook service (`webhook_server.py` + `core/admin.py` + `admin_panel.html`).
* **Dashboard**: what is running now (supplier, products checked, current product, Stop button), totals per
  supplier, last weekly listing / price update per supplier, the schedule with an on/off switch per job
  (weekly listing, daily price + stock, orders) – same as `main.py schedule --off/--on`.
* **Log in** button per supplier: logs in only. Each supplier keeps its browser session on the server
  (`data/profiles/<supplier>`, `KEEP_SESSIONS=true`), so the daily runs reuse it. If the supplier's website shows a
  captcha / check, the panel opens the server browser live, like remote desktop (x11vnc + noVNC:
  `apt-get install -y x11vnc novnc`), and the admin solves it with mouse and keyboard directly; without those
  packages it falls back to a picture every second. Afterwards the session is kept. Started from the panel a login waits up to 10 min,
  scheduled runs `HUMAN_LOGIN_WAIT` (120 s), then show "LOGIN NEEDED" in red.
* **Suppliers**: per supplier switches *Weekly new products*, *Daily price + stock*, *AI description*; buttons
  *Find new products now*, *Update prices now*, *Stop*; the supplier login (saved encrypted in the database,
  used instead of `.env`).
* **Products**: every product per supplier with SKU, supplier link, Shopify ID (link to Shopify admin), prices,
  stock, status, AI text yes/no; search + filters.
* **Price & stock log**: the last 100 changes sent to Shopify (old → new).
* **Orders**: saved orders with items and which supplier each item comes from; *Fetch new orders now*.
* **🔔 Notifications** (header): every new order -> one notification with the order, customer + address (when
  Shopify allows), and per item the supplier product it comes from (supplier, link, supplier SKU / variant /
  price / stock). Created within seconds from the `orders/create` webhook, with the 10-minute orders job as
  backup (never twice). Opening one marks it read; **Remove** hides it. Table `notifications`.
* **Pricing**: VAT %, profit margin %, margin on total / supplier price, round to …9.99, delivery charges (big,
  medium, small, weight steps), with a "Try it" calculator. Saved in the table `pricing_settings` and used
  instead of the `.env` values: new listings at once, all listed products at the next daily price update.

Tables: `supplier_settings`, `supplier_credentials`, `job_runs`, `activity_log` (newest 5000 rows kept). The
scheduled `list all` / `sync all` skip suppliers switched OFF; "Stop" ends that supplier's run after the current
product. Security: signed HttpOnly/Secure cookie (12 h), 5 wrong logins = 15 min lock, changes only by the panel
itself, passwords never logged or shown. Keys in `data/admin.key` and `data/session.key` (keep `data/`).

## Login guard – no repeated login attempts

* Every run logs in to a supplier **once**.
* Automatic (scheduled) runs: after a failed login, the supplier's login is not tried again for
  `LOGIN_RETRY_HOURS` (20); after `LOGIN_MAX_FAILS` (3) failures in a row it is paused until a person presses
  **Log in** (or starts a run) in the admin panel and it works. The supplier site is not even opened meanwhile.
* The automatic retry 20 minutes after a failed run only repeats suppliers that did not finish OK, and never
  re-tries a login that just failed. Runs started from the panel are never retried automatically.
* State: `data/login_state.json`.

## AI description rewrite (Claude API)

New listings of the suppliers in `AI_REWRITE_SUPPLIERS` (default `flair`) get their description rewritten by
Claude (`AI_REWRITE_MODEL`, default Sonnet 5.5) just before they are listed, so it reads as G-Gate Beds' own
product page: supplier / trade / wholesale wording removed, every product fact kept, plus an SEO meta description.
* Needs `ANTHROPIC_API_KEY` in `.env`. Without it products are listed with the supplier's text (a warning says so).
* Rewritten once per product; the original is kept in the column `description_original`. Products already
  listed are not changed. Daily syncs never call the API.
* API not reachable: the product waits and is tried again on the next run.
* On/off per supplier: the *AI description* switch in the admin panel (`AI_REWRITE_SUPPLIERS` is only the
  first default).
* Test without changing anything: `main.py rewrite-preview flair [--sku SKU]` prints before / after.
* Cost: about 1p per product with Sonnet 5.5.
* Test from Postman: `POST https://ggatebeds.io/ai/rewrite-test` with header `x-api-key: <the ANTHROPIC_API_KEY
  from .env>` and JSON `{"title": "...", "description": "..."}` -> rewritten HTML + meta (nothing saved, max 30
  calls an hour). After changing `.env`: `systemctl restart supplier-webhook`.

## Orders and Shopify webhooks (Stage 3 + 4)

* App permission needed: `read_orders` (dev.shopify.com → the app → Versions → add the scope → release, then
  approve in the store). `shopify-check` lists it if missing. Customer name/email/address only come with
  Shopify's "Protected customer data" access (requested in the app settings); without it orders are saved
  without customer details.
* `main.py orders` (cron every 10 minutes): orders of the last `ORDERS_DAYS` (7) days. Table `orders` = one row
  per order (number, status, total, customer, address, items JSON, full order JSON); `order_items` = one row
  per ordered item (Shopify product + variant ID, SKU, quantity, price) – the link to the supplier tables.
* `main.py webhooks register` subscribes `SHOPIFY_WEBHOOK_TOPICS` (orders/create, orders/updated,
  orders/cancelled) to `WEBHOOK_URL` (https://ggatebeds.io/shopify/webhook). Every webhook is checked with
  Shopify's signature (app client secret) and saved once in the table `webhook` (topic, time, full payload).
  After changing webhook_server.py: `systemctl restart supplier-webhook`.
* Each kind of job has its own lock: list, sync and orders can run at the same time, never two of one kind.

## No garbage on the server

* Chrome gets its own temporary folder per run (cache max 50 MB), deleted when the browser closes; leftovers of
  crashed runs (older than 24 h) are deleted at the next start. Flair photos only pass through memory.
* `run_job.sh`: logs kept 60 days, debug files 14 days, unused chromedriver versions 60 days, and browsers left
  running by a crashed run (older than 12 h) are closed.
* Webhook log: at most 6 files of 5 MB (`data/logs/webhook.log*`).
* Setup scripts remove the downloaded install packages (`apt-get clean`).
Check the disk any time: `df -h /` and `du -sh /root/WebScraping/data /tmp`.
