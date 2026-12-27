import os

from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))   # works from any folder (e.g. Windows Task Scheduler)


# where the product data is kept: "excel" (Supplier Data.xlsx, default) or "mysql" (database, for the server)
STORAGE = (os.getenv("STORAGE", "excel") or "excel").strip().lower()
MYSQL_HOST = os.getenv("MYSQL_HOST", "localhost")
MYSQL_PORT = int(os.getenv("MYSQL_PORT", "3306") or 3306)
MYSQL_USER = os.getenv("MYSQL_USER", "scraper")
MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "")
MYSQL_DATABASE = os.getenv("MYSQL_DATABASE", "supplier_scraper")

SUPPLIERS = ["beehive", "birlea", "julian_bowen", "flair", "gfw"]   # Heartlands removed 2026-11-18
SUPPLIER_NAMES = {  # name shown in Shopify (vendor tag + collection)
    "beehive": "Beehive", "birlea": "Birlea",
    "julian_bowen": "Julian Bowen", "flair": "Flair", "gfw": "GFW",
}

# no browser window: always on a server without a screen (Linux without DISPLAY), otherwise HEADLESS=true in .env
# seconds to wait for a login form that is built by JavaScript
LOGIN_FORM_WAIT = int(os.getenv("LOGIN_FORM_WAIT", "25") or 25)
# on a server without a screen: VIRTUAL_DISPLAY=true runs the normal (not headless) Chrome on an invisible
# virtual screen (needs xvfb: apt-get install -y xvfb); otherwise Chrome runs headless there
VIRTUAL_DISPLAY = os.getenv("VIRTUAL_DISPLAY", "").lower() == "true" and os.name != "nt"
HEADLESS = os.getenv("HEADLESS", "").lower() == "true" or (os.name != "nt" and not os.getenv("DISPLAY")
                                                           and not VIRTUAL_DISPLAY)
PAGE_DELAY = float(os.getenv("PAGE_DELAY", "2"))
MAX_PAGES = int(os.getenv("MAX_PAGES", "20000"))  # safety cap on pages visited per supplier
SAVE_EVERY = max(1, int(os.getenv("SAVE_EVERY", "1")))  # write to Excel after every N products


def _abs(path):
    return path if os.path.isabs(path) else os.path.join(BASE_DIR, path)


DATA_DIR = _abs(os.getenv("DATA_DIR", "data"))
EXCEL_PATH = _abs(os.getenv("EXCEL_PATH", os.path.join(BASE_DIR, "Supplier Data.xlsx")))

# --- Shopify ---
SHOPIFY_STORE = os.getenv("SHOPIFY_STORE", "").strip()
_MIN_API = "2026-04"   # inventory mutations need the @idempotent / changeFromQuantity rules of 2026-04+
SHOPIFY_API_VERSION = os.getenv("SHOPIFY_API_VERSION", "2026-10").strip()
if SHOPIFY_API_VERSION < _MIN_API:
    SHOPIFY_API_VERSION = "2026-10"
SHOPIFY_CLIENT_ID = os.getenv("SHOPIFY_CLIENT_ID", "").strip()
SHOPIFY_CLIENT_SECRET = os.getenv("SHOPIFY_CLIENT_SECRET", "").strip()
# Status of new products. New setting name SHOPIFY_LISTING_STATUS (the old SHOPIFY_PRODUCT_STATUS=DRAFT line in
# .env is ignored on purpose since 2026-11-24: the owner asked for ACTIVE products).
SHOPIFY_PRODUCT_STATUS = os.getenv("SHOPIFY_LISTING_STATUS", "ACTIVE").strip().upper()   # ACTIVE (live) or DRAFT
# products with one of these tags are always listed as DRAFT (they need manual editing before going live).
# Beehive's "Choose your Colour, Choose your Fabric" range (Special Order / made to order) is tagged "Made to order".
DRAFT_TAGS = [t.strip().lower() for t in os.getenv("SHOPIFY_DRAFT_TAGS", "Made to order").split(",") if t.strip()]
# suppliers whose photos the program downloads and uploads to Shopify itself (instead of giving Shopify the link):
# Flair's server refuses part of Shopify's downloads ("Media processing failed"). "all" = every supplier.
SHOPIFY_UPLOAD_IMAGES_FOR = [x.strip().lower() for x in os.getenv("SHOPIFY_UPLOAD_IMAGES_FOR", "flair").split(",")
                             if x.strip()]
# Julian Bowen's photos are on its trade site, which Shopify cannot download from ("Image failed to process
# because it could not be downloaded from the source"): the program always downloads them itself (with the
# logged-in browser's cookies) and uploads them to Shopify.
PHOTOS_BEHIND_LOGIN = ["julian_bowen"]
for _s in PHOTOS_BEHIND_LOGIN:
    if _s not in SHOPIFY_UPLOAD_IMAGES_FOR:
        SHOPIFY_UPLOAD_IMAGES_FOR.append(_s)
# pause (seconds) between two photo downloads from the supplier (Flair blocks fast bursts of photo downloads)
PHOTO_DOWNLOAD_PAUSE = float(os.getenv("PHOTO_DOWNLOAD_PAUSE", "1.5") or 0)
# seconds to wait after listing before re-adding photos Shopify failed to download (0 = no check)
SHOPIFY_PHOTO_CHECK_SECONDS = int(os.getenv("SHOPIFY_PHOTO_CHECK_SECONDS", "60") or 0)
# sales channels an ACTIVE product is published to (comma separated names as in Shopify); empty = none
SHOPIFY_PUBLISH_CHANNELS = [c.strip() for c in os.getenv("SHOPIFY_PUBLISH_CHANNELS", "Online Store").split(",")
                            if c.strip()]
SHOPIFY_LOCATION_ID = os.getenv("SHOPIFY_LOCATION_ID", "").strip()   # empty = the store's first location
SHOPIFY_BATCH_SIZE = max(1, int(os.getenv("SHOPIFY_BATCH_SIZE", "20")))  # upload when this many are waiting
PRICE_MARKUP = float(os.getenv("PRICE_MARKUP", "1.0"))
SHOPIFY_TOKEN_FILE = os.path.join(BASE_DIR, "access token.txt")   # current Shopify access token (never on GitHub)
# Safety switches - what the program may change in Shopify:
SHOPIFY_ALLOW_SYNC = os.getenv("SHOPIFY_ALLOW_SYNC", "false").lower() == "true"          # STEP 2 stock/price
SHOPIFY_CREATE_COLLECTIONS = os.getenv("SHOPIFY_CREATE_COLLECTIONS", "false").lower() == "true"

# --- Stock rules (step 2) ---
STOCK_IN_STOCK_QTY = int(os.getenv("STOCK_IN_STOCK_QTY", "5"))   # supplier says "in stock" without a number
STOCK_BUFFER = int(os.getenv("STOCK_BUFFER", "0"))               # subtracted from a real stock number
MISSING_RUNS_BEFORE_ZERO = int(os.getenv("MISSING_RUNS_BEFORE_ZERO", "2"))


def env_credentials(supplier: str):
    prefix = supplier.upper()
    return os.getenv(f"{prefix}_USERNAME", ""), os.getenv(f"{prefix}_PASSWORD", "")


def credentials(supplier: str):
    """Supplier login: the one saved in the admin panel (database, encrypted) if any, else .env."""
    try:
        from core import control
        saved = control.get_credentials(supplier)
        if saved:
            return saved
    except Exception:
        pass
    return env_credentials(supplier)


def markup(supplier: str) -> float:
    """Price markup for one supplier: FLAIR_MARKUP=1.8 in .env, otherwise PRICE_MARKUP."""
    v = os.getenv(f"{supplier.upper()}_MARKUP", "").strip()
    try:
        return float(v) if v else PRICE_MARKUP
    except ValueError:
        return PRICE_MARKUP

# ---- Stage 3: orders (main.py orders, every 10 minutes) / Stage 4: Shopify webhooks
ORDERS_DAYS = int(os.getenv("ORDERS_DAYS", "7") or 7)                 # fetch the orders of the last N days
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "https://ggatebeds.io/shopify/webhook").strip()
SHOPIFY_WEBHOOK_TOPICS = [t.strip().upper().replace("/", "_") for t in
                          os.getenv("SHOPIFY_WEBHOOK_TOPICS", "ORDERS_CREATE,ORDERS_UPDATED,ORDERS_CANCELLED").split(",")
                          if t.strip()]
# secret Shopify signs webhooks with (default: the app's client secret)
SHOPIFY_WEBHOOK_SECRET = (os.getenv("SHOPIFY_WEBHOOK_SECRET", "") or os.getenv("SHOPIFY_CLIENT_SECRET", "")).strip()

# ---- AI description rewrite (Claude API) for new listings: the supplier's description is rewritten so it reads
# as G-Gate Beds' own listing (no supplier / trade wording). Only for the suppliers listed here.
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()
AI_REWRITE_SUPPLIERS = [x.strip().lower() for x in os.getenv("AI_REWRITE_SUPPLIERS", "flair").split(",") if x.strip()]
AI_REWRITE_MODEL = os.getenv("AI_REWRITE_MODEL", "claude-sonnet-5-5").strip()
STORE_NAME = os.getenv("STORE_NAME", "G-Gate Beds").strip()
AI_REWRITE_EXTRA = os.getenv("AI_REWRITE_EXTRA", "").strip()    # extra instructions for the rewrite (optional)

# ---- admin panel (https://ggatebeds.io/admin) - one login, set here
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
# store name in Shopify admin links: https://admin.shopify.com/store/<this>/products/<product id>
SHOPIFY_ADMIN_STORE = os.getenv("SHOPIFY_ADMIN_STORE", "efurnituredirect").strip()

# ---- supplier logins: keep each supplier's browser session between runs (data/profiles/<supplier>), and how long
# a login waits for a person to solve a captcha / check in the admin panel (seconds). Runs started from the
# panel wait longer (HUMAN_LOGIN_WAIT is set by the panel).
KEEP_SESSIONS = os.getenv("KEEP_SESSIONS", "true").lower() != "false"
HUMAN_LOGIN_WAIT = int(os.getenv("HUMAN_LOGIN_WAIT", "120") or 120)
# Live view of the server browser in the admin panel (x11vnc + noVNC, like remote desktop). Needs
# apt-get install -y x11vnc novnc ; without them (or LIVE_VIEW=false) the panel shows pictures as before.
LIVE_VIEW = os.getenv("LIVE_VIEW", "true").strip().lower() not in ("0", "false", "no", "off")
NOVNC_DIR = os.getenv("NOVNC_DIR", "/usr/share/novnc").strip() or "/usr/share/novnc"
