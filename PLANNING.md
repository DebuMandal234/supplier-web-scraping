# PLANNING.md – the overall plan

Plan: nothing in this file is built until the owner says to build a part. Stages 1–4 and the commands are
built (r52); the future order flow is not.
Status per item: ✅ done · 🔜 next (agreed, waiting for the owner's "go") · 💭 future idea (don't build yet).

## The business in one line

We read products from the supplier trade sites and list them in our own Shopify store (G-Gate Beds). When a
customer orders from us, we order the same product from the supplier with our trade account and deliver it to
the customer.

---

## Stage 1 – Fetch new products ✅ (Monday schedule ✅ r52)

- Loops over each supplier site and reads every product.
- A product that isn't in the database yet is saved there and listed in Shopify (ACTIVE + Online Store,
  except the made-to-order range, which is Draft).
- The first run goes through the full catalogue. After that it runs **once a week, on Monday**, and only
  picks up new products.

| | Now | Planned |
|---|---|---|
| Day | Sunday 02:00 | **Monday 02:00** UK time ✅ |

Command: `main.py list <supplier|all> [--limit N]`

## Stage 2 – Daily price and stock update ✅ (continuous cycle ✅ r52)

- Every morning it goes over each supplier's products **directly by their saved link** (no browsing), reads
  price and stock, and updates the Shopify product (by its Shopify ID) through the API, sending only what
  changed.
- **Planned:** if one cycle takes longer than a day, it doesn't start over. It carries on from where it
  stopped (oldest "last checked" first) until every product has been checked, then begins the next cycle.
  Never two sync runs at the same time.

Command: `main.py sync <supplier|all> [--limit N]`

## Stage 3 – Fetch orders every 10 minutes ✅ r52

- A job runs **every 10 minutes**, asks Shopify for the orders of the **last 7 days** and saves those that
  aren't in the database yet. Orders already saved are skipped. Later it can also update an order's status
  if it changed.
- New table for orders, one row per order: Shopify order ID, order number (#1001), created at, financial
  status (paid/refunded), fulfilment status, total, currency, the line items (product ID, variant ID, SKU,
  quantity, price) as JSON, and the full order data as JSON.
  Line items may also get their own table (`order_items`), which makes the later supplier lookup easier.
- **Later:** more actions when a new order is found (see Future).

Settled (r52): table name `orders` (+ `order_items`); customer details are saved when Shopify allows it.
Still to do by the owner:
- **Table name:** `order` is a reserved word in MySQL, so it causes errors in queries. Proposed name: **`orders`**.
- **Shopify permission:** the app needs the `read_orders` scope. It's added in dev.shopify.com the same way
  as read_publications was.
- **Customer details** (name, address, email, phone): Shopify only shows these to apps that have been granted
  "protected customer data" access, which is requested in the app's settings. Without it, orders still come
  through, just without customer details. Decide whether customer details are needed in the database. They
  will be for delivering to customers.

Command: `main.py orders` (fetch new orders now), plus the 10-minute schedule.

## Stage 4 – Shopify webhooks → `webhook` table ✅ r52

- Register Shopify webhooks to https://ggatebeds.io/… (e.g. `/shopify/webhook`) for the chosen topics, first
  `orders/create`, maybe also `orders/updated`, `orders/cancelled` and `refunds/create`.
- Every webhook received is saved in a new **`webhook`** table: received at, topic, Shopify webhook ID, shop,
  verified (yes/no), and the full payload (JSON). Nothing else happens yet. The owner looks at the payloads
  first and then decides on the actions.
- Each webhook is checked with Shopify's signature (HMAC with the app secret), so fake calls are marked or
  refused. The same webhook arriving twice is saved only once (by webhook ID).
- The reply goes back to Shopify fast (within 5 seconds); any work comes later.
- Registering the webhooks changes the store's settings, so it's done only with the owner's go-ahead
  (a command such as `main.py webhooks register`, plus `main.py webhooks list`).
- The existing `/webhook` test endpoint ("Pong") stays for Postman tests.

## Command-line options ✅ r52

| Want to … | Command (proposed) | State |
|---|---|---|
| fetch new orders now | `main.py orders` | ✅ |
| list N new products from one supplier | `main.py list flair --limit 5` | ✅ |
| update price + stock now | `main.py sync flair` | ✅ |
| see what's running | `main.py status` | ✅ |
| stop a running job | `main.py stop list` / `stop sync` / `stop orders` (optionally a supplier) | ✅ |
| start a job now (in the background) | `main.py start list flair` / `start sync all` / `start orders` | ✅ |
| turn a scheduled job off / on | `main.py schedule --off orders` / `--on orders` | ✅ |

How start/stop will work: each running job writes a small lock file with its process number. `stop` ends that
process cleanly, so the batch it's working on is uploaded and the browser closed. `start` runs the job in the
background, with its log in `data/logs/`. The webhook keeps running as its own service
(`systemctl stop|start supplier-webhook`).

---

## Future – the order flow 💭 (keep in planning; build only when told)

When a webhook arrives:
1. Check if it's an **order placed** event.
2. If yes, take the order ID. If it isn't in the orders table yet, ask the Shopify API for the order details
   and save them.
3. For each item ordered, take the Shopify product ID and variant, and find the supplier product link in the
   same row of that supplier's table.
4. Open the link in the Selenium browser, log in to the supplier, and check whether that product/variant can
   be bought now.
5. **Not available:** cancel the order straight away and refund the customer in full.
   **Available:** mark it in the database as available, or place the order on the supplier site with our trade
   account.
6. The supplier delivers to us (or to the customer), and we deliver to our customer.

Points to decide when we get there:
- **Automatic cancel + full refund:** this moves money, so start with "notify me and wait for my OK", then
  go automatic once it has proven itself. It also needs the Shopify `write_orders` permission.
- **Automatic order on the supplier site:** delivery address (ours or the customer's), payment method on the
  trade account, what to do with orders that mix suppliers, and how to record the supplier's order number.
- Notifications to the owner (email / WhatsApp) for every new order and every cancellation.
- Keep a log of each step per order in the database (checked, available, ordered, cancelled).
