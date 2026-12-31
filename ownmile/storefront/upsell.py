"""Post-purchase product recommendations for the tracking page.

Data comes only from the local catalog snapshot written by ``upsell_catalog.py``. The store configuration names the
products (curated mode), or Shopify metafields do; both render the same localized cards. The block is opt-in per store
(``show_upsell``) and never raises: any problem means the page renders without it.
"""

from datetime import datetime, UTC
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from functools import cache
from html import escape
import json
import os
from pathlib import Path
import re
from urllib.parse import quote, urlsplit

from ownmile.tracking.i18n import section
from ownmile.tracking import db
from ownmile.operations.tracking_settings import safe_url
from ownmile.tracking.public_timeline import shipment_milestones


ASSETS = Path(__file__).resolve().parents[1] / "assets"
DEFAULT_DIR = db.STATE_DIR / "upsell"
MAX_AGE_SECONDS = 36 * 3600
HANDLE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
# Shown only while the order is on its way or arrived; never next to a failed delivery, return or incident.
ELIGIBLE_STATES = {"pending", "info_received", "picked_up", "in_transit", "customs_processing",
                   "customs_cleared", "out_for_delivery", "available_for_pickup", "delivered"}
# ISO 4217 currencies without a minor unit.
ZERO_DECIMAL = {"BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG", "RWF", "UGX", "VND", "VUV", "XAF",
                "XOF", "XPF"}

# CARDS is the largest and default card count; the rest tunes the metafield ranking in suggest().
CARDS, MAX_PER_CATEGORY, ROTATION, WINDOW, TREND_BONUS = 4, 3, 20, 8, 0.1


def suggest(basket, lists, trend, products, seed):
    """Rank suggestions for the purchased handles.

    Every purchased product's list adds 1/(position+1) to each candidate, so a product suggested by several
    purchases rises; trending products get a small bonus. Purchased and unbuyable products are skipped, at most
    three per Shopify product type come first (products without a type are not limited), and the trend (rotated by order number) fills the remaining places.
    When no purchase has its own list, the places after the first rotate by order number as well.
    """
    scores = {}
    for handle in basket:
        for position, candidate in enumerate(lists.get(handle, ())):
            scores[candidate] = scores.get(candidate, 0) + 1 / (position + 1)
    for position, candidate in enumerate(trend):
        if candidate in scores:
            scores[candidate] += TREND_BONUS / (position + 3)
    ranked = sorted(scores, key=lambda candidate: -scores[candidate])  # stable: list order breaks ties
    start = seed % ROTATION
    pool = trend[start:ROTATION] + trend[:start] + trend[ROTATION:]
    chosen, skipped, per_category, seen = [], [], {}, set(basket)
    for candidate in ranked + pool:
        if candidate in seen or candidate not in products:
            continue
        seen.add(candidate)
        kind = products[candidate].get("category")
        if kind and per_category.get(kind, 0) >= MAX_PER_CATEGORY:
            skipped.append(candidate)
            continue
        per_category[kind] = per_category.get(kind, 0) + 1
        chosen.append(candidate)
        if len(chosen) >= 12:
            break
    result = chosen + skipped
    if not any(handle in lists for handle in basket):
        window = result[1:1 + WINDOW]
        turn = seed % max(1, len(window))
        result = result[:1] + window[turn:] + window[:turn] + result[1 + WINDOW:]
    return result


_cache = {}


def load_catalog(shop, *, config=None, directory=None, now=None):
    """Return the store's snapshot, or None when it is missing, malformed or too old."""
    path = Path(directory or os.environ.get("TRACKER_UPSELL_DIR") or DEFAULT_DIR) / f"{shop}.json"
    try:
        info = path.stat()
        stamp = (info.st_mtime_ns, info.st_size, info.st_ino)  # the job replaces the file atomically
        cached = _cache.get(path)
        if not cached or cached[0] != stamp:
            catalog = json.loads(path.read_text(encoding="utf-8"))
            generated = datetime.strptime(catalog["generated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
            products = {
                handle: product for handle, product in catalog["products"].items()
                if HANDLE.fullmatch(handle) and isinstance(product.get("title"), str)
                and urlsplit(product.get("image", "")).scheme == "https"
                and urlsplit(product["image"]).netloc == "cdn.shopify.com"
                and Decimal(product["price"]) > 0
            }
            lists = {owner: [h for h in names if isinstance(h, str)] for owner, names in catalog["lists"].items()
                     if isinstance(names, list)}
            trend = [h for h in catalog["trend"] if isinstance(h, str)]
            cached = (stamp, generated, {"lists": lists, "trend": trend, "products": products,
                                         "currency": catalog.get("currency"), "source": catalog.get("source")})
            _cache[path] = cached
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
        return None
    moment = now or datetime.now(UTC)
    if (moment - cached[1]).total_seconds() > MAX_AGE_SECONDS:
        return None
    snapshot = cached[2]
    if config is not None:
        # Never reuse a previous store selection after the merchant changes modes or product rules.
        curated = is_curated(config)
        if snapshot["source"] != ("curated" if curated else "metafields"):
            return None
        if curated and (snapshot["trend"] != config.get("handles", []) or
                        snapshot["lists"] != config.get("recommendations", {})):
            return None
    return snapshot


def _unit(currency):
    return Decimal(1) if currency in ZERO_DECIMAL else Decimal("0.01")


def _money(value, currency):
    return f"{value.quantize(_unit(currency), rounding=ROUND_HALF_UP)} {currency}"


def discounted(price, percent, currency):
    """Price after a percentage code. Shopify checkout rounds the discount DOWN to the smallest currency unit
    (e.g. 34.99 with 10% off -> 3.49 off -> 31.50)."""
    price = Decimal(price)
    off = (price * Decimal(percent) / 100).quantize(_unit(currency), rounding=ROUND_DOWN)
    return price - off


@cache
def css():
    return (ASSETS / "upsell.css").read_text(encoding="utf-8")


HEADINGS = section("upsell")


def _card(product, handle, config, currency):
    store = config["store_url"].rstrip("/")
    code = quote(config.get("code", ""), safe="")
    path = f"/products/{handle}"
    if re.fullmatch(r"[1-9][0-9]{0,19}", product.get("variant", "")):
        path += "?variant=" + product["variant"]
    href = escape(f"{store}/discount/{code}?redirect={quote(path, safe='/')}" if code else store + path, quote=True)
    percent = config.get("percent", 0)
    image = escape(product["image"] + ("&" if "?" in product["image"] else "?") + "width=400", quote=True)
    price = Decimal(product["price"])
    badge = f'<span class="badge">-{percent}%</span>' if percent else ""
    prices = f'<span class="new">{_money(discounted(price, percent, currency), currency)}</span>'
    if percent:
        prices += f'<s>{_money(price, currency)}</s>'
    return (f'<li><a href="{href}" rel="noreferrer"><span class="img"><img src="{image}" alt="" loading="lazy" '
            f'referrerpolicy="no-referrer">{badge}</span>'
            f'<span class="nm">{escape(product["title"])}</span>'
            f'<span class="pr">{prices}</span></a></li>')


def is_curated(config):
    return "handles" in config or "recommendations" in config


def _curated(catalog, basket, config):
    """Keep the merchant's order: pinned products, then rules for the purchase, then the store-wide list."""
    candidates = config.get("picks", []) + [h for owner in basket for h in catalog["lists"].get(owner, ())]
    return [h for h in dict.fromkeys(candidates + catalog["trend"])
            if h not in basket and h in catalog["products"]]


def render_block(catalog, basket, seed, config, lang):
    store = safe_url(config["store_url"])
    if not store or urlsplit(store).query or urlsplit(store).fragment:
        return ""
    percent = config.get("percent", 0)
    if type(percent) is not int or not 0 <= percent < 100 or bool(config.get("code")) != bool(percent):
        return ""
    count, currency = config.get("limit", CARDS), catalog.get("currency") or ""
    if not 1 <= count <= CARDS or not re.fullmatch("[A-Z]{3}", currency):
        return ""
    if is_curated(config):
        handles = _curated(catalog, basket, config)
    else:
        handles = suggest(basket, catalog["lists"], catalog["trend"], catalog["products"], seed)
    if not handles:
        return ""
    heading = escape(config.get("heading", {}).get(lang) or HEADINGS.get(lang, HEADINGS["en"]))
    cards = "".join(_card(catalog["products"][handle], handle, config, currency) for handle in handles[:count])
    return (f'<section class="portal-upsell selection" aria-label="{heading}">'
            f'<div class="sub"><h3>{heading}</h3></div><ul class="g" role="list">{cards}</ul></section>')


def _handle(url):
    parts = urlsplit(url or "").path.rstrip("/").split("/")
    return parts[-1] if len(parts) >= 3 and parts[-2] == "products" and HANDLE.fullmatch(parts[-1]) else None


def _seed(order_name, numbers):
    digits = re.sub(r"[^0-9]", "", order_name or "")
    if digits:
        return int(digits[-9:])
    return sum(ord(char) for number in numbers for char in number)


def block(conn, shop, rows, settings, lang, *, order_name=None, directory=None,
          parcel_states=None, parcel_products=None):
    """Return the block for authorized parcels, or "" when it is off, ineligible or anything fails."""
    try:
        config = settings.get("upsell") or {}
        allowed_langs = config.get("languages")
        if allowed_langs and lang not in allowed_langs:
            return ""
        if not settings.get("show_upsell") or not config.get("store_url"):
            return ""
        parcels = [row for row in rows if row["number"]]
        if not parcels:
            return ""
        for row in parcels:
            num = row["number"]
            if parcel_states is not None and num in parcel_states:
                state = parcel_states[num]
            else:
                state, _ = shipment_milestones(row["events"], row["status"], settings)
            if state not in ELIGIBLE_STATES:
                return ""
        catalog = load_catalog(shop, config=config, directory=directory)
        if not catalog:
            return ""
        basket = []
        for row in parcels:
            num = row["number"]
            if parcel_products is not None and num in parcel_products:
                products = parcel_products[num]
            else:
                products = db.shipment_products(conn, shop, num)
            for product in products:
                handle = _handle(product["product_url"])
                if handle and handle not in basket:
                    basket.append(handle)
        seed = 0
        if is_curated(config):
            headings = config.get("heading", {}) | {k: v for k, v in settings.get("upsell_headings", {}).items() if v}
            config = config | {"picks": settings.get("upsell_picks", []), "heading": headings}
        else:
            name = order_name or db.parcel_order_name(conn, shop, parcels[0]["number"])
            seed = _seed(name, [row["number"] for row in parcels])
        return render_block(catalog, basket, seed, config, lang)
    except Exception:  # noqa: BLE001 - a suggestion block must never break the tracking page
        return ""
