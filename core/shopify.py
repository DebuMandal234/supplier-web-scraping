"""Shopify Admin GraphQL client: list products (productSet) and update stock / prices.

Uses the GraphQL Admin API (the REST product endpoints are legacy/deprecated).
Credentials come from .env: SHOPIFY_STORE + SHOPIFY_CLIENT_ID + SHOPIFY_CLIENT_SECRET.
Needed app scopes: write_products, write_inventory (+ read_locations to set stock quantities,
+ read_publications / write_publications to show ACTIVE products in the Online Store).

Access token: every API call uses the token saved in "access token.txt". With SHOPIFY_CLIENT_ID +
SHOPIFY_CLIENT_SECRET a new token is requested only when Shopify refuses that token (expired after ~24 h);
the new token is written to "access token.txt" and used from then on.

What this program changes in Shopify:
  * STEP 1: creates products (status from SHOPIFY_PRODUCT_STATUS: ACTIVE or DRAFT) and, when ACTIVE, publishes them
    to the sales channels in SHOPIFY_PUBLISH_CHANNELS ("Online Store") - nothing else.
  * STEP 2 (sync): prices/stock of products it created - only when SHOPIFY_ALLOW_SYNC=true in .env.
  * supplier collections - only when SHOPIFY_CREATE_COLLECTIONS=true in .env.
"""
import os
import logging
import re
import time
import uuid

import requests

import config
from core.payload import body_html
from core.pricing import selling_price
from core.titles import proper_case
from core.sizes import display_size

log = logging.getLogger("shopify")


def safe_url(u):
    """A photo link Shopify accepts: spaces and other unsafe characters encoded (existing %xx kept)."""
    from urllib.parse import quote, urlsplit, urlunsplit
    u = (u or "").strip()
    try:
        sp = urlsplit(u)
    except ValueError:
        return u
    return urlunsplit((sp.scheme, sp.netloc, quote(sp.path, safe="/%:@!$&'()*+,;=-._~"),
                       quote(sp.query, safe="/%:@!$&'()*+,;=-._~?"), ""))


def _drop_bad_files(inp, errs):
    """Shopify refused some photo links ("input.files.3.originalSource: File URL is invalid"): remove exactly
    those photos (and the variant photos using them) so the product can be created with the other photos.
    Returns the number of photos removed."""
    bad = set()
    files = inp.get("files") or []
    for e in errs:
        f = [str(x) for x in e.get("field") or []]
        if "originalSource" not in f:
            return 0                       # another kind of error: not a photo problem
        if "files" in f:
            try:
                i = int(f[f.index("files") + 1])
                if 0 <= i < len(files):
                    bad.add(files[i].get("originalSource"))
            except (ValueError, IndexError):
                pass
        elif "variants" in f:
            try:
                v = (inp.get("variants") or [])[int(f[f.index("variants") + 1])]
                bad.add((v.get("file") or {}).get("originalSource"))
            except (ValueError, IndexError):
                pass
    bad.discard(None)
    if not bad:
        return 0
    inp["files"] = [x for x in files if x.get("originalSource") not in bad]
    for v in inp.get("variants") or []:
        if (v.get("file") or {}).get("originalSource") in bad:
            v.pop("file", None)
    return len(bad)


def _price_ok(v):
    """True only for a real price above £0."""
    try:
        return float(str(v).replace(",", "").replace("£", "").strip()) > 0
    except (TypeError, ValueError):
        return False


def money(v):
    try:
        f = float(str(v).replace(",", "").replace("£", "").strip())
        return f"{f:.2f}" if f >= 0 else None
    except (ValueError, TypeError):
        return None


def stock_qty(in_stock, availability, qty=None):
    """Shopify quantity for one variant from what the supplier shows.
    qty: exact number for this variant when the supplier gives one (wins over everything else);
    in_stock: True / False / None (unknown);  availability: text such as '12 in stock', 'InStock', 'Out of stock'."""
    if qty not in (None, ""):
        try:
            return max(0, int(float(qty)) - config.STOCK_BUFFER)
        except (TypeError, ValueError):
            pass
    t = (availability or "").lower()
    m = re.search(r"(\d+)\s*(?:\+\s*)?(?:in stock|available|left|units?)", t)
    if in_stock is False:
        return 0
    if re.search(r"out\s*of\s*stock|outofstock|sold\s*out|unavailable|discontinued|no longer|back\s*-?\s*order|"
                 r"pre\s*-?\s*order|due in|awaiting stock", t):
        return 0 if in_stock is not True else config.STOCK_IN_STOCK_QTY
    if m:
        return max(0, int(m.group(1)) - config.STOCK_BUFFER)
    return config.STOCK_IN_STOCK_QTY


def product_type(p, supplier_name=""):
    """Shopify product type = what the product is, e.g. "Ottoman Beds", "Sofas": the most specific category of
    the supplier's breadcrumb (Home > Beds > Ottoman Beds > product), else the category, else the supplier."""
    crumbs = [c.strip() for c in (p.breadcrumbs or "").split(">") if c.strip()]
    skip = {"home", "shop", "products", "all products", (p.title or "").strip().lower()}
    crumbs = [c for c in crumbs if c.lower() not in skip]
    t = crumbs[-1] if crumbs else (p.category or "").strip()
    if not t or t.lower() == (supplier_name or "").lower():
        t = (p.category or "").strip() or supplier_name
    return t[:255]


def listing_status(p):
    """ACTIVE for normal products; DRAFT for products that need manual editing first (tags in SHOPIFY_DRAFT_TAGS,
    e.g. Beehive's made-to-order "Choose your Colour, Choose your Fabric" sofas, chairs, sofabeds, footstools)."""
    if any(str(t).strip().lower() in config.DRAFT_TAGS for t in (p.tags or [])):
        return "DRAFT"
    st = config.SHOPIFY_PRODUCT_STATUS
    return st if st in ("DRAFT", "ACTIVE", "ARCHIVED") else "DRAFT"


class ShopifyError(RuntimeError):
    pass


class ShopifyClient:
    def __init__(self):
        if not config.SHOPIFY_STORE:
            raise ShopifyError("SHOPIFY_STORE is empty in .env (e.g. SHOPIFY_STORE=yourstore.myshopify.com)")
        self.store = config.SHOPIFY_STORE.replace("https://", "").replace("http://", "").strip("/")
        if not (config.SHOPIFY_CLIENT_ID and config.SHOPIFY_CLIENT_SECRET):
            raise ShopifyError("Set SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET in .env")
        self.url = f"https://{self.store}/admin/api/{config.SHOPIFY_API_VERSION}/graphql.json"
        self.uses_client_credentials = True
        self.token = self._saved_token()   # from "access token.txt"
        if not self.token:
            self.token = self._client_credentials_token()
        self._location = None
        self._location_warned = False
        self._collections = {}

    # ------------------------------------------------------------------ transport
    def _saved_token(self):
        """The token in "access token.txt" (first line), or "" if the file is missing/empty."""
        try:
            with open(config.SHOPIFY_TOKEN_FILE, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        return line
        except OSError:
            pass
        return ""

    def _client_credentials_token(self):
        """Ask Shopify for a new access token and save it for the next runs."""
        r = requests.post(f"https://{self.store}/admin/oauth/access_token", timeout=30, json={
            "client_id": config.SHOPIFY_CLIENT_ID, "client_secret": config.SHOPIFY_CLIENT_SECRET,
            "grant_type": "client_credentials"})
        if not r.ok:
            raise ShopifyError(f"Shopify login (client credentials) failed: HTTP {r.status_code} {r.text[:200]}")
        token = r.json()["access_token"]
        try:
            with open(config.SHOPIFY_TOKEN_FILE, "w", encoding="utf-8") as f:
                f.write(token + "\n")
        except OSError as e:
            log.warning("could not save the Shopify token file: %s", e)
        log.info("Got a new Shopify access token - saved in '%s'", os.path.basename(config.SHOPIFY_TOKEN_FILE))
        return token

    def gql(self, query, variables=None, retries=6):
        refreshed = False
        for attempt in range(retries):
            try:
                r = requests.post(self.url, json={"query": query, "variables": variables or {}}, timeout=90,
                                  headers={"X-Shopify-Access-Token": self.token, "Content-Type": "application/json"})
            except requests.RequestException as e:
                if attempt == retries - 1:
                    raise ShopifyError(f"network error: {e}")
                time.sleep(3 * (attempt + 1))
                continue
            if r.status_code == 401 and self.uses_client_credentials and not refreshed:
                refreshed = True
                self.token = self._client_credentials_token()   # saved token expired/revoked: get a new one once
                continue
            if r.status_code in (429, 502, 503, 504):
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code in (401, 403):
                raise ShopifyError(f"Shopify refused the request (HTTP {r.status_code}). Check the token and the "
                                   f"app's API scopes. {r.text[:200]}")
            if not r.ok:
                raise ShopifyError(f"HTTP {r.status_code}: {r.text[:300]}")
            data = r.json()
            errs = data.get("errors")
            if errs and "THROTTLED" in str(errs):
                time.sleep(2 * (attempt + 1))
                continue
            if errs:
                raise ShopifyError(f"GraphQL error: {str(errs)[:500]}")
            ts = ((data.get("extensions") or {}).get("cost") or {}).get("throttleStatus") or {}
            if ts and ts.get("currentlyAvailable", 1000) < 200:   # stay well inside the rate limit
                time.sleep(max(1.0, (200 - ts["currentlyAvailable"]) / max(ts.get("restoreRate", 50), 1)))
            return data["data"]
        raise ShopifyError("Shopify rate limit: gave up after retries")

    # ------------------------------------------------------------------ store info
    def check(self):
        d = self.gql("""{ shop { name myshopifyDomain currencyCode }
                          currentAppInstallation { accessScopes { handle } } }""")
        scopes = sorted(s["handle"] for s in d["currentAppInstallation"]["accessScopes"])
        need = ["read_products", "write_products", "read_inventory", "write_inventory"]
        if config.SHOPIFY_PRODUCT_STATUS == "ACTIVE" and config.SHOPIFY_PUBLISH_CHANNELS:
            need += ["read_publications", "write_publications"]   # to show products in the Online Store
        need += ["read_orders"]                                    # Stage 3/4: orders + order webhooks
        have = set(scopes) | {s.replace("write_", "read_") for s in scopes}   # write_x includes read_x
        missing = [s for s in need if s not in have]
        return d["shop"], scopes, missing, self.location_id()

    def location_id(self):
        if self._location is not None:
            return self._location or None   # "" = no permission to read locations (warned once)
        if config.SHOPIFY_LOCATION_ID:
            lid = config.SHOPIFY_LOCATION_ID
            self._location = lid if lid.startswith("gid://") else f"gid://shopify/Location/{lid}"
            return self._location
        saved = os.path.join(config.DATA_DIR, "shopify_location.txt")
        try:
            d = self.gql("{ locations(first: 5, includeInactive: false) { nodes { id name isActive } } }")
        except ShopifyError as e:
            # no read_locations permission: take the location that existing products keep their stock at,
            # else the one remembered from an earlier run (an empty store has no products to look at)
            loc = self._location_from_inventory()
            if not loc:
                try:
                    with open(saved, encoding="utf-8") as f:
                        loc = f.read().strip() or None
                    if loc:
                        log.info("Shopify stock location (remembered): %s", loc)
                except OSError:
                    loc = None
            if loc:
                self._location = loc
                try:
                    os.makedirs(config.DATA_DIR, exist_ok=True)
                    with open(saved, "w", encoding="utf-8") as f:
                        f.write(loc)
                except OSError:
                    pass
                return loc
            if not self._location_warned:
                self._location_warned = True
                log.warning("Cannot find the store's stock location (%s). Fix: add the 'read_locations' scope to "
                            "the app, or put SHOPIFY_LOCATION_ID=<number> in .env.", str(e)[:120])
            self._location = ""
            return None
        nodes = d["locations"]["nodes"]
        if not nodes:
            raise ShopifyError("No active location in the store (needed for stock).")
        self._location = nodes[0]["id"]
        log.info("Shopify stock location: %s (%s)", nodes[0]["name"], self._location)
        return self._location

    def _location_from_inventory(self):
        """Location id from the inventory levels of existing products (works with read_inventory only)."""
        q = """{ productVariants(first: 25) { nodes { inventoryItem {
                  inventoryLevels(first: 1) { nodes { location { id } } } } } } }"""
        try:
            d = self.gql(q)
        except ShopifyError as e:
            log.debug("location from inventory failed: %s", e)
            return None
        for n in d["productVariants"]["nodes"]:
            for lv in (((n.get("inventoryItem") or {}).get("inventoryLevels") or {}).get("nodes") or []):
                lid = (lv.get("location") or {}).get("id")
                if lid:
                    log.info("Shopify stock location (from existing products): %s", lid)
                    return lid
        return None

    def supplier_collection(self, name):
        """ID of the manual collection named after the supplier (created when missing)."""
        if name in self._collections:
            return self._collections[name]
        safe = name.replace('"', "")
        d = self.gql('query($q:String!){ collections(first: 5, query: $q) { nodes { id title } } }',
                     {"q": f'title:"{safe}"'})
        cid = next((c["id"] for c in d["collections"]["nodes"] if c["title"].lower() == name.lower()), None)
        if not cid:
            d = self.gql("""mutation($input: CollectionInput!) { collectionCreate(input: $input) {
                              collection { id } userErrors { field message } } }""",
                         {"input": {"title": name, "descriptionHtml": f"<p>Products from {name}</p>"}})
            res = d["collectionCreate"]
            if res["userErrors"]:
                raise ShopifyError(f"collectionCreate: {res['userErrors']}")
            cid = res["collection"]["id"]
            log.info("Created Shopify collection '%s'", name)
        self._collections[name] = cid
        return cid

    # ------------------------------------------------------------------ step 1: listing
    @staticmethod
    def _fits(p, variants_count):
        """Is an existing Shopify product the SAME product as this supplier product (not one that merges several
        supplier products into variants)? It may not have more variants than the supplier product has."""
        return int(variants_count or 0) <= max(1, len(p.variants or []))

    def find_existing(self, p):
        """Product already in Shopify? By SKU (any variant), else by exact title + vendor. Returns product ID or None.
        A Shopify product that holds more variants than the supplier product (several supplier products merged into
        one) doesn't count: every supplier product gets its own Shopify product, as on the supplier site."""
        skus = [s for s in [p.sku] + [v.get("sku") for v in p.variants] if s]
        for sku in list(dict.fromkeys(skus))[:3]:
            safe = str(sku).replace('"', "")
            d = self.gql('query($q:String!){ productVariants(first: 5, query: $q) { nodes { sku '
                         'product { id variantsCount { count } } } } }', {"q": f'sku:"{safe}"'})
            for n in d["productVariants"]["nodes"]:
                if (n.get("sku") or "").lower() == str(sku).lower():
                    if self._fits(p, ((n["product"].get("variantsCount") or {}).get("count"))):
                        return n["product"]["id"]
                    self._note_merged(p, n["product"]["id"])
        if not skus and p.title:
            vendor = config.SUPPLIER_NAMES.get(p.supplier, p.supplier)
            q = 'title:"{}" AND vendor:"{}"'.format(p.title.replace('"', ""), (p.brand or vendor).replace('"', ""))
            d = self.gql('query($q:String!){ products(first: 5, query: $q) { nodes { id title } } }', {"q": q})
            for n in d["products"]["nodes"]:
                if n["title"].strip().lower() == p.title.strip().lower():
                    return n["id"]
        return None

    def _note_merged(self, p, pid):
        log.info("  '%s': Shopify product %s has this SKU but combines several supplier products as variants - "
                 "not linked; listed as its own product (as on the supplier site)", p.title, pid.rsplit("/", 1)[-1])

    def product_input(self, p):
        supplier_name = config.SUPPLIER_NAMES.get(p.supplier, p.supplier)
        p.title = proper_case(p.title)
        loc = self.location_id()   # None = no permission to read locations: list without stock numbers
        names = [n for n in (p.option_names or [])][:3]
        variants_in = p.variants or [{"options": [], "sku": p.sku, "price": p.price, "compare_at_price": p.rrp,
                                      "barcode": p.ean, "weight": p.weight, "in_stock": None}]
        if not names:
            names, variants_in = ["Title"], [dict(variants_in[0], options=["Default Title"])]

        option_values = [[] for _ in names]
        variants = []
        for v in variants_in[:2048]:
            opts = [display_size(((v.get("options") or [])[i] if i < len(v.get("options") or []) else "") or "Default")
                    for i in range(len(names))]   # bed sizes with their size in feet: Double -> 4'6 Double
            for i, o in enumerate(opts):
                if o not in option_values[i]:
                    option_values[i].append(o)
            cost = money(v.get("price") or p.price)
            var = {
                "optionValues": [{"optionName": n, "name": o} for n, o in zip(names, opts)],
                "inventoryPolicy": "DENY",
                "inventoryItem": {"tracked": True, "requiresShipping": True},
            }
            if loc:
                var["inventoryQuantities"] = [{"locationId": loc, "name": "available",
                                               "quantity": stock_qty(v.get("in_stock"), p.availability,
                                                                          v.get("qty"))}]
            if cost is not None:
                var["price"] = selling_price(cost, p)
                var["inventoryItem"]["cost"] = cost
            cmp_ = money(v.get("compare_at_price") or (p.rrp if len(variants_in) == 1 else ""))
            if cmp_ and var.get("price") and float(cmp_) > float(var["price"]):
                var["compareAtPrice"] = cmp_
            if v.get("sku"):
                var["sku"] = str(v["sku"])[:255]
            bc = v.get("barcode") or (p.ean if len(variants_in) == 1 else "")
            if bc:
                var["barcode"] = str(bc)[:255]
            w = v.get("weight") or p.weight
            try:
                if w and float(w) > 0:
                    var["inventoryItem"]["measurement"] = {"weight": {"value": float(w), "unit": "KILOGRAMS"}}
            except ValueError:
                pass
            variants.append(var)

        tags = []
        for t in [supplier_name, p.brand, p.category] + [c.strip() for c in (p.breadcrumbs or "").split(">")] \
                + list(p.tags or []):
            t = (t or "").strip()[:255]
            if t and t.lower() not in [x.lower() for x in tags]:
                tags.append(t)
        # all photos: the product's photos first (main photo = product photo), then any extra variant photos;
        # variant photos are always kept (they must be in this list to be attached to their variant)
        var_imgs = [safe_url(v.get("image")) for v in variants_in if (v.get("image") or "").startswith("http")]
        urls = list(dict.fromkeys(safe_url(i) for i in list(p.images) if i.startswith("http")))
        extra = [u for u in dict.fromkeys(var_imgs) if u not in urls]
        urls = urls[:max(0, 250 - len(extra))] + extra
        files = [{"originalSource": u, "contentType": "IMAGE", "alt": p.title[:500]} for u in urls[:250]]
        # each colour/size variant gets its own photo (e.g. Flair: the photo of that colour), when the supplier has one
        if len(variants) > 1:
            in_files = set(urls[:250])
            for var, v in zip(variants, variants_in):
                img = safe_url(v.get("image")) if v.get("image") else ""
                if img in in_files:
                    var["file"] = {"originalSource": img, "contentType": "IMAGE", "alt": p.title[:500]}
        meta = [{"namespace": "supplier", "key": "name", "type": "single_line_text_field", "value": supplier_name},
                {"namespace": "supplier", "key": "source_url", "type": "url", "value": p.url}]
        if p.sku:
            meta.append({"namespace": "supplier", "key": "sku", "type": "single_line_text_field", "value": p.sku})
        inp = {
            "title": p.title[:255],
            "descriptionHtml": body_html(p),
            "vendor": (p.brand or supplier_name)[:255],
            "productType": product_type(p, supplier_name),
            "tags": tags[:250],
            "status": listing_status(p),
            "productOptions": [{"name": n, "values": [{"name": o} for o in vals]}
                               for n, vals in zip(names, option_values)],
            "variants": variants,
            "files": files,
            "metafields": meta,
            "seo": {"title": p.title[:70], "description": (p.meta_description or p.description_text or "")[:320]},
        }
        if config.SHOPIFY_CREATE_COLLECTIONS:
            inp["collections"] = [self.supplier_collection(supplier_name)]
        return inp

    # ---- batch: 1 lookup call + 1 create call for up to 20 products
    def find_existing_many(self, products):
        """One API call: which of these products are already in Shopify (by SKU, else by title + vendor)?
        Returns a list of product IDs / None, same order."""
        parts, var_defs, variables, keys = [], [], {}, []
        for i, p in enumerate(products):
            sku = next((s for s in [p.sku] + [v.get("sku") for v in p.variants] if s), "")
            if sku:
                q = 'sku:"{}"'.format(str(sku).replace('"', ""))
                parts.append(f"c{i}: productVariants(first: 5, query: $q{i}) {{ nodes {{ sku product {{ id "
                             f"variantsCount {{ count }} }} }} }}")
            else:
                vendor = p.brand or config.SUPPLIER_NAMES.get(p.supplier, p.supplier)
                q = 'title:"{}" AND vendor:"{}"'.format(p.title.replace('"', ""), vendor.replace('"', ""))
                parts.append(f"c{i}: products(first: 5, query: $q{i}) {{ nodes {{ id title }} }}")
            var_defs.append(f"$q{i}: String!")
            variables[f"q{i}"] = q
            keys.append(sku)
        if not parts:
            return []
        d = self.gql(f"query({', '.join(var_defs)}) {{ {' '.join(parts)} }}", variables)
        out = []
        for i, p in enumerate(products):
            nodes = (d.get(f"c{i}") or {}).get("nodes") or []
            found = None
            for n in nodes:
                if keys[i] and (n.get("sku") or "").lower() == str(keys[i]).lower():
                    if self._fits(p, ((n["product"].get("variantsCount") or {}).get("count"))):
                        found = n["product"]["id"]
                    else:
                        self._note_merged(p, n["product"]["id"])
                elif not keys[i] and n.get("title", "").strip().lower() == p.title.strip().lower():
                    found = n["id"]
                if found:
                    break
            out.append(found)
        return out

    # ---- photos: upload the files ourselves instead of letting Shopify download them from the supplier ----
    # Shopify downloads photo links in the background; some supplier servers (Flair) refuse part of those
    # downloads, which shows as "Media processing failed". For the suppliers in SHOPIFY_UPLOAD_IMAGES_FOR the
    # program downloads every photo itself (with retries) and uploads the file to Shopify (staged upload).
    def _image_session(self):
        if not hasattr(self, "_img_http"):
            self._img_http = requests.Session()
            self._img_http.headers.update({
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                              "Chrome/131.0 Safari/537.36",
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"})
        return self._img_http

    def set_image_cookies(self, cookies):
        """Use the logged-in supplier browser's cookies for photo downloads (photos behind a trade login)."""
        jar = self._image_session().cookies
        for c in cookies or []:
            try:
                jar.set(c["name"], c["value"], domain=c.get("domain"), path=c.get("path") or "/")
            except Exception:
                pass

    def _download(self, url):
        self._image_session()
        # Flair limits how many photos one visitor may download in a short time: when the limit is hit, photo
        # requests just hang. So: one photo at a time with a short pause, and on a refusal/timeout wait longer
        # (15 s, 30 s, 60 s, 90 s) before trying again.
        last = ""
        waits = [15, 30, 60, 90]
        for attempt in range(len(waits) + 1):
            gap = getattr(self, "photo_pause", config.PHOTO_DOWNLOAD_PAUSE) - (time.time() - getattr(self, "_last_dl", 0))
            if gap > 0:
                time.sleep(gap)
            try:
                ref = url.split("/media/")[0] + "/" if "/media/" in url else "/".join(url.split("/")[:3]) + "/"
                r = self._img_http.get(url, timeout=(15, 45), headers={"Referer": ref})
                ctype = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
                self._last_dl = time.time()
                if r.ok and ctype.startswith("image/") and len(r.content) > 500:
                    return r.content, ctype
                last = f"HTTP {r.status_code} {ctype} {len(r.content)} bytes"
                if r.status_code == 404:
                    break
            except requests.RequestException as e:
                self._last_dl = time.time()
                last = str(e)[:100]
            if attempt < len(waits):
                log.info("  photo download slow/refused by the supplier (%s) - waiting %d s, then retrying",
                         last[:60], waits[attempt])
                time.sleep(waits[attempt])
        log.warning("Photo could not be downloaded (%s): %s", last, url)
        return None, None

    def upload_images(self, urls):
        """Download the photos and upload them to Shopify. Returns {supplier url: Shopify upload url}
        for every photo that worked (failed ones are left out - the caller keeps the supplier link)."""
        if not hasattr(self, "_uploaded"):
            self._uploaded = {}
        todo = []
        for u in dict.fromkeys(urls):
            if u and u not in self._uploaded:
                data, mime = self._download(u)
                if data:
                    name = re.sub(r"[^A-Za-z0-9._-]+", "-", u.split("?")[0].rsplit("/", 1)[-1]) or "photo.jpg"
                    if "." not in name:
                        name += "." + mime.split("/")[-1]
                    todo.append((u, name, mime, data))
        for k in range(0, len(todo), 50):
            chunk = todo[k:k + 50]
            d = self.gql("mutation($input: [StagedUploadInput!]!) { stagedUploadsCreate(input: $input) { "
                         "stagedTargets { url resourceUrl parameters { name value } } userErrors { field message } } }",
                         {"input": [{"resource": "IMAGE", "filename": name, "mimeType": mime, "httpMethod": "POST",
                                     "fileSize": str(len(data))} for _, name, mime, data in chunk]})
            res = d.get("stagedUploadsCreate") or {}
            if res.get("userErrors"):
                log.warning("Shopify photo upload refused: %s",
                            "; ".join(e["message"] for e in res["userErrors"])[:200])
                continue
            for (u, name, mime, data), t in zip(chunk, res.get("stagedTargets") or []):
                fields = {p["name"]: p["value"] for p in t.get("parameters") or []}
                for attempt in range(3):
                    try:
                        r = requests.post(t["url"], data=fields, files={"file": (name, data, mime)}, timeout=120)
                        if r.status_code in (200, 201, 204):
                            self._uploaded[u] = t["resourceUrl"]
                            break
                        err = f"HTTP {r.status_code}"
                    except requests.RequestException as e:
                        err = str(e)[:100]
                    time.sleep(3)
                else:
                    log.warning("Photo upload to Shopify failed (%s): %s", err, u)
        return {u: self._uploaded[u] for u in urls if u in self._uploaded}

    def _self_host_images(self, inp):
        """Replace the supplier photo links in a productSet input by photos uploaded to Shopify."""
        urls = [f["originalSource"] for f in inp.get("files") or [] if f.get("originalSource")]
        if not urls:
            return
        try:
            m = self.upload_images(urls)
        except ShopifyError as e:     # e.g. no permission for uploads: keep the links (old behaviour)
            log.warning("Photo upload not possible (%s) - Shopify will download the photos itself", str(e)[:120])
            return
        for f in inp.get("files") or []:
            f["originalSource"] = m.get(f["originalSource"], f["originalSource"])
        for v in inp.get("variants") or []:
            if v.get("file"):
                v["file"]["originalSource"] = m.get(v["file"]["originalSource"], v["file"]["originalSource"])
        if len(m) < len(set(urls)):
            log.info("  %d of %d photos uploaded; the rest are left as links", len(m), len(set(urls)))

    def product_input_hosted(self, p):
        inp = self.product_input(p)
        if p.supplier in config.SHOPIFY_UPLOAD_IMAGES_FOR or "all" in config.SHOPIFY_UPLOAD_IMAGES_FOR:
            # Flair limits bursts (1.5 s between photos); other suppliers only need a short pause
            self.photo_pause = config.PHOTO_DOWNLOAD_PAUSE if p.supplier == "flair" else min(config.PHOTO_DOWNLOAD_PAUSE, 0.3)
            self._self_host_images(inp)
        return inp

    def create_products(self, products):
        """Create up to SHOPIFY_BATCH_SIZE products (ACTIVE or DRAFT) in ONE API call (one aliased productSet per product).
        Products already in Shopify are linked, not created again.
        Returns [(product_id or None, note or error text)] in the same order."""
        results = [None] * len(products)
        existing = self.find_existing_many(products)
        todo = []
        for i, (p, pid) in enumerate(zip(products, existing)):
            if pid:
                results[i] = (pid, "already in Shopify - linked")
            else:
                try:
                    todo.append((i, self.product_input_hosted(p)))
                except ShopifyError as e:
                    results[i] = (None, f"ERROR: {e}")
        self._create_inputs(todo, results)
        return results

    def _create_inputs(self, todo, results, photo_retry=0):
        # LAST SAFETY CHECK before anything reaches Shopify: a product with any variant without a price above
        # £0 is never created (UK legal risk) - whatever the caller did
        safe = []
        for i, inp in todo:
            bad = [v for v in inp.get("variants") or [{}] if not _price_ok(v.get("price"))]
            if bad or not inp.get("variants"):
                log.error("NOT listed (no price above £0 for %d variant(s)): %s", len(bad) or 1,
                          (inp.get("title") or "")[:80])
                results[i] = (None, "NO PRICE - not listed")
            else:
                safe.append((i, inp))
        todo = safe
        if not todo:
            return
        defs = ", ".join(f"$i{n}: ProductSetInput!" for n in range(len(todo)))
        body = " ".join(f"p{n}: productSet(synchronous: true, input: $i{n}) "
                        f"{{ product {{ id }} userErrors {{ field message code }} }}" for n in range(len(todo)))
        try:
            d = self.gql(f"mutation({defs}) {{ {body} }}", {f"i{n}": inp for n, (_, inp) in enumerate(todo)})
        except ShopifyError as e:
            if len(todo) > 1 and re.search(r"cost|complex|too large|exceed|timeout|HTTP 5", str(e), re.I):
                half = len(todo) // 2   # batch too big for one call: split it in two and try again
                log.warning("Batch of %d too big for one call (%s) - sending as 2 calls", len(todo), str(e)[:80])
                self._create_inputs(todo[:half], results)
                self._create_inputs(todo[half:], results)
                return
            raise
        again = []
        for n, (i, inp) in enumerate(todo):
            res = d.get(f"p{n}") or {}
            errs = res.get("userErrors") or []
            if errs and photo_retry < 3 and not (res.get("product") or {}).get("id"):
                removed = _drop_bad_files(inp, errs)
                if removed:          # a bad photo link: list the product without that photo
                    log.warning("  %d photo link(s) refused by Shopify (%s) - listing '%s' without them", removed,
                                errs[0].get("message", "")[:60], (inp.get("title") or "")[:60])
                    again.append((i, inp))
                    continue
            if errs or not (res.get("product") or {}).get("id"):
                msg = "; ".join(f"{'.'.join(map(str, e.get('field') or []))}: {e['message']}" for e in errs)
                results[i] = (None, f"ERROR: {msg or 'no product returned'}"[:500])
            else:
                results[i] = (res["product"]["id"], "listed")
        self.publish([results[i][0] for i, _ in todo if results[i] and results[i][0]])
        if again:
            self._create_inputs(again, results, photo_retry + 1)

    def activate(self, product_ids):
        """Set products to ACTIVE (one API call per 20) and publish them to the sales channels.
        Returns the number activated."""
        done = 0
        for k in range(0, len(product_ids), 20):
            chunk = product_ids[k:k + 20]
            body = " ".join(f"p{n}: productUpdate(product: {{id: $id{n}, status: ACTIVE}}) "
                            f"{{ product {{ id status }} userErrors {{ field message }} }}" for n in range(len(chunk)))
            defs = ", ".join(f"$id{n}: ID!" for n in range(len(chunk)))
            d = self.gql(f"mutation({defs}) {{ {body} }}", {f"id{n}": pid for n, pid in enumerate(chunk)})
            ok = []
            for n, pid in enumerate(chunk):
                res = d.get(f"p{n}") or {}
                if res.get("userErrors"):
                    log.warning("Could not activate %s: %s", pid, "; ".join(e["message"] for e in res["userErrors"]))
                else:
                    ok.append(pid)
            done += len(ok)
            self.publish(ok)
        return done

    def find_products(self, query):
        """All products matching a Shopify search query, e.g. status:draft AND vendor:'Julian Bowen'."""
        out, after = [], None
        while True:
            d = self.gql("query($q: String!, $after: String) { products(first: 250, query: $q, after: $after) { "
                         "nodes { id title handle status vendor createdAt } pageInfo { hasNextPage endCursor } } }",
                         {"q": query, "after": after})
            page = d.get("products") or {}
            out += page.get("nodes") or []
            if not (page.get("pageInfo") or {}).get("hasNextPage"):
                return out
            after = page["pageInfo"]["endCursor"]

    def delete_products(self, product_ids):
        """PERMANENTLY delete products (20 per API call). Returns the list of deleted IDs."""
        deleted = []
        for k in range(0, len(product_ids), 20):
            chunk = product_ids[k:k + 20]
            body = " ".join(f"p{n}: productDelete(input: {{id: $id{n}}}) {{ deletedProductId userErrors {{ message }} }}"
                            for n in range(len(chunk)))
            defs = ", ".join(f"$id{n}: ID!" for n in range(len(chunk)))
            d = self.gql(f"mutation({defs}) {{ {body} }}", {f"id{n}": pid for n, pid in enumerate(chunk)})
            for n, pid in enumerate(chunk):
                res = d.get(f"p{n}") or {}
                if res.get("deletedProductId"):
                    deleted.append(pid)
                else:
                    log.warning("Could not delete %s: %s", pid,
                                "; ".join(e["message"] for e in res.get("userErrors") or []) or "unknown error")
        return deleted

    def attach_variant_images(self, product_id, images_by_sku):
        """Attach the right photo to each variant of an EXISTING product: the photo must already be one of the
        product's photos (matched by file name). Returns the number of variants that got a photo."""
        d = self.gql("query($id: ID!) { product(id: $id) { media(first: 250) { nodes { id "
                     "... on MediaImage { image { url } } } } variants(first: 250) { nodes { id sku "
                     "media(first: 1) { nodes { id } } } } } }", {"id": product_id})
        prod = d.get("product") or {}
        media = []
        for m in (prod.get("media") or {}).get("nodes") or []:
            url = ((m.get("image") or {}).get("url") or "").split("?")[0]
            if url:
                media.append((m["id"], url.rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()))
        links = []
        for v in (prod.get("variants") or {}).get("nodes") or []:
            src = images_by_sku.get((v.get("sku") or "").strip().lower())
            if not src or ((v.get("media") or {}).get("nodes")):
                continue            # no photo for this variant, or it already has one
            stem = src.split("?")[0].rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()
            hit = next((mid for mid, name in media if name == stem), None) or \
                next((mid for mid, name in media if name.startswith(stem)), None)
            if hit:
                links.append({"variantId": v["id"], "mediaIds": [hit]})
        if not links:
            return 0
        d = self.gql("mutation($p: ID!, $m: [ProductVariantAppendMediaInput!]!) { "
                     "productVariantAppendMedia(productId: $p, variantMedia: $m) { userErrors { field message } } }",
                     {"p": product_id, "m": links})
        errs = (d.get("productVariantAppendMedia") or {}).get("userErrors") or []
        if errs:
            log.warning("Variant photos for %s: %s", product_id, "; ".join(e["message"] for e in errs)[:300])
            return 0
        return len(links)

    def _remove_failed_media(self, product_id, media_ids):
        """Remove failed photos from a product. fileDelete needs the write_files permission; without it the
        product-media removal (write_products) is tried; if both are refused the failed photos stay (the good
        photos are still added) - they can be removed by hand in Shopify."""
        if getattr(self, "_no_media_delete", False):
            return False
        try:
            self.gql("mutation($ids: [ID!]!) { fileDelete(fileIds: $ids) { deletedFileIds userErrors { message } } }",
                     {"ids": media_ids})
            return True
        except ShopifyError as e:
            first = str(e)[:120]
        try:
            d = self.gql("mutation($p: ID!, $m: [ID!]!) { productDeleteMedia(productId: $p, mediaIds: $m) { "
                         "deletedMediaIds mediaUserErrors { message } } }", {"p": product_id, "m": media_ids})
            if not ((d.get("productDeleteMedia") or {}).get("mediaUserErrors")):
                return True
        except ShopifyError:
            pass
        self._no_media_delete = True
        log.info("Failed photos can't be removed by the program (%s) - the photos are added again anyway; the "
                 "failed ones can be deleted by hand in Shopify (or add the write_files permission to the app)",
                 first)
        return False

    # ---- webhook subscriptions (Stage 4) - only changed by the 'webhooks' command, on the owner's request
    def webhook_subscriptions(self):
        try:
            d = self.gql("{ webhookSubscriptions(first: 100) { nodes { id topic uri createdAt } } }")
            return [{"id": n["id"], "topic": n["topic"], "url": n.get("uri") or "", "created": n.get("createdAt")}
                    for n in (d.get("webhookSubscriptions") or {}).get("nodes") or []]
        except ShopifyError as e:
            if "uri" not in str(e):
                raise
        d = self.gql("{ webhookSubscriptions(first: 100) { nodes { id topic createdAt "
                     "endpoint { ... on WebhookHttpEndpoint { callbackUrl } } } } }")
        return [{"id": n["id"], "topic": n["topic"], "url": (n.get("endpoint") or {}).get("callbackUrl") or "",
                 "created": n.get("createdAt")} for n in (d.get("webhookSubscriptions") or {}).get("nodes") or []]

    def create_webhook(self, topic, url):
        """topic like ORDERS_CREATE. Returns (id, error)."""
        for field in ("uri", "callbackUrl"):
            try:
                d = self.gql("mutation($t: WebhookSubscriptionTopic!, $s: WebhookSubscriptionInput!) { "
                             "webhookSubscriptionCreate(topic: $t, webhookSubscription: $s) { "
                             "webhookSubscription { id } userErrors { field message } } }",
                             {"t": topic, "s": {field: url, "format": "JSON"}})
            except ShopifyError as e:
                if field == "uri" and "uri" in str(e):
                    continue          # older API: the address field is called callbackUrl
                return None, str(e)[:300]
            r = d.get("webhookSubscriptionCreate") or {}
            if r.get("userErrors"):
                return None, "; ".join(x["message"] for x in r["userErrors"])
            return (r.get("webhookSubscription") or {}).get("id"), None
        return None, "not created"

    def delete_webhook(self, sub_id):
        gid = sub_id if sub_id.startswith("gid://") else f"gid://shopify/WebhookSubscription/{sub_id}"
        d = self.gql("mutation($id: ID!) { webhookSubscriptionDelete(id: $id) { deletedWebhookSubscriptionId "
                     "userErrors { message } } }", {"id": gid})
        r = d.get("webhookSubscriptionDelete") or {}
        if r.get("userErrors"):
            raise ShopifyError("; ".join(x["message"] for x in r["userErrors"]))
        return r.get("deletedWebhookSubscriptionId")

    def repair_media(self, product_id, image_urls, images_by_sku=None):
        """Fix photos Shopify could not download ("Media processing failed"): remove the failed ones and add
        the missing photos again (for Flair from the original-size file instead of the resized cache file),
        then give variants without a photo their own photo. Returns (fixed, still_processing)."""
        images_by_sku = images_by_sku or {}
        d = self.gql("query($id: ID!) { product(id: $id) { title media(first: 250) { nodes { id status "
                     "... on MediaImage { image { url } } } } variants(first: 250) { nodes { id sku "
                     "media(first: 1) { nodes { id } } } } } }", {"id": product_id})
        prod = d.get("product") or {}
        nodes = (prod.get("media") or {}).get("nodes") or []
        failed = [m["id"] for m in nodes if m.get("status") == "FAILED"]
        processing = sum(1 for m in nodes if m.get("status") in ("PROCESSING", "UPLOADED"))
        if not failed:
            return 0, processing

        def stem(u):
            return u.split("?")[0].rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()
        have = [stem((m.get("image") or {}).get("url") or "") for m in nodes if m.get("status") != "FAILED"]
        have = [h for h in have if h]
        missing = [u for u in dict.fromkeys(list(image_urls) + list(images_by_sku.values()))
                   if u and not any(h == stem(u) or h.startswith(stem(u)) for h in have)]
        self._remove_failed_media(product_id, failed)
        if not missing:
            return len(failed), processing

        def alt_url(u):   # Flair/Magento: the original file instead of the resized cache copy
            return re.sub(r"/media/catalog/product/cache/[0-9a-f]+/", "/media/catalog/product/", u)
        src = {u: alt_url(u) for u in missing}
        try:      # upload the files ourselves (original first, the link as it was second)
            up = self.upload_images(list(src.values()) + [u for u in missing if src[u] != u])
            src = {u: up.get(src[u]) or up.get(u) or src[u] for u in missing}
        except ShopifyError as e:
            log.warning("Photo upload not possible (%s) - Shopify will download the photos itself", str(e)[:120])
        title = (prod.get("title") or "")[:500]
        media = [{"originalSource": src[u], "mediaContentType": "IMAGE", "alt": title} for u in missing]
        var_links = []
        for v in (prod.get("variants") or {}).get("nodes") or []:
            u = images_by_sku.get((v.get("sku") or "").strip().lower())
            if u in src and not ((v.get("media") or {}).get("nodes")):
                var_links.append({"id": v["id"], "mediaSrc": [src[u]]})
        if var_links:
            r = self.gql("mutation($p: ID!, $m: [CreateMediaInput!], $v: [ProductVariantsBulkInput!]!) { "
                         "productVariantsBulkUpdate(productId: $p, media: $m, variants: $v) { "
                         "userErrors { field message } } }", {"p": product_id, "m": media, "v": var_links})
            errs = (r.get("productVariantsBulkUpdate") or {}).get("userErrors") or []
        else:
            r = self.gql("mutation($p: ProductUpdateInput!, $m: [CreateMediaInput!]) { "
                         "productUpdate(product: $p, media: $m) { userErrors { field message } } }",
                         {"p": {"id": product_id}, "m": media})
            errs = (r.get("productUpdate") or {}).get("userErrors") or []
        if errs:
            log.warning("Photo repair for %s: %s", product_id, "; ".join(e["message"] for e in errs)[:300])
            return 0, processing
        return len(missing), processing

    # ---- ACTIVE products must also be published to a sales channel to be seen in the store
    def publications(self):
        if getattr(self, "_pubs", None) is None:
            self._pubs = []
            if config.SHOPIFY_PRODUCT_STATUS != "ACTIVE" or not config.SHOPIFY_PUBLISH_CHANNELS:
                return self._pubs
            try:
                q = "{ publications(first: 50) { nodes { id name app { handle title } } } }"
                try:
                    d = self.gql(q)
                except ShopifyError as e:
                    if re.search(r"access|denied|scope|permission", str(e), re.I):
                        if not self.uses_client_credentials:
                            raise
                        # the saved token may be older than newly added app permissions: get a fresh token once
                        log.info("No permission with the saved token - asking Shopify for a fresh token (new app "
                                 "permissions are only in new tokens)")
                        self.token = self._client_credentials_token()
                        d = self.gql(q)
                    else:      # old "name"/"app" fields removed by Shopify: read the channel apps of the catalogs
                        d = self.gql("{ publications(first: 50, catalogType: APP) { nodes { id catalog { title "
                                     "... on AppCatalog { apps(first: 1) { nodes { handle title } } } } } } }")
                        for n in (d.get("publications") or {}).get("nodes") or []:
                            app = (((n.get("catalog") or {}).get("apps") or {}).get("nodes") or [{}])[0]
                            n["app"], n["name"] = app, app.get("title") or (n.get("catalog") or {}).get("title")
                nodes = (d.get("publications") or {}).get("nodes") or []
                names = {n["id"]: (n.get("name") or (n.get("app") or {}).get("title") or "").strip() for n in nodes}
                handles = {n["id"]: ((n.get("app") or {}).get("handle") or "").strip().lower() for n in nodes}
                wanted = [c.lower() for c in config.SHOPIFY_PUBLISH_CHANNELS]
                wanted_handles = {w.replace(" ", "_") for w in wanted}          # "online store" -> online_store
                self._pubs = [pid for pid, nm in names.items()
                              if "all" in wanted or nm.lower() in wanted or handles.get(pid) in wanted_handles
                              or pid in config.SHOPIFY_PUBLISH_CHANNELS
                              or pid.rsplit("/", 1)[-1] in config.SHOPIFY_PUBLISH_CHANNELS]
                log.info("Sales channels in the store: %s", "; ".join(f"{nm} ({pid.rsplit('/', 1)[-1]})"
                                                                 for pid, nm in names.items()))
                if not self._pubs:
                    log.warning("Sales channel %s not found in Shopify (found: %s) - products are ACTIVE but not "
                                "published; set SHOPIFY_PUBLISH_CHANNELS in .env",
                                ", ".join(config.SHOPIFY_PUBLISH_CHANNELS),
                                ", ".join(names.values()) or "none")
                else:
                    log.info("Publishing new products to: %s", ", ".join(config.SHOPIFY_PUBLISH_CHANNELS))
            except ShopifyError as e:
                log.error("CANNOT PUBLISH TO THE ONLINE STORE: the Shopify app has no permission to read the sales "
                          "channels (%s). Add the read_publications + write_publications scopes to the app, release "
                          "it, empty 'access token.txt', then run: python main.py activate all", str(e)[:120])
        return self._pubs

    def publish(self, product_ids):
        """Publish new products to the sales channels (ONE API call for the whole batch)."""
        pubs = self.publications()
        if not product_ids or not pubs:
            return
        body = " ".join(f"p{n}: publishablePublish(id: $id{n}, input: $pub) {{ userErrors {{ field message }} }}"
                        for n in range(len(product_ids)))
        defs = ", ".join([f"$id{n}: ID!" for n in range(len(product_ids))] + ["$pub: [PublicationInput!]!"])
        variables = {f"id{n}": pid for n, pid in enumerate(product_ids)}
        variables["pub"] = [{"publicationId": p} for p in pubs]
        try:
            d = self.gql(f"mutation({defs}) {{ {body} }}", variables)
            errs = [e["message"] for n in range(len(product_ids)) for e in (d.get(f"p{n}") or {}).get("userErrors") or []]
            if errs:
                log.warning("Publishing: %s", "; ".join(sorted(set(errs)))[:300])
            else:
                log.info("Published %d products to %s", len(product_ids), ", ".join(config.SHOPIFY_PUBLISH_CHANNELS))
        except ShopifyError as e:
            log.warning("Could not publish to the Online Store (%s) - give the Shopify app the write_publications "
                        "scope", str(e)[:120])

    def create_product(self, p):
        """Create one product (SHOPIFY_PRODUCT_STATUS). Returns (product_id, note). Raises ShopifyError on failure."""
        existing = self.find_existing(p)
        if existing:
            return existing, "already in Shopify - linked"
        m = """mutation($input: ProductSetInput!) {
                 productSet(synchronous: true, input: $input) {
                   product { id }
                   userErrors { field message code }
                 } }"""
        res = self.gql(m, {"input": self.product_input_hosted(p)})["productSet"]
        if res["userErrors"]:
            raise ShopifyError("; ".join(f"{'.'.join(map(str, e.get('field') or []))}: {e['message']}"
                                         for e in res["userErrors"])[:500])
        self.publish([res["product"]["id"]])
        return res["product"]["id"], "listed"

    # ------------------------------------------------------------------ step 2: stock + price
    def product_variants(self, product_id):
        q = """query($id: ID!, $loc: ID!) { product(id: $id) { id status
                 variants(first: 250) { nodes { id sku price compareAtPrice selectedOptions { name value }
                   inventoryItem { id tracked unitCost { amount }
                     inventoryLevel(locationId: $loc) { quantities(names: ["available"]) { quantity } } } } } } }"""
        d = self.gql(q, {"id": product_id, "loc": self.location_id()})
        return d["product"]

    def update_variants(self, product_id, updates):
        """updates: [{"id", "price"?, "compareAtPrice"?, "inventoryItem"?}]"""
        for u in updates:                     # never send a £0 / missing price (the old price stays)
            if "price" in u and not _price_ok(u["price"]):
                log.error("Price update to '%s' refused for %s - the old price stays", u["price"], product_id)
                u.pop("price")
        updates = [u for u in updates if len(u) > 1]
        if not updates:
            return
        m = """mutation($pid: ID!, $v: [ProductVariantsBulkInput!]!) {
                 productVariantsBulkUpdate(productId: $pid, variants: $v) { userErrors { field message } } }"""
        res = self.gql(m, {"pid": product_id, "v": updates})["productVariantsBulkUpdate"]
        if res["userErrors"]:
            raise ShopifyError(f"price update: {res['userErrors']}")

    def activate_inventory(self, inventory_item_id):
        m = """mutation($item: ID!, $loc: ID!) { inventoryActivate(inventoryItemId: $item, locationId: $loc) {
                 userErrors { field message } } }"""
        self.gql(m, {"item": inventory_item_id, "loc": self.location_id()})

    def set_quantities(self, items, note=""):
        """items: [(inventory_item_id, new_qty, current_qty_or_None)]"""
        if not items:
            return
        m = """mutation($input: InventorySetQuantitiesInput!, $key: String!) {
                 inventorySetQuantities(input: $input) @idempotent(key: $key) { userErrors { code field message } } }"""
        inp = {"name": "available", "reason": "correction",
               "referenceDocumentUri": f"supplier-sync://{note or 'stock'}",
               "quantities": [{"inventoryItemId": i, "locationId": self.location_id(), "quantity": int(q),
                               "changeFromQuantity": cur} for i, q, cur in items]}
        res = self.gql(m, {"input": inp, "key": str(uuid.uuid4())})["inventorySetQuantities"]
        if res["userErrors"]:
            raise ShopifyError(f"stock update: {res['userErrors']}")
