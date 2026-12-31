"""Opt-in local outbox for outbound shipment status webhooks."""

import argparse
from contextlib import closing
import fcntl
import hashlib
import hmac
from http.client import HTTPException
import json
import os
from pathlib import Path
import time
from urllib.parse import urlsplit

from ownmile.tracking.db import connect
from ownmile.providers.http_pool import HTTPSPool, HTTPStatusError
from ownmile.shopify_integration.shopify_sync import DEFAULT_DB, shop_domain
from ownmile.operations.tracking_settings import STATES


MAX_BATCH = 25
REQUEST_TIMEOUT = 5
BASE_DELAY = 30
MAX_DELAY = 6 * 60 * 60
_KNOWN_STATES = repr(tuple(STATES))


def _status(column):
    return f"CASE WHEN {column} IN {_KNOWN_STATES} THEN {column} ELSE 'unknown' END"


def _capture_trigger(name, operation, kind, previous="NULL", changed="1"):
    return f"""
        CREATE TRIGGER IF NOT EXISTS {name} AFTER {operation} ON shipments
        WHEN NEW.number IS NOT NULL AND length(NEW.number)>0 AND ({changed})
            AND EXISTS (SELECT 1 FROM status_hook_shops WHERE shop=NEW.shop)
        BEGIN
            INSERT INTO status_hook_outbox
                (event_id, shop, number, kind, previous_status, status, occurred_at, ready_at)
            VALUES (lower(hex(randomblob(16))), NEW.shop, NEW.number, '{kind}', {previous},
                    {_status("NEW.status")}, unixepoch(), unixepoch());
        END
    """


_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS status_hook_shops (shop TEXT PRIMARY KEY NOT NULL)",
    """CREATE TABLE IF NOT EXISTS status_hook_outbox (
           sequence INTEGER PRIMARY KEY, event_id TEXT NOT NULL UNIQUE, shop TEXT NOT NULL,
           number TEXT NOT NULL, kind TEXT NOT NULL, previous_status TEXT, status TEXT NOT NULL,
           occurred_at INTEGER NOT NULL, ready_at INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0
       )""",
    """CREATE INDEX IF NOT EXISTS status_hook_ready ON status_hook_outbox(shop, ready_at, sequence)""",
    _capture_trigger("status_hook_insert", "INSERT", "shipment.created"),
    _capture_trigger("status_hook_change", "UPDATE OF status", "shipment.status_changed",
                     _status("OLD.status"), f'{_status("OLD.status")} <> {_status("NEW.status")}'),
)


def _installed(conn):
    return conn.execute("""
        SELECT 1 FROM sqlite_schema WHERE type='table' AND name='status_hook_shops'
    """).fetchone() is not None


def enable(conn, shop):
    """Start recording future changes for a shop without replaying old shipments."""
    shop = shop_domain(shop)
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        for statement in _SCHEMA:
            conn.execute(statement)
        conn.execute("INSERT INTO status_hook_shops VALUES(?) ON CONFLICT(shop) DO NOTHING", (shop,))


def disable(conn, shop):
    """Pause capture and delivery while retaining already queued events."""
    shop = shop_domain(shop)
    if _installed(conn):
        with conn:
            conn.execute("DELETE FROM status_hook_shops WHERE shop=?", (shop,))


def _enabled(conn, shop):
    return _installed(conn) and conn.execute(
        "SELECT 1 FROM status_hook_shops WHERE shop=?", (shop,)
    ).fetchone() is not None


def _environment_keys(shop):
    suffix = shop.split(".", 1)[0].upper().replace("-", "_")
    return f"TRACKER_STATUS_HOOK_URL_{suffix}", f"TRACKER_STATUS_HOOK_SECRET_{suffix}"


def _endpoint(url):
    if not url or len(url) > 2000 or "\\" in url or any(ord(char) <= 32 or ord(char) >= 127 for char in url):
        raise ValueError("Configure a trusted HTTPS webhook URL.")
    target = urlsplit(url)
    if (target.scheme != "https" or not target.hostname or target.username is not None
            or target.password is not None or "#" in url or target.port == 0):
        raise ValueError("Configure a trusted HTTPS webhook URL.")
    return target.geturl()


def sender_for_shop(shop, env=None):
    """Build a sender for the one HTTPS recipient configured by an operator."""
    return signed_sender(*_environment_keys(shop_domain(shop)), env)


def signed_sender(url_key, secret_key, env=None):
    env = os.environ if env is None else env
    try:
        endpoint = _endpoint(env.get(url_key, ""))
    except ValueError as error:
        raise ValueError(f"Set {url_key} to a trusted HTTPS endpoint.") from error
    secret = env.get(secret_key, "").encode()
    if len(secret) < 32:
        raise ValueError(f"Set {secret_key} to a secret of at least 32 bytes.")
    pool = HTTPSPool(max_idle=1)

    def send(event_id, body, timestamp):
        signed = str(timestamp).encode("ascii") + b"." + body
        digest = hmac.new(secret, signed, hashlib.sha256).hexdigest()
        headers = {
            "Content-Type": "application/json",
            "X-Tracker-Event-Id": event_id,
            "X-Tracker-Timestamp": str(timestamp),
            "X-Tracker-Signature": f"sha256={digest}",
        }
        try:
            # Receivers deduplicate on the event ID, so repeating a delivery is safe.
            pool.request("POST", endpoint, body=body, headers=headers, timeout=REQUEST_TIMEOUT,
                         max_bytes=64 * 1024, idempotent=True)
        except (HTTPStatusError, HTTPException, OSError):
            return False
        return True

    return send


def deliver(conn, shop, send, *, limit=MAX_BATCH, clock=time.time):
    """Try a bounded batch, retaining stable event IDs for at-least-once delivery."""
    shop = shop_domain(shop)
    if not 1 <= limit <= MAX_BATCH:
        raise ValueError(f"Limit must be between 1 and {MAX_BATCH}.")
    if not _enabled(conn, shop):
        return 0, 0
    ready = conn.execute("""
        SELECT event_id, shop, number, kind, previous_status, status, occurred_at, attempts
        FROM status_hook_outbox WHERE shop=? AND ready_at<=?
        ORDER BY ready_at, sequence LIMIT ?
    """, (shop, int(clock()), limit)).fetchall()
    delivered = failed = 0
    for event in ready:
        body = json.dumps({
            "version": 1, "event_id": event["event_id"], "event": event["kind"],
            "occurred_at": event["occurred_at"], "shop": event["shop"],
            "tracking_number": event["number"], "status": event["status"],
            "previous_status": event["previous_status"],
        }, separators=(",", ":")).encode()
        if send(event["event_id"], body, int(clock())):
            with conn:
                conn.execute("DELETE FROM status_hook_outbox WHERE shop=? AND event_id=?",
                             (shop, event["event_id"]))
            delivered += 1
        else:
            delay = min(MAX_DELAY, BASE_DELAY * (2 ** min(event["attempts"], 10)))
            with conn:
                conn.execute("""UPDATE status_hook_outbox SET attempts=attempts+1, ready_at=?
                                WHERE shop=? AND event_id=?""",
                             (int(clock()) + delay, shop, event["event_id"]))
            failed += 1
    return delivered, failed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=os.environ.get("TRACKING_DB", DEFAULT_DB))
    parser.add_argument("--shop", type=shop_domain, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("enable", help="Capture future status changes for this shop")
    commands.add_parser("disable", help="Pause capture and delivery for this shop")
    run = commands.add_parser("deliver", help="Attempt one batch of queued deliveries")
    run.add_argument("--limit", type=int, choices=range(1, MAX_BATCH + 1), default=MAX_BATCH,
                     metavar=f"1–{MAX_BATCH}")
    args = parser.parse_args(argv)
    path = args.db.resolve()
    os.umask(0o077)
    if args.command == "enable":
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    elif not path.is_file():
        parser.error("The tracking database does not exist.")
    with path.with_name(f"{path.name}.status-hooks.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("Another status webhook command is already running.")
        with closing(connect(path)) as conn:
            if args.command == "enable":
                enable(conn, args.shop)
                print("Capture enabled for future shipment events.")
            elif args.command == "disable":
                disable(conn, args.shop)
                print("Capture and delivery paused. Existing queued events retained.")
            elif not _enabled(conn, args.shop):
                print("Capture and delivery are disabled.")
            else:
                try:
                    sender = sender_for_shop(args.shop)
                except ValueError as error:
                    parser.error(str(error))
                delivered, failed = deliver(conn, args.shop, sender, limit=args.limit)
                print(f"Delivered {delivered}. Deferred for retry {failed}.")
                return int(failed > 0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
