"""Import order and fulfillment data from Shopify Admin with read-only queries."""

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, UTC
from http.client import HTTPException
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ownmile.tracking.db import DEFAULT_DB, replace_order
from ownmile.providers.http_pool import HTTPSPool, HTTPStatusError, bounded_flock, retry_after
from ownmile.shopify_integration.oauth_token import token_from_env


API_VERSION = "2026-10"
SHOP_DOMAIN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\.myshopify\.com")
ORDER_ID = re.compile(r"[1-9][0-9]{0,19}")
CUSTOMER_GID = re.compile(r"gid://shopify/Customer/([1-9][0-9]{0,19})")
ORDER_FIELDS = """
      id name email createdAt updatedAt
      fulfillments {
        id updatedAt status displayStatus inTransitAt deliveredAt estimatedDeliveryAt
        trackingInfo { number company }
      }"""
ORDERS = f"""query TrackingOrders($query: String!, $after: String) {{
  shop {{ myshopifyDomain }}
  orders(first: 20, query: $query, after: $after, sortKey: UPDATED_AT) {{
    pageInfo {{ hasNextPage endCursor }}
    nodes {{ {ORDER_FIELDS} }}
  }}
}}"""
QUEUED_ORDERS = f"""query QueuedOrders($ids: [ID!]!) {{
  shop {{ myshopifyDomain }}
  nodes(ids: $ids) {{ ... on Order {{ {ORDER_FIELDS} }} }}
}}"""
ORDERS_WITH_CUSTOMER = ORDERS.replace("id name email", "id name email customer { id }", 1)
QUEUED_WITH_CUSTOMER = QUEUED_ORDERS.replace("id name email", "id name email customer { id }", 1)
EVENTS = """query TrackingEvents($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on Fulfillment {
      id
      events(first: 30) {
        pageInfo { hasNextPage endCursor }
        nodes { happenedAt status message }
      }
    }
  }
}"""
MORE_EVENTS = """query MoreTrackingEvents($id: ID!, $after: String!) {
  fulfillment(id: $id) {
    events(first: 50, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes { happenedAt status message }
    }
  }
}"""
PRODUCT_FIELDS = """
  pageInfo { hasNextPage endCursor }
  nodes {
    id quantity
    lineItem {
      id title variantTitle
      image @include(if: $productImages) { url(transform: { maxWidth: 160, maxHeight: 160 }) }
      product @include(if: $productLinks) {
        onlineStoreUrl
        featuredMedia @include(if: $productImages) {
          preview { image { url(transform: { maxWidth: 160, maxHeight: 160 }) } }
        }
      }
    }
  }
"""
PRODUCTS = f"""query TrackingProducts($ids: [ID!]!, $productLinks: Boolean!, $productImages: Boolean!) {{
  shop @include(if: $productLinks) {{ primaryDomain {{ host }} }}
  nodes(ids: $ids) {{
    ... on Fulfillment {{
      id updatedAt totalQuantity
      fulfillmentLineItems(first: 12) {{ {PRODUCT_FIELDS} }}
    }}
  }}
}}"""
MORE_PRODUCTS = f"""query MoreTrackingProducts($id: ID!, $after: String!, $productLinks: Boolean!, $productImages: Boolean!) {{
  fulfillment(id: $id) {{
    id updatedAt totalQuantity
    fulfillmentLineItems(first: 30, after: $after) {{ {PRODUCT_FIELDS} }}
  }}
}}"""
PRODUCT_PATH = re.compile(r"(?:/[a-z]{2}(?:-[a-z0-9]{2,4})?)?/products/[a-z0-9][a-z0-9_-]*/?", re.I)
MAX_PRODUCT_PAGES = 25
STATUS = {
    "ATTEMPTED_DELIVERY": "delivery_attempted",
    "CARRIER_PICKED_UP": "picked_up",
    "CONFIRMED": "info_received",
    "DELAYED": "delayed",
    "DELIVERED": "delivered",
    "FAILURE": "exception",
    "FULFILLED": "info_received",
    "IN_TRANSIT": "in_transit",
    "LABEL_PRINTED": "info_received",
    "LABEL_PURCHASED": "info_received",
    "LABEL_VOIDED": "exception",
    "MARKED_AS_FULFILLED": "info_received",
    "NOT_DELIVERED": "delivery_failed",
    "OUT_FOR_DELIVERY": "out_for_delivery",
    "PICKED_UP": "delivered",
    "READY_FOR_PICKUP": "available_for_pickup",
    "SUBMITTED": "pending",
    "SUCCESS": "info_received",
    "OPEN": "pending",
    "PENDING": "pending",
    "ERROR": "exception",
}


class SyncError(RuntimeError):
    pass


class ShopifyAccessDenied(SyncError):
    pass


class ShopifyCostExceeded(SyncError):
    pass


class ShopifyThrottled(SyncError):
    def __init__(self, message, wait=0):
        super().__init__(message)
        self.wait = wait


class IncompleteData(SyncError):
    """A partial, inconsistent or non-advancing Shopify result."""


def timestamp(value):
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_timestamp(value):
    if not isinstance(value, str):
        raise ValueError("Invalid timestamp")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return result if result.tzinfo else result.replace(tzinfo=UTC)


def shop_domain(value):
    domain = value.strip().lower()
    if not SHOP_DOMAIN.fullmatch(domain):
        raise argparse.ArgumentTypeError("expected a canonical myshopify.com domain")
    return domain


def token_env(shop):
    return "SHOPIFY_ADMIN_TOKEN_" + shop.split(".", 1)[0].upper().replace("-", "_")


def cached_cli_token(shop):
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    path = config_home / "shopify-cli-store-nodejs" / "config.json"
    try:
        entries = json.loads(path.read_text()).values()
        expiry_threshold = datetime.now(UTC) + timedelta(seconds=30)
        sessions = [
            session for entry in entries for session in entry.get("sessionsByUserId", {}).values()
            if session.get("store") == shop and session.get("accessToken")
            and "read_orders" in session.get("scopes", [])
            and parse_timestamp(session["expiresAt"]) > expiry_threshold
        ]
        latest = max(sessions, key=lambda session: parse_timestamp(session["expiresAt"]), default=None)
        return latest["accessToken"] if latest else None
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return None


class Shopify:
    def __init__(self, shop, token=None, cli=None, token_refresh=None):
        self.shop = shop_domain(shop)
        self.token = token
        self.cli = cli
        self.token_refresh = token_refresh
        self.product_fields = {"productLinks": True, "productImages": True}
        self.pool = HTTPSPool(max_idle=4)

    def close(self):
        self.pool.close()

    def request(self, query, variables):
        # Reads can be repeated freely. A write is repeated only when Shopify says it did not run it.
        read = not query.lstrip().startswith("mutation")
        refreshed = False
        for attempt in range(4):
            try:
                response = self._http(query, variables, read) if self.token else self._cli(query, variables)
            except HTTPStatusError as error:
                if error.code == 401 and self.token_refresh and not refreshed:
                    try:
                        self.token = self.token_refresh()
                    except RuntimeError:
                        raise SyncError("Shopify token refresh failed") from None
                    refreshed = True
                    continue
                wait = retry_after(error.headers.get("retry-after"))
                if error.code == 429 and (attempt == 3 or wait > 30):
                    raise ShopifyThrottled("Shopify HTTP 429", wait) from None
                if error.code not in ({429, 500, 502, 503, 504} if read else {429}) or attempt == 3:
                    raise SyncError(f"Shopify HTTP {error.code}") from None
                time.sleep(min(30, max(2 ** attempt, wait)))
                continue
            except (OSError, HTTPException, subprocess.TimeoutExpired, ValueError):
                if attempt == 3 or not read:
                    raise SyncError("Shopify response unavailable") from None
                time.sleep(2 ** attempt)
                continue
            if not isinstance(response, dict):
                raise SyncError("Shopify response lacks query data")
            # Proactively pace when Shopify's GraphQL leaky bucket runs low.
            cost = (response.get("extensions") or {}).get("cost")
            throttle = cost.get("throttleStatus") if isinstance(cost, dict) else None
            if isinstance(throttle, dict) and not response.get("errors"):
                avail = throttle.get("currentlyAvailable")
                rate = throttle.get("restoreRate")
                if isinstance(avail, (int, float)) and isinstance(rate, (int, float)) and avail < 150 and rate > 0:
                    time.sleep(min(4.0, (150 - avail) / rate))
            errors = response.get("errors", [])
            if errors:
                codes = {(error.get("extensions") or {}).get("code") for error in errors}
                if codes == {"THROTTLED"}:
                    if attempt == 3:
                        raise ShopifyThrottled("Shopify GraphQL THROTTLED")
                    time.sleep(2 ** attempt)
                    continue
                if codes == {"MAX_COST_EXCEEDED"}:
                    raise ShopifyCostExceeded("Shopify GraphQL MAX_COST_EXCEEDED")
                visible_codes = {"ACCESS_DENIED", "THROTTLED", "MAX_COST_EXCEEDED", "INTERNAL_SERVER_ERROR"}
                reason = ", ".join(sorted(codes & visible_codes)) or "query rejected"
                error_type = ShopifyAccessDenied if "ACCESS_DENIED" in codes else SyncError
                raise error_type(f"Shopify GraphQL {reason}")
            data = response.get("data", response)
            if isinstance(data, dict):
                return data
            raise SyncError("Shopify response lacks query data")
        raise SyncError("Shopify retry limit exceeded")

    def _http(self, query, variables, read=True):
        _, _, raw = self.pool.request(
            "POST",
            f"https://{self.shop}/admin/api/{API_VERSION}/graphql.json",
            body=json.dumps({"query": query, "variables": variables}).encode(),
            headers={"X-Shopify-Access-Token": self.token, "Content-Type": "application/json"},
            timeout=35.0,
            max_bytes=16 * 1024 * 1024,
            idempotent=read,
        )
        return json.loads(raw)

    def _cli(self, query, variables):
        if not self.cli:
            raise SyncError(f"Set {token_env(self.shop)} or provide an authorized Shopify CLI session")
        env = {key: value for key, value in os.environ.items() if not key.startswith("SHOPIFY_FLAG_")}
        result = subprocess.run(
            [self.cli, "store", "execute", "--store", self.shop, "--version", API_VERSION,
             "--query", query, "--variables", json.dumps(variables), "--json"],
            env=env, capture_output=True, timeout=90, check=False, stdin=subprocess.DEVNULL,
        )
        if result.returncode:
            try:
                payload = json.loads(result.stdout)
            except (ValueError, UnicodeError):
                payload = None
            if isinstance(payload, dict) and payload.get("errors"):
                return payload
            raise SyncError("Shopify CLI read failed. Check this store's CLI authentication and read_orders scope.")
        return json.loads(result.stdout)


def next_cursor(page, seen):
    info = page.get("pageInfo") if isinstance(page, dict) else None
    if (not isinstance(info, dict) or type(info.get("hasNextPage")) is not bool
            or not isinstance(page.get("nodes"), list)):
        raise IncompleteData("Shopify returned an incomplete page")
    if not info["hasNextPage"]:
        return None
    cursor = info.get("endCursor")
    if not page["nodes"] or not isinstance(cursor, str) or not cursor or cursor in seen:
        raise IncompleteData("Shopify pagination failed to advance")
    seen.add(cursor)
    return cursor


def tracked(fulfillment):
    if not isinstance(fulfillment["trackingInfo"], list):
        raise IncompleteData("Shopify returned incomplete tracking information")
    return fulfillment["status"] != "CANCELLED" and any(
        (item["number"] or "").strip() for item in fulfillment["trackingInfo"]
    )


def _unique_nodes(nodes, ids):
    """Match by ID only. Null slots, unexpected and ambiguous IDs cannot satisfy a read."""
    found = {}
    for node in nodes:
        if isinstance(node, dict) and (gid := node.get("id")) in ids:
            found[gid] = node if gid not in found else None
    return [node for node in found.values() if node]


def fulfillment_events(client, orders, *, allow_missing=False):
    if any(not isinstance(order["fulfillments"], list) for order in orders):
        raise IncompleteData("Shopify returned incomplete fulfillments")
    ids = {f["id"] for order in orders for f in order["fulfillments"] if tracked(f)}
    history = {}
    ids = sorted(ids)
    for offset in range(0, len(ids), 20):
        batch = ids[offset:offset + 20]
        results = client.request(EVENTS, {"ids": batch})["nodes"]
        nodes = _unique_nodes(results, batch)
        if not allow_missing and (len(results) != len(batch) or len(nodes) != len(batch)):
            raise IncompleteData("Shopify fulfillment changed during import")
        for node in nodes:
            page = node["events"]
            seen = set()
            cursor = next_cursor(page, seen)
            events = list(page["nodes"])
            while cursor:
                result = client.request(MORE_EVENTS, {"id": node["id"], "after": cursor})["fulfillment"]
                if not result:
                    raise IncompleteData("Shopify fulfillment changed during timeline import")
                page = result["events"]
                cursor = next_cursor(page, seen)
                events.extend(page["nodes"])
            history[node["id"]] = events
    return history


def product_fulfillments(order):
    by_number = defaultdict(dict)
    uncertain_numbers = set()
    for fulfillment in order["fulfillments"]:
        if not tracked(fulfillment):
            continue
        numbers = {(item["number"] or "").strip().upper() for item in fulfillment["trackingInfo"]} - {""}
        if len(numbers) != 1 or fulfillment["status"] != "SUCCESS":
            uncertain_numbers.update(numbers)
        else:
            number, = numbers
            by_number[number][fulfillment["id"]] = fulfillment
    return {number: fulfillments for number, fulfillments in by_number.items() if number not in uncertain_numbers}


def _https_url(value, hosts):
    if not isinstance(value, str) or any(ord(char) < 33 or char == "\\" for char in value):
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.netloc.casefold() not in hosts:
        return None
    return parsed


def _product_row(node, storefront_hosts):
    line = node["lineItem"]
    catalog = line.get("product") or {}
    preview = (catalog.get("featuredMedia") or {}).get("preview") or {}
    image = None
    for data in (line.get("image"), preview.get("image")):
        candidate = _https_url((data or {}).get("url"), {"cdn.shopify.com"})
        if candidate and candidate.path.startswith("/s/files/"):
            image = candidate
            break
    image_url = None
    if image:
        params = [(key, value) for key, value in parse_qsl(image.query)
                  if key in {"v", "width", "height"} and value.isascii() and value.isdecimal()]
        image_url = urlunsplit(("https", "cdn.shopify.com", image.path, urlencode(params), ""))
    product = _https_url(catalog.get("onlineStoreUrl"), storefront_hosts)
    product_url = None
    if product and PRODUCT_PATH.fullmatch(product.path):
        product_url = urlunsplit(("https", product.netloc.casefold(), product.path, "", ""))
    return {"title": line["title"], "variant": line.get("variantTitle"), "quantity": node["quantity"],
            "image_url": image_url, "product_url": product_url}


def _product_pages(client, node, fields):
    page = node["fulfillmentLineItems"]
    seen = set()
    cursor = next_cursor(page, seen)
    rows = list(page["nodes"])
    while cursor:
        if len(seen) >= MAX_PRODUCT_PAGES:
            raise IncompleteData("Shopify product pagination did not complete")
        result = client.request(MORE_PRODUCTS, {"id": node["id"], "after": cursor, **fields})["fulfillment"]
        if (not result or result["id"] != node["id"] or result["updatedAt"] != node["updatedAt"]
                or result["totalQuantity"] != node["totalQuantity"]):
            raise IncompleteData("Shopify fulfillment changed during product import")
        page = result["fulfillmentLineItems"]
        cursor = next_cursor(page, seen)
        rows.extend(page["nodes"])
    if len({row["id"] for row in rows}) != len(rows):
        raise IncompleteData("Shopify product pagination returned repeated items")
    quantities = [row["quantity"] for row in rows]
    if any(type(q) is not int or q <= 0 for q in quantities) or sum(quantities) != node["totalQuantity"]:
        return None
    return rows


def _product_batch(client, ids, versions, fields, allow_missing):
    result = client.request(PRODUCTS, {"ids": ids, **fields})
    hosts = {client.shop}
    if host := ((result.get("shop") or {}).get("primaryDomain") or {}).get("host"):
        hosts.add(host.casefold())
    nodes = _unique_nodes(result["nodes"], ids)
    if not allow_missing and (len(result["nodes"]) != len(ids) or len(nodes) != len(ids)):
        raise IncompleteData("Shopify fulfillment changed during product import")
    items = {}
    for node in nodes:
        if node["updatedAt"] != versions[node["id"]]:
            if allow_missing:
                continue
            raise IncompleteData("Shopify fulfillment changed during product import")
        rows = _product_pages(client, node, fields)
        items[node["id"]] = ([(row["lineItem"]["id"], _product_row(row, hosts)) for row in rows]
                             if rows is not None else None)
    return items


def fulfillment_products(client, orders, *, allow_missing=False):
    assignments = {order["id"]: product_fulfillments(order) for order in orders}
    versions = {gid: fulfillment["updatedAt"] for mapping in assignments.values()
                for fulfillments in mapping.values() for gid, fulfillment in fulfillments.items()}
    items = {}
    ids = sorted(versions)
    for offset in range(0, len(ids), 8):
        batch = ids[offset:offset + 8]
        preferred = getattr(client, "product_fields", {"productLinks": True, "productImages": True})
        links, images = preferred["productLinks"], preferred["productImages"]
        for include_links, include_images in dict.fromkeys(((links, images), (False, images), (links, False), (False, False))):
            fields = {"productLinks": include_links, "productImages": include_images}
            try:
                items.update(_product_batch(client, batch, versions, fields, allow_missing))
            except ShopifyAccessDenied:
                if not include_links and not include_images:
                    raise
                continue
            client.product_fields = fields
            break

    products = {}
    for order_id, mapping in assignments.items():
        if any(gid not in items for group in mapping.values() for gid in group):
            continue
        products[order_id] = {}
        for number, fulfillments in mapping.items():
            if any(items[gid] is None for gid in fulfillments):
                continue
            by_line = {}
            for gid in fulfillments:
                for line_id, item in items[gid]:
                    if line_id in by_line:
                        by_line[line_id]["quantity"] += item["quantity"]
                    else:
                        by_line[line_id] = item.copy()
            products[order_id][number] = list(by_line.values())
    return products


def normalize_shipments(order, history, products=None):
    shipments = {}
    for fulfillment in sorted(order["fulfillments"], key=lambda value: parse_timestamp(value["updatedAt"])):
        if not tracked(fulfillment):
            continue
        status = STATUS.get(fulfillment["displayStatus"] or fulfillment["status"], "unknown")
        events = [
            {"time": event["happenedAt"], "status": STATUS.get(event["status"], "unknown"),
             "text": event["message"] or ""}
            for event in history[fulfillment["id"]]
        ]
        reported = {event["status"] for event in events}
        for field, milestone in (("inTransitAt", "in_transit"), ("deliveredAt", "delivered")):
            if fulfillment[field] and milestone not in reported:
                events.append({"time": fulfillment[field], "status": milestone, "text": ""})
        events.sort(key=lambda event: parse_timestamp(event["time"]))
        if events and status in {"pending", "info_received", "unknown"}:
            status = events[-1]["status"]
        for tracking in fulfillment["trackingInfo"]:
            number = (tracking["number"] or "").strip()
            if number:
                shipments[number.upper()] = {
                    "number": number, "carrier": (tracking["company"] or "").strip(),
                    "status": status, "events": events, "eta": fulfillment["estimatedDeliveryAt"],
                }
    if products is not None:
        for number, shipment in shipments.items():
            shipment["products"] = products.get(number, [])
    return list(shipments.values())


def _replace_imported_order(conn, shop, order, shipments, customer_accounts):
    if not isinstance(order.get("name"), str) or not order["name"].strip() or (
            order["email"] is not None and not isinstance(order["email"], str)):
        raise IncompleteData("Shopify returned an incomplete order")
    customer = order.get("customer") if customer_accounts else None
    gid = customer.get("id") if isinstance(customer, dict) else None
    match = CUSTOMER_GID.fullmatch(gid) if isinstance(gid, str) else None
    customer_id = match[1] if match else None
    replace_order(conn, shop, order["id"], order["name"], order["email"], shipments,
                  customer_id=customer_id, created_at=order.get("createdAt"))


def _save_checkpoint(conn, shop, value):
    conn.execute("""INSERT INTO shopify_sync_state (shop, synced_through) VALUES (?, ?)
        ON CONFLICT(shop) DO UPDATE SET synced_through = excluded.synced_through""", (shop, value))


def _orders_page(client, operation, search, cursor):
    response = client.request(operation, {"query": search, "after": cursor})
    shop = response.get("shop")
    if not isinstance(shop, dict) or shop.get("myshopifyDomain") != client.shop:
        raise SyncError("Unexpected Shopify store")
    return response["orders"]


def sync_shop(conn, client, since=None, days=30, *, customer_accounts=False):
    """Import orders oldest change first. Progress is saved per page, so an interrupted import resumes."""
    operation = ORDERS_WITH_CUSTOMER if customer_accounts else ORDERS
    conn.execute("""CREATE TABLE IF NOT EXISTS shopify_sync_state (
        shop TEXT PRIMARY KEY, synced_through TEXT NOT NULL
    )""")
    checkpoint = conn.execute(
        "SELECT synced_through FROM shopify_sync_state WHERE shop = ?", (client.shop,),
    ).fetchone()
    until = datetime.now(UTC)
    if since is None:
        start = parse_timestamp(checkpoint[0]) - timedelta(minutes=10) if checkpoint else until - timedelta(days=days)
    else:
        start = since
    search = f"updated_at:>='{timestamp(start)}' updated_at:<'{timestamp(until)}'"
    cursor = None
    seen = set()
    orders_seen = packages_seen = 0
    while True:
        page = _orders_page(client, operation, search, cursor)
        cursor = next_cursor(page, seen)
        through = timestamp(until)
        if cursor and since is None:
            try:
                # Never persist a value that the next incremental run cannot resume from.
                through = timestamp(parse_timestamp(page["nodes"][-1]["updatedAt"]))
            except (KeyError, TypeError, ValueError, OverflowError):
                raise IncompleteData("Shopify returned an invalid checkpoint") from None
        history = fulfillment_events(client, page["nodes"])
        products = fulfillment_products(client, page["nodes"])
        with conn:
            for order in page["nodes"]:
                shipments = normalize_shipments(order, history, products[order["id"]])
                _replace_imported_order(conn, client.shop, order, shipments, customer_accounts)
                orders_seen += 1
                packages_seen += len(shipments)
            if since is None:
                _save_checkpoint(conn, client.shop, through)
        if cursor is None:
            break
    return orders_seen, packages_seen


def _queued_shipments(client, orders):
    # A missing fulfillment invalidates its whole order, never just the missing parcel.
    history = fulfillment_events(client, orders, allow_missing=True)
    complete = [order for order in orders if all(
        f["id"] in history for f in order["fulfillments"] if tracked(f)
    )]
    products = fulfillment_products(client, complete, allow_missing=True)
    return {order["id"]: normalize_shipments(order, history, products[order["id"]])
            for order in complete if order["id"] in products}


def _queued_orders(client, batch, customer_accounts):
    # Read by ID: the search index can still show the previous fulfillment at callback time.
    ids = {f"gid://shopify/Order/{key}": key for key, _, _ in batch if ORDER_ID.fullmatch(key)}
    if not ids:
        return {}
    operation = QUEUED_WITH_CUSTOMER if customer_accounts else QUEUED_ORDERS
    response = client.request(operation, {"ids": list(ids)})
    if response["shop"]["myshopifyDomain"] != client.shop:
        raise SyncError("Unexpected Shopify store")
    orders = _unique_nodes(response["nodes"], ids)
    try:
        shipments = _queued_shipments(client, orders)
    except (IncompleteData, KeyError, TypeError, ValueError):
        # Isolate a malformed order or broken nested page without replaying the order query.
        if len(orders) == 1:
            return {}
        shipments = {}
        for order in orders:
            try:
                shipments.update(_queued_shipments(client, [order]))
            except (IncompleteData, KeyError, TypeError, ValueError):
                continue
    return {ids[o["id"]]: (o, shipments[o["id"]]) for o in orders if o["id"] in shipments}


def sync_queued(conn, client, limit=25, *, clock=time.time, customer_accounts=False):
    if not 1 <= limit <= 100:
        raise ValueError("Queue limit must be between 1 and 100")
    batch = conn.execute("""
        SELECT order_id,generation,attempts FROM shopify_order_queue
        WHERE shop=? AND ready_at<=? ORDER BY ready_at,order_id LIMIT ?
    """, (client.shop, int(clock()), limit)).fetchall()
    imported = packages = retrying = 0
    for offset in range(0, len(batch), 20):
        group = batch[offset:offset + 20]
        wait = 0
        try:
            results = _queued_orders(client, group, customer_accounts)
        except (KeyError, TypeError, ValueError):
            results = {}
        except SyncError as error:
            # The client already retried the request. Stop on a store-wide failure.
            wait = error.wait if isinstance(error, ShopifyThrottled) else 0
            group = batch[offset:]
            results = {}
        for order_id, generation, attempts in group:
            key = (client.shop, order_id, generation)
            if order_id in results:
                order, shipments = results[order_id]
                try:
                    with conn:
                        current = conn.execute("""
                            DELETE FROM shopify_order_queue WHERE shop=? AND order_id=? AND generation=?
                        """, key)
                        if current.rowcount:
                            _replace_imported_order(conn, client.shop, order, shipments, customer_accounts)
                    imported += current.rowcount
                    packages += current.rowcount * len(shipments)
                    continue
                except (IncompleteData, KeyError, TypeError, ValueError, sqlite3.Error):
                    pass  # The transaction rolled back the acknowledgement too.
            delay = max(wait, min(3600, 60 * 2 ** min(attempts, 6)))
            with conn:
                failed = conn.execute("""
                    UPDATE shopify_order_queue SET attempts=attempts+1, ready_at=?
                    WHERE shop=? AND order_id=? AND generation=?
                """, (int(clock()) + delay, *key))
                retrying += failed.rowcount
        if offset + len(group) == len(batch):
            break
    return imported, packages, retrying


def main():
    from ownmile.tracking.db import connect, refresh_statistics

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=os.environ.get("TRACKING_DB", str(DEFAULT_DB)))
    parser.add_argument("--shop", type=shop_domain, action="append", required=True,
                        help="Canonical myshopify.com domain. Repeat to import multiple stores.")
    parser.add_argument("--cli", nargs="?", const="shopify", help="Use existing Shopify CLI authorization when no API token is set.")
    parser.add_argument("--cached-cli-session", action="store_true",
                        help="Reuse a valid local Shopify CLI session over HTTPS, without invoking the CLI.")
    parser.add_argument("--customer-accounts", action="store_true",
                        help="Import Shopify customer IDs for signed customer account order lookup.")
    history = parser.add_mutually_exclusive_group()
    history.add_argument("--since", type=parse_timestamp, help="Backfill updated orders since an ISO date or timestamp.")
    history.add_argument("--days", type=int, default=30, help="Initial sync window in days. Default is 30.")
    history.add_argument("--queued", action="store_true", help="Import pending fulfillment webhook orders only.")
    parser.add_argument("--queue-limit", type=int, help="Maximum pending orders per shop with --queued. Default is 25.")
    args = parser.parse_args()
    if args.days < 1:
        parser.error("--days must be positive")
    if args.queue_limit is not None and (not args.queued or not 1 <= args.queue_limit <= 100):
        parser.error("--queue-limit requires --queued and a value between 1 and 100")

    path = Path(args.db).expanduser().resolve()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.umask(0o077)
    failed = False
    conn = connect(path)
    try:
        for shop in dict.fromkeys(args.shop):
            lock_path = path.with_suffix(f"{path.suffix}.shopify.{shop}.lock")
            with bounded_flock(lock_path, wait_seconds=30.0) as locked:
                if not locked:
                    print(f"{shop} A Shopify sync is already running for this store", file=sys.stderr)
                    failed = True
                    continue
                token = os.environ.get(token_env(shop))
                refresh = None
                if len(args.shop) == 1:
                    token = token or os.environ.get("SHOPIFY_ADMIN_TOKEN")
                if not token:
                    try:
                        token, refresh = token_from_env(shop)
                    except RuntimeError as error:
                        print(f"{shop} {error}", file=sys.stderr)
                        failed = True
                        continue
                if not token and args.cached_cli_session:
                    token = cached_cli_token(shop)
                client = Shopify(shop, token, args.cli, token_refresh=refresh) if refresh else Shopify(shop, token, args.cli)
                try:
                    if args.queued:
                        imported, packages, retrying = sync_queued(
                            conn, client, args.queue_limit or 25, customer_accounts=args.customer_accounts,
                        )
                        print(f"{shop} imported {imported} queued orders and {packages} packages; {retrying} awaiting retry")
                        failed |= bool(retrying)
                    else:
                        counts = sync_shop(conn, client, args.since, args.days, customer_accounts=args.customer_accounts)
                        print(f"{shop} imported {counts[0]} orders and {counts[1]} packages")
                except (SyncError, KeyError, TypeError, ValueError, sqlite3.Error) as error:
                    reason = str(error) if isinstance(error, SyncError) else "could not process Shopify data"
                    print(f"{shop} {reason}", file=sys.stderr)
                    failed = True
                finally:
                    client.close()
        try:
            refresh_statistics(conn)
        except sqlite3.OperationalError:
            pass  # A busy database only delays this until the next run.
    finally:
        conn.close()
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
