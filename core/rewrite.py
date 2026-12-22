"""AI description rewrite (Claude API) for NEW listings.

For the suppliers in AI_REWRITE_SUPPLIERS (default: flair) the supplier's description is rewritten once, just
before the product is listed in Shopify, so it reads as the store's own listing: no supplier / wholesaler / trade
wording, every product fact kept. The original is kept in the column description_original (a filled column =
already rewritten, never sent again). Products already listed are not touched.

If the API can't be reached the product waits (not listed) and is tried again on the next run; without an API key
the feature is off and products are listed with the supplier's text, as before.
"""
import html
import json
import logging
import re
import time

import requests

import config

log = logging.getLogger("rewrite")
API_URL = "https://api.anthropic.com/v1/messages"


class RewriteError(Exception):
    pass


_broken = {}      # a non-retryable API error (wrong key, wrong model): no more calls this run


def wanted(supplier):
    """On/off per supplier: the admin panel switch (database); the first default comes from AI_REWRITE_SUPPLIERS."""
    from core import control
    return bool(control.settings((supplier or "").lower()).get("ai_rewrite"))


def enabled():
    return bool(config.ANTHROPIC_API_KEY)


def _system():
    s = f"""You write product descriptions for {config.STORE_NAME}, a UK furniture and bed retailer based in Glasgow \
that sells and delivers across the UK. You get a description copied from a wholesale supplier's trade website. \
Rewrite it so it reads as {config.STORE_NAME}'s own product page, written for home shoppers.

Rules:
- Remove everything that is about the supplier or the trade: the supplier's company name and website, wholesale, \
trade accounts, trade or RRP prices, account managers, "contact us / your rep", minimum orders, dropshipping, \
stock levels, lead times, delivery promises and returns terms.
- Brand and range names that are part of the product's name may stay.
- Keep EVERY product fact exactly as given: dimensions, materials, colours, sizes, features, weight limits, \
assembly and care notes. Never invent or guess facts, certifications or guarantees.
- British English, friendly and clear, no exaggerated claims. Similar length to the original, never padded.
- Simple HTML only: <p>, <ul>, <li>, <strong>. No headings, no tables, no links, no images, no prices.
- Don't add a specifications table (the shop adds one).
Answer with JSON only, no other text: {{"html": "<the new description>", "meta": "<SEO meta description, \
max 155 characters, no prices>"}}"""
    if config.AI_REWRITE_EXTRA:
        s += f"\n\nAlso: {config.AI_REWRITE_EXTRA}"
    return s


def _call(text):
    body = {"model": config.AI_REWRITE_MODEL, "max_tokens": 2500, "system": _system(),
            "messages": [{"role": "user", "content": text}]}
    headers = {"x-api-key": config.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01",
               "content-type": "application/json"}
    last = ""
    for wait in (0, 5, 20, 60):
        if wait:
            time.sleep(wait)
        try:
            r = requests.post(API_URL, headers=headers, json=body, timeout=(15, 120))
        except requests.RequestException as e:
            last = str(e)[:200]
            continue
        if r.status_code in (429, 500, 502, 503, 504, 529):
            last = f"HTTP {r.status_code}"
            continue
        if r.status_code != 200:
            _broken["why"] = f"Claude API HTTP {r.status_code}: {r.text[:300]}"
            raise RewriteError(_broken["why"])
        data = r.json()
        return "".join(b.get("text", "") for b in data.get("content") or [] if b.get("type") == "text")
    raise RewriteError(f"Claude API not reachable ({last})")


_ALLOWED = re.compile(r"</?(p|ul|ol|li|strong|b|em|i|br)\s*/?>", re.I)


def _clean_html(h):
    """Keep only the simple tags we asked for."""
    h = re.sub(r"<(script|style)\b.*?</\1\s*>", "", h or "", flags=re.S | re.I)
    return re.sub(r"<[^>]+>", lambda m: m.group(0) if _ALLOWED.fullmatch(m.group(0)) else "", h or "").strip()


def rewrite(p):
    """Returns (html, plain_text, meta) for product p. Raises RewriteError."""
    if _broken:
        raise RewriteError(_broken["why"])
    original = "\n\n".join(x for x in [p.short_description, p.description or p.description_text] if x)
    if not original.strip():
        raise RewriteError("no description to rewrite")
    prompt = f"Product: {p.title}\n\nSupplier description (HTML or text):\n{original[:20000]}"
    out = _call(prompt).strip()
    m = re.search(r"\{.*\}", out, re.S)
    try:
        data = json.loads(m.group(0) if m else out)
    except ValueError:
        raise RewriteError("unexpected answer from Claude (not JSON)")
    new_html = _clean_html(data.get("html"))
    if len(re.sub(r"<[^>]+>", "", new_html).strip()) < 20:
        raise RewriteError("rewritten description is empty")
    text = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", new_html))).strip()
    meta = re.sub(r"\s+", " ", str(data.get("meta") or "")).strip()[:160]
    return new_html, text, meta
