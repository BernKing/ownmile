"""Deploy one process for any explicitly configured set of merchant shops."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from ownmile.shopify_integration.shopify_sync import shop_domain
from ownmile.tracking.i18n import LANGUAGES

DEFAULT = [
    ("demo", "example-store.myshopify.com", "Demo Store", "en"),
]
HOST = re.compile(
    r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}"
)
RESERVED = {
    "analytics",
    "settings",
    "system",
    "healthz",
    "themes",
    "connect",
    "export",
    "detail",
    "shipments",
    "api",
    "proxy",
    "hooks",
    "estimate",
}

_FILE_CACHE: dict[str, tuple[tuple[int, int, int], list[dict]]] = {}


def load_entries(path=None) -> list[dict]:
    """Load validated store entries from JSON (stat-cached), or the built-in demo entry."""
    raw_path = path if path is not None else os.environ.get("TRACKER_STORES_FILE")
    if not raw_path:
        return [dict(code=c, shop=s, brand=b, lang=l) for c, s, b, l in DEFAULT]
    p = Path(raw_path)
    st = p.stat()
    stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
    key = str(p.resolve())
    cached = _FILE_CACHE.get(key)
    if cached and cached[0] == stamp:
        return cached[1]
    entries = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(entries, list) or not entries:
        raise ValueError("Configure at least one shop")
    _FILE_CACHE[key] = (stamp, entries)
    return entries


def load(path=None, *, include_languages=False):
    entries = load_entries(path)
    stores, locales, hosts = {}, {}, {}
    domains = set()
    languages = {}
    for entry in entries:
        code, brand, lang = entry["code"], entry["brand"], entry["lang"]
        domain = shop_domain(entry["shop"])
        if (
            not re.fullmatch(r"[a-z][a-z0-9-]{0,38}", code)
            or code in RESERVED
            or code in stores
        ):
            raise ValueError("Invalid or duplicate store route")
        if (
            not isinstance(brand, str)
            or not 1 <= len(brand.strip()) <= 100
            or lang not in LANGUAGES
            or domain in domains
        ):
            raise ValueError("Invalid store brand, language or domain")
        if "languages" in entry:
            choices = entry["languages"]
            if (not isinstance(choices, list) or lang not in choices
                    or any(not isinstance(key, str) or key not in LANGUAGES for key in choices)
                    or len(set(choices)) != len(choices)):
                raise ValueError("Store languages must be unique supported codes including the default")
            languages[code] = tuple(choices)
        stores[code], locales[code] = (domain, brand.strip()), lang
        domains.add(domain)
        if host := entry.get("tracking_host"):
            if not HOST.fullmatch(host) or host in hosts:
                raise ValueError("Invalid or duplicate tracking host")
            hosts[host] = code
    if include_languages:
        return stores, locales, hosts, languages
    return stores, locales, hosts


def tracking_pages(path=None) -> dict[str, str]:
    """Return {myshopify_domain: public_tracking_url} for all configured shops."""
    pages: dict[str, str] = {}
    for entry in load_entries(path):
        url = entry.get("tracking_url")
        if isinstance(url, str) and url.startswith("https://"):
            pages[shop_domain(entry["shop"])] = url.rstrip("/")
    return pages


def localized_tracking_pages(shop: str, path=None) -> dict[str, str]:
    """Return {language: public_tracking_url} for a store whose languages have their own addresses."""
    entry = next((e for e in load_entries(path) if shop_domain(e["shop"]) == shop), {})
    return {lang.lower(): url.rstrip("/") for lang, url in (entry.get("tracking_urls") or {}).items()
            if isinstance(url, str) and url.startswith("https://")}


def store_defaults(shop: str, path=None) -> dict:
    """Return optional per-store storefront default overrides configured in stores.json."""
    try:
        entries = load_entries(path)
    except (OSError, ValueError):
        return {}
    target = (shop or "").strip().lower()
    for entry in entries:
        if (entry.get("shop") or "").strip().lower() == target:
            cfg = entry.get("defaults")
            return dict(cfg) if isinstance(cfg, dict) else {}
    return {}


def monthly_estimates(path=None) -> dict[str, int]:
    """Return optional {myshopify_domain: monthly_new_parcels} hints from stores.json."""
    out: dict[str, int] = {}
    try:
        entries = load_entries(path)
    except (OSError, ValueError):
        return out
    for entry in entries:
        est = entry.get("monthly_new_estimate")
        if isinstance(est, int) and est >= 0:
            out[shop_domain(entry["shop"])] = est
    return out
