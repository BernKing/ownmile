"""Loopback-only entry point for signed lastscanned watch wakeups."""

import argparse
from contextlib import closing
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from wsgiref.simple_server import WSGIRequestHandler, make_server

from ownmile.operations.http_headers import private_headers
from ownmile.operations.signatures import matches, signing_keys
from ownmile.operations.webhook_body import decode_event
from ownmile.providers.carrier import NUMBER
from ownmile.providers.lastscanned import NEVER, WATCH_ID
from ownmile.shopify_integration.shopify_sync import DEFAULT_DB


DATABASE = Path(os.environ.get("TRACKING_DB", DEFAULT_DB))
PATH = "/hooks/lastscanned"
EVENT_TYPES = {"tracking.updated", "watch.ended"}
EVENT_ID = re.compile(r"evt_[A-Za-z0-9_-]{1,124}")
SIGNATURE = re.compile(r"t=([0-9]{1,12}),[ \t]*v1=([a-fA-F0-9]{64})")
HOST = re.compile(r"(?:localhost|127\.0\.0\.1)(?::[0-9]{1,5})?", re.IGNORECASE | re.ASCII)
SIGNATURE_TOLERANCE = 300
RECEIPT_TTL = 31 * 86400
MAX_BODY = 1024 * 1024


def local_request(env):
    try:
        peer = ipaddress.ip_address(env.get("REMOTE_ADDR", ""))
    except ValueError:
        return False
    return peer.is_loopback and HOST.fullmatch(env.get("HTTP_HOST", "")) is not None


def valid_signature(raw, header, secret, now):
    fields = SIGNATURE.fullmatch(header)
    if not fields or not secret:
        return False
    signed_at, supplied = fields.groups()
    if abs(now - int(signed_at)) >= SIGNATURE_TOLERANCE:
        return False
    message = signed_at.encode("ascii") + b"." + raw
    return matches(signing_keys(secret), message, supplied.lower().encode("ascii"), "Lastscanned webhook")


def wake(conn, event_id, watch_id, number, now):
    receipt = hashlib.sha256(event_id.encode("ascii")).digest()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("""
            SELECT 1 FROM sqlite_schema WHERE type='table' AND name='lastscanned_tracking'
        """).fetchone():
            return
        known_watch = """
            tracking.watch_id = ? AND tracking.number = ? AND tracking.registered = 1
            AND tracking.next_check < ?
            AND EXISTS (
                SELECT 1 FROM shipments s
                WHERE upper(trim(s.number)) = tracking.number
                  AND coalesce(s.carrier, '') = tracking.source_carrier
                  AND coalesce(s.status, '') NOT IN ('delivered', 'returned')
            )
        """
        if not conn.execute(f"""
            SELECT 1 FROM lastscanned_tracking tracking WHERE {known_watch} LIMIT 1
        """, (watch_id, number, NEVER)).fetchone():
            return
        conn.execute("""
            CREATE TABLE IF NOT EXISTS lastscanned_webhook_receipts (
                delivery_hash BLOB PRIMARY KEY NOT NULL, expires_at INTEGER NOT NULL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS lastscanned_receipts_expiry
            ON lastscanned_webhook_receipts (expires_at)
        """)
        conn.execute("""
            DELETE FROM lastscanned_webhook_receipts
            WHERE delivery_hash IN (
                SELECT delivery_hash FROM lastscanned_webhook_receipts
                WHERE expires_at <= ? ORDER BY expires_at LIMIT 100
            )
        """, (now,))
        inserted = conn.execute("""
            INSERT INTO lastscanned_webhook_receipts VALUES (?, ?)
            ON CONFLICT(delivery_hash) DO UPDATE SET expires_at = excluded.expires_at
            WHERE lastscanned_webhook_receipts.expires_at <= ?
        """, (receipt, now + RECEIPT_TTL, now))
        if inserted.rowcount:
            # Every new wakeup changes the due value, including during an in-flight poll.
            conn.execute(f"""
                UPDATE lastscanned_tracking AS tracking
                SET next_check = min(next_check, 0) - 1
                WHERE {known_watch}
            """, (watch_id, number, NEVER))


def receive(env):
    if not local_request(env):
        return "403 Forbidden", [], {"error": "Loopback access only."}
    if env.get("PATH_INFO") != PATH:
        return "404 Not Found", [], {"error": "Endpoint not found."}
    if env.get("REQUEST_METHOD") != "POST":
        return "405 Method Not Allowed", [("Allow", "POST")], {"error": "Use POST."}
    secret = os.environ.get("LASTSCANNED_WEBHOOK_SECRET", "").encode()
    if not signing_keys(secret):
        return "503 Service Unavailable", [], {"error": "Receiver is disabled."}
    if env.get("CONTENT_TYPE", "").split(";", 1)[0].strip().lower() != "application/json":
        return "415 Unsupported Media Type", [], {"error": "Expected JSON."}
    size = env.get("CONTENT_LENGTH") or ""
    if not size.isascii() or not size.isdecimal():
        return "411 Length Required", [], {"error": "A content length is required."}
    if len(size) > 7 or int(size) > MAX_BODY:
        return "413 Payload Too Large", [], {"error": "Webhook payload is too large."}
    length = int(size)
    try:
        raw = env["wsgi.input"].read(length)
    except (TimeoutError, BlockingIOError):
        return "408 Request Timeout", [], {"error": "Request timed out."}
    if len(raw) != length:
        return "400 Bad Request", [], {"error": "Incomplete webhook payload."}
    now = int(time.time())
    if not valid_signature(raw, env.get("HTTP_LASTSCANNED_SIGNATURE", ""), secret, now):
        return "401 Unauthorized", [], {"error": "Invalid webhook authentication."}
    try:
        event = decode_event(raw)
    except (UnicodeError, ValueError, RecursionError):
        event = None
    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
        return "400 Bad Request", [], {"error": "Invalid webhook event."}
    if event["type"] == "webhook.test":
        return "200 OK", [], {"accepted": True}
    event_id = event.get("id")
    claimed_id = env.get("HTTP_LASTSCANNED_EVENT_ID")
    data = event.get("data")
    watch = data.get("watch") if isinstance(data, dict) else None
    watch_id = watch.get("id") if isinstance(watch, dict) else None
    number = watch.get("trackingNumber") if isinstance(watch, dict) else None
    if (
        event["type"] not in EVENT_TYPES
        or not isinstance(event_id, str) or not EVENT_ID.fullmatch(event_id)
        or (claimed_id is not None and claimed_id != event_id)
        or not isinstance(watch_id, str) or not WATCH_ID.fullmatch(watch_id)
        or not isinstance(number, str) or not NUMBER.fullmatch(number)
    ):
        return "400 Bad Request", [], {"error": "Invalid webhook event."}
    with closing(sqlite3.connect(DATABASE.resolve().as_uri() + "?mode=rw", uri=True, timeout=1)) as conn:
        wake(conn, event_id, watch_id, number, now)
    return "200 OK", [], {"accepted": True}


def application(env, start_response):
    try:
        status, headers, result = receive(env)
    except sqlite3.Error:
        status, headers, result = "503 Service Unavailable", [("Retry-After", "5")], {"error": "Database unavailable."}
    payload = json.dumps(result, separators=(",", ":")).encode()
    headers.append(("Content-Length", str(len(payload))))
    start_response(status, headers + private_headers("application/json"))
    return [payload]


class QuietHandler(WSGIRequestHandler):
    # Bound idle reads on the single-threaded loopback listener.
    timeout = 5

    def log_message(self, *args):
        pass


def main():
    global DATABASE
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DATABASE)
    parser.add_argument("--port", type=int, default=18373)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("choose a port between 1 and 65535")
    DATABASE = args.db
    with make_server("127.0.0.1", args.port, application, handler_class=QuietHandler) as server:
        server.serve_forever()


if __name__ == "__main__":
    raise SystemExit(main())
