"""Snapshot post-purchase suggestion lists and products with read-only Shopify Admin queries.

With ``--curated``, reads the products named in the store configuration. Otherwise reads product and shop
metafields (default ``custom.recommendations`` and ``custom.trending``; override via CLI flags or env vars).
Writes a local JSON snapshot so a Shopify outage can never break or slow the tracking page.
"""

import argparse
import json
import os
import re
import sys
import tempfile
from datetime import datetime, UTC
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

from ownmile.tracking.db import STATE_DIR
from ownmile.shopify_integration.shop_registry import store_defaults
from ownmile.shopify_integration.shopify_sync import (
    Shopify, ShopifyCostExceeded, SyncError, cached_cli_token, next_cursor, shop_domain, token_env,
)


DEFAULT_DIR = STATE_DIR / "upsell"
GID = re.compile(r"gid://shopify/Product/[1-9][0-9]{0,19}")
HANDLE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")

def _trend_query(namespace, key):
    return f'query UpsellTrend {{ shop {{ currencyCode metafield(namespace: "{namespace}", key: "{key}") {{ value }} }} }}'


def _lists_query(namespace, key):
    return f'''query UpsellLists($after: String) {{
  products(first: 250, after: $after, query: "status:active") {{
    pageInfo {{ hasNextPage endCursor }}
    nodes {{ id handle metafield(namespace: "{namespace}", key: "{key}") {{ value }} }}
  }}
}}'''


PRODUCT = """{
  id handle title status productType onlineStoreUrl
  featuredMedia { preview { image { url } } }
  variants(first: 50) { pageInfo { hasNextPage endCursor } nodes { id availableForSale price } }
}"""
DETAILS = "query UpsellProducts($ids: [ID!]!) { nodes(ids: $ids) { ... on Product " + PRODUCT + " } }"


def _gids(raw):
    try:
        values = json.loads(raw) if isinstance(raw, str) else []
    except ValueError:
        return []
    return [value for value in values if isinstance(value, str) and GID.fullmatch(value)] if isinstance(values, list) else []


MORE_VARIANTS = """query UpsellVariants($id: ID!, $after: String!) {
  product(id: $id) { variants(first: 250, after: $after) {
    pageInfo { hasNextPage endCursor } nodes { id availableForSale price }
  } }
}"""


def _variants(client, node):
    page, seen = node["variants"], set()
    while True:
        cursor = next_cursor(page, seen)
        for variant in page["nodes"]:
            if variant.get("availableForSale"):
                try:
                    price = Decimal(str(variant["price"]))
                except (InvalidOperation, KeyError, TypeError):
                    continue
                if price.is_finite() and price > 0:
                    yield price, variant["id"].rsplit("/", 1)[-1]
        if cursor is None:
            return
        page = client.request(MORE_VARIANTS, {"id": node["id"], "after": cursor})["product"]["variants"]


def _image(node):
    url = (((node.get("featuredMedia") or {}).get("preview") or {}).get("image") or {}).get("url")
    return url if isinstance(url, str) and urlsplit(url).scheme == "https" and urlsplit(url).netloc == "cdn.shopify.com" else None


def _product(client, node):
    if not node or node.get("status") != "ACTIVE" or not node.get("onlineStoreUrl"):
        return None
    handle, image = node.get("handle"), _image(node)
    if not isinstance(handle, str) or not HANDLE.fullmatch(handle) or not image:
        return None
    offers = list(_variants(client, node))
    if not offers:
        return None
    price, variant = min(offers, key=lambda offer: offer[0])
    product = {"title": node["title"].strip(), "price": str(price), "image": image,
               "category": (node.get("productType") or "").strip()}
    if len(node["variants"]["nodes"]) > 1 or node["variants"]["pageInfo"]["hasNextPage"]:
        product["variant"] = variant
    return product


def curated_catalog(client, config):
    """Fetch only the products named in this shop's rules, in bounded batches."""
    if not isinstance(config, dict):
        raise ValueError("Invalid upsell settings")
    trend, lists = config.get("handles", []), config.get("recommendations", {})
    if not isinstance(lists, dict) or not all(HANDLE.fullmatch(h) for h in lists):
        raise ValueError("Invalid product rules")
    wanted = {}
    for handles in [trend, *lists.values()]:
        if not isinstance(handles, list):
            raise ValueError("Expected a list of product handles")
        for h in handles:
            if not isinstance(h, str) or len(h) > 255 or not HANDLE.fullmatch(h):
                raise ValueError("Invalid handle")
            wanted[h] = None
    if not wanted:
        raise ValueError("No products configured")
    handles = list(wanted)
    products = {}
    for start in range(0, len(handles), 10):
        batch = handles[start:start + 10]
        # Only validated, ASCII Shopify handles enter the query.
        fields = [f'p{i}: productByIdentifier(identifier: {{handle: "{h}"}}) {PRODUCT}'
                  for i, h in enumerate(batch)]
        page = client.request("query UpsellSelection { shop { currencyCode myshopifyDomain } " +
                              " ".join(fields) + " }", {})
        if page["shop"]["myshopifyDomain"] != client.shop:
            raise SyncError("Unexpected Shopify store")
        for i, h in enumerate(batch):
            node = page[f"p{i}"]
            if node and node["handle"] == h and (item := _product(client, node)):
                products[h] = item
    return {"generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": "curated", "currency": page["shop"]["currencyCode"],
            "lists": lists, "trend": trend, "products": products}


def _details(client, wanted):
    start, size = 0, 50
    while start < len(wanted):
        batch = wanted[start:start + size]
        try:
            nodes = client.request(DETAILS, {"ids": batch})["nodes"]
        except ShopifyCostExceeded:
            if len(batch) == 1:
                raise
            # Keep the smaller batch for the rest of this snapshot.
            size = len(batch) // 2
            continue
        # A deleted reference can have an explicit null slot. A truncated batch is ambiguous.
        ids = [node["id"] for node in nodes if node is not None]
        if len(nodes) != len(batch) or len(set(ids)) != len(ids) or set(ids) - set(batch):
            raise SyncError("Incomplete Shopify product batch")
        yield from nodes
        start += len(batch)


def build(client, *, namespace="custom", list_key="recommendations", trend_key="trending"):
    """Return the catalog snapshot: lists and trend as handles, plus every buyable product they name."""
    if not all(re.fullmatch(r"[A-Za-z0-9_.-]+", k) for k in (namespace, list_key, trend_key)):
        raise ValueError("Invalid metafield namespace or key")
    shop = client.request(_trend_query(namespace, trend_key), {})["shop"]
    trend_ids = _gids((shop.get("metafield") or {}).get("value"))
    handles, lists, cursor, seen = {}, {}, None, set()
    lists_q = _lists_query(namespace, list_key)
    while True:
        page = client.request(lists_q, {"after": cursor})["products"]
        cursor = next_cursor(page, seen)
        for node in page["nodes"]:
            handles[node["id"]] = node["handle"]
            ids = _gids((node.get("metafield") or {}).get("value"))
            if ids:
                lists[node["id"]] = ids
        if cursor is None:
            break

    wanted = list(dict.fromkeys(trend_ids + [gid for ids in lists.values() for gid in ids]))
    products = {}
    for node in _details(client, wanted):
        if item := _product(client, node):
            handles[node["id"]] = node["handle"]
            products[node["handle"]] = item

    def named(ids):
        return [handles[gid] for gid in ids if gid in handles]

    return {
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "metafields",
        "currency": shop["currencyCode"],
        "lists": {handles[owner]: named(ids) for owner, ids in lists.items() if owner in handles},
        "trend": named(trend_ids),
        "products": products,
    }


def write(directory, shop, catalog):
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / f"{shop}.json"
    handle, temporary = tempfile.mkstemp(dir=directory, prefix=".catalog-", suffix=".json")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(catalog, file, ensure_ascii=False, separators=(",", ":"))
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shop", type=shop_domain, required=True)
    parser.add_argument("--dir", default=os.environ.get("TRACKER_UPSELL_DIR", str(DEFAULT_DIR)))
    parser.add_argument("--metafield-namespace", default=os.environ.get("UPSELL_METAFIELD_NAMESPACE", "custom"))
    parser.add_argument("--list-key", default=os.environ.get("UPSELL_METAFIELD_LIST_KEY", "recommendations"))
    parser.add_argument("--trend-key", default=os.environ.get("UPSELL_METAFIELD_TREND_KEY", "trending"))
    parser.add_argument("--curated", action="store_true", help="Only fetch handles and recommendations from stores.json")
    parser.add_argument("--dry-run", action="store_true", help="Read Shopify without replacing the snapshot")
    parser.add_argument("--cached-cli-session", action="store_true",
                        help="Reuse a valid local Shopify CLI session when no API token is set.")
    args = parser.parse_args()
    os.umask(0o077)
    token = os.environ.get(token_env(args.shop)) or os.environ.get("SHOPIFY_ADMIN_TOKEN")
    refresh = None
    if not token:
        from ownmile.shopify_integration.oauth_token import token_from_env
        token, refresh = token_from_env(args.shop)
    if not token and args.cached_cli_session:
        token = cached_cli_token(args.shop)
    if not token:
        print(f"Set {token_env(args.shop)} (needs read_products)", file=sys.stderr)
        return 1
    client = Shopify(args.shop, token, token_refresh=refresh)
    try:
        if args.curated:
            catalog = curated_catalog(client, store_defaults(args.shop).get("upsell", {}))
        else:
            catalog = build(client, namespace=args.metafield_namespace, list_key=args.list_key, trend_key=args.trend_key)
    except (SyncError, KeyError, TypeError, ValueError) as error:
        # Keep the previous snapshot; the page hides the block by itself once it is too old.
        print(f"{args.shop} {error if isinstance(error, SyncError) else 'unexpected Shopify data'}", file=sys.stderr)
        return 1
    finally:
        client.close()
    if not args.curated and (not catalog["products"] or not (catalog["lists"] or catalog["trend"])):
        print(f"{args.shop} no suggestion data found; previous snapshot kept", file=sys.stderr)
        return 1
    path = "preview only" if args.dry_run else write(args.dir, args.shop, catalog)
    print(f"{args.shop} {len(catalog['lists'])} lists, {len(catalog['trend'])} trending, "
          f"{len(catalog['products'])} buyable products -> {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
