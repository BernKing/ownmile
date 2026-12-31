"""Opt-in WSGI integration endpoints for a separate HTTPS ingress."""

import base64
from contextlib import closing
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import parse_qs

from ownmile.operations.http_headers import private_headers
from ownmile.operations.signatures import matches, signing_keys
from ownmile.operations.webhook_body import decode_event
from ownmile.tracking.db import connect
from ownmile.tracking.filters import canonical_status, public_eta
from ownmile.shopify_integration.shop_registry import load
from ownmile.shopify_integration.shopify_sync import DEFAULT_DB, ORDER_ID

DATABASE = Path(os.environ.get("TRACKING_DB", DEFAULT_DB))
STORES, _, _ = load(os.environ.get("TRACKER_STORES_FILE"))
WEBHOOK_TOPICS = {"fulfillments/create", "fulfillments/update"}
MAX_WEBHOOK_BODY = 1024 * 1024
MAX_PENDING_ORDERS = int(os.environ.get("SHOPIFY_WEBHOOK_QUEUE_LIMIT", "10000"))
RECEIPT_TTL = 48 * 60 * 60
MAX_PAGE_SIZE = 100
DELIVERY_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
CURSOR = re.compile(r"[A-Za-z0-9_-]{1,1024}")


class RequestError(ValueError):
    def __init__(self, status, message, headers=()):
        super().__init__(message)
        self.status = status
        self.headers = headers


def _shop_secret(prefix, code):
    suffix = code.replace("-", "_").upper()
    return os.environ.get(f"{prefix}_{suffix}", "").encode()


def _record_delivery(conn, shop, order_id, delivery_id, now):
    receipt = hashlib.sha256(delivery_id.encode("ascii")).digest()
    with conn:
        conn.execute("""
            DELETE FROM shopify_webhook_receipts WHERE (shop,delivery_hash) IN (
                SELECT shop,delivery_hash FROM shopify_webhook_receipts
                WHERE expires_at <= ? ORDER BY expires_at LIMIT 100
            )
        """, (now,))
        inserted = conn.execute("""
            INSERT INTO shopify_webhook_receipts(shop,delivery_hash,expires_at)
            VALUES (?, ?, ?)
            ON CONFLICT(shop,delivery_hash) DO UPDATE SET expires_at=excluded.expires_at
            WHERE shopify_webhook_receipts.expires_at <= ?
        """, (shop, receipt, now + RECEIPT_TTL, now))
        if inserted.rowcount:
            generation = conn.execute("""
                INSERT INTO shopify_order_queue(shop,order_id,generation,attempts,ready_at)
                VALUES (?, ?, 1, 0, ?)
                ON CONFLICT(shop,order_id) DO UPDATE SET
                    generation=shopify_order_queue.generation+1, attempts=0, ready_at=excluded.ready_at
                RETURNING generation
            """, (shop, order_id, now)).fetchone()[0]
            # Limit only new work. A refusal rolls back the receipt too, so the delivery can be retried.
            if generation == 1 and conn.execute("""
                SELECT 1 FROM shopify_order_queue WHERE shop=? LIMIT 1 OFFSET ?
            """, (shop, MAX_PENDING_ORDERS)).fetchone():
                raise RequestError("503 Service Unavailable", "Order queue full.", [("Retry-After", "60")])


def _webhook(env, code, shop):
    keys = signing_keys(_shop_secret("SHOPIFY_WEBHOOK_SECRET", code))
    if not keys:
        raise RequestError("500 Internal Server Error", "Webhook is not configured.")
    provided = env.get("HTTP_X_SHOPIFY_HMAC_SHA256", "")
    if len(provided) != 44 or not provided.isascii():
        raise RequestError("401 Unauthorized", "Invalid webhook authentication.")
    if env.get("HTTP_X_SHOPIFY_SHOP_DOMAIN", "").lower() != shop:
        raise RequestError("401 Unauthorized", "Invalid webhook authentication.")
    if env.get("HTTP_X_SHOPIFY_TOPIC") not in WEBHOOK_TOPICS:
        raise RequestError("400 Bad Request", "Unsupported webhook topic.")
    if env.get("CONTENT_TYPE", "").split(";", 1)[0].strip().lower() != "application/json":
        raise RequestError("415 Unsupported Media Type", "Expected JSON.")
    length = env.get("CONTENT_LENGTH") or ""
    if not length.isascii() or not length.isdecimal():
        raise RequestError("411 Length Required", "A content length is required.")
    if len(length) > 7 or int(length) > MAX_WEBHOOK_BODY:
        raise RequestError("413 Payload Too Large", "Webhook payload is too large.")
    try:
        raw = env["wsgi.input"].read(int(length))
    except (TimeoutError, BlockingIOError):
        raise RequestError("408 Request Timeout", "Request timed out.") from None
    if len(raw) != int(length):
        raise RequestError("400 Bad Request", "Incomplete webhook payload.")
    if not matches(keys, raw, provided.encode("ascii"), "Shopify webhook", base64_digest=True) or not raw.startswith(b"{"):
        raise RequestError("401 Unauthorized", "Invalid webhook authentication.")
    delivery_id = env.get("HTTP_X_SHOPIFY_WEBHOOK_ID", "")
    if not DELIVERY_ID.fullmatch(delivery_id):
        raise RequestError("400 Bad Request", "Invalid webhook delivery ID.")
    try:
        payload = decode_event(raw)
        order = payload.get("order_id") if isinstance(payload, dict) else None
        order_id = str(order) if type(order) in (str, int) else ""
    except (ValueError, RecursionError):
        raise RequestError("401 Unauthorized", "Invalid webhook authentication.") from None
    if not ORDER_ID.fullmatch(order_id):
        raise RequestError("400 Bad Request", "Invalid fulfillment order ID.")
    with closing(connect(DATABASE, timeout=1)) as conn:
        _record_delivery(conn, shop, order_id, delivery_id, int(time.time()))
    return {"accepted": True}


def _cursor_signature(secret, shop, value):
    return hmac.digest(secret, b"shipment-cursor\0" + shop.encode() + b"\0" + value, "sha256")


def _encode_cursor(number, secret, shop):
    value = number.encode()
    signed = _cursor_signature(secret, shop, value) + value
    return base64.urlsafe_b64encode(signed).decode("ascii").rstrip("=")


def _decode_cursor(cursor, secret, shop):
    if not CURSOR.fullmatch(cursor):
        raise ValueError
    raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
    signature, value = raw[:32], raw[32:]
    if not value or not hmac.compare_digest(signature, _cursor_signature(secret, shop, value)):
        raise ValueError
    return value.decode()


def _shipment_page(env, code, shop):
    secret = _shop_secret("TRACKER_API_TOKEN", code)
    authorization = env.get("HTTP_AUTHORIZATION", "")
    scheme, _, supplied = authorization.partition(" ")
    if not secret or scheme.lower() != "bearer" or not hmac.compare_digest(secret, supplied.encode()):
        raise RequestError("401 Unauthorized", "Invalid API authentication.", [("WWW-Authenticate", "Bearer")])
    try:
        raw_query = env.get("QUERY_STRING", "")
        if len(raw_query) > 1200:
            raise ValueError
        query = parse_qs(raw_query, keep_blank_values=True, max_num_fields=2)
        if query.keys() - {"limit", "cursor"} or any(len(values) != 1 for values in query.values()):
            raise ValueError
        limit = query.get("limit", ["50"])[0]
        if not re.fullmatch(r"[1-9][0-9]{0,2}", limit) or int(limit) > MAX_PAGE_SIZE:
            raise ValueError
        limit = int(limit)
        after = _decode_cursor(query["cursor"][0], secret, shop) if "cursor" in query else ""
    except ValueError:
        raise RequestError("400 Bad Request", "Invalid shipment page.") from None
    with closing(connect(DATABASE, timeout=1)) as conn:
        rows = conn.execute("""
            SELECT s.number,s.status,s.carrier,s.eta,summary.last_scan
            FROM shipments s LEFT JOIN shipment_summary summary USING(shop,number)
            WHERE s.shop=? AND s.number>? ORDER BY s.number LIMIT ?
        """, (shop, after, limit + 1)).fetchall()
    contents = [
        {
            "tracking_number": number, "carrier": carrier or None,
            "status": canonical_status(status) or "unknown",
            "latest_scan_at": scan, "estimated_delivery_date": public_eta(eta),
        }
        for number, status, carrier, eta, scan in rows[:limit]
    ]
    next_cursor = _encode_cursor(rows[limit - 1][0], secret, shop) if len(rows) > limit else None
    return {"shipments": contents, "next_cursor": next_cursor}


def integration_application(env, start_response):
    route = env["PATH_INFO"].split("/")
    try:
        match route:
            case ["", "hooks", code] if code in STORES:
                if env["REQUEST_METHOD"] != "POST":
                    raise RequestError("405 Method Not Allowed", "Use POST.", [("Allow", "POST")])
                result = _webhook(env, code, STORES[code][0])
            case ["", "api", code, "shipments"] if code in STORES:
                if env["REQUEST_METHOD"] != "GET":
                    raise RequestError("405 Method Not Allowed", "Use GET.", [("Allow", "GET")])
                result = _shipment_page(env, code, STORES[code][0])
            case _:
                raise RequestError("404 Not Found", "Endpoint not found.")
        status, extra = "200 OK", []
    except RequestError as error:
        status, extra, result = error.status, error.headers, {"error": str(error)}
    except sqlite3.Error:
        status, extra, result = "503 Service Unavailable", [("Retry-After", "5")], {"error": "Database unavailable."}
    body = json.dumps(result, ensure_ascii=True, separators=(",", ":")).encode()
    headers = private_headers("application/json")
    headers.append(("Content-Length", str(len(body))))
    start_response(status, headers + list(extra))
    return [body]
