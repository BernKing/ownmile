"""Opt-in shipment emails via Klaviyo flows or a dedicated signed webhook."""

import argparse
from contextlib import closing
from datetime import datetime, UTC
from http.client import HTTPException
import json
import os
from pathlib import Path
import time

from ownmile.operations.status_hooks import MAX_BATCH, REQUEST_TIMEOUT, signed_sender
from ownmile.providers.http_pool import HTTPSPool, HTTPStatusError, bounded_flock
from ownmile.shopify_integration.oauth_token import token_from_env
from ownmile.shopify_integration.shop_registry import tracking_pages
from ownmile.shopify_integration.shopify_sync import DEFAULT_DB, Shopify, SyncError, shop_domain, token_env
from ownmile.shopify_integration.shopify_writeback import page_url
from ownmile.tracking.db import connect, connect_readonly, email_hash

STATES = ("in_transit", "out_for_delivery", "available_for_pickup", "delivery_attempted",
          "delivery_failed", "exception", "delayed", "delivered", "return_in_progress", "returned")
RECIPIENTS = """query NotificationOrders($ids: [ID!]!) {
  shop { myshopifyDomain }
  nodes(ids: $ids) {
    ... on Order { id email name cancelledAt fulfillments { status trackingInfo { number } } }
  }
}"""


def enable(conn, shop, channel, states):
    """Only capture transitions on shipments already attached to one order."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS notification_routes (
            shop TEXT, channel TEXT, status TEXT, PRIMARY KEY(shop, channel, status))""")
        conn.execute("""CREATE TABLE IF NOT EXISTS notification_outbox (
            shop TEXT, channel TEXT, number TEXT, status TEXT, order_id TEXT, email_hash TEXT,
            event_id TEXT, occurred_at INTEGER, ready_at INTEGER, attempts INTEGER DEFAULT 0,
            PRIMARY KEY(shop,number,channel),
            FOREIGN KEY(shop,order_id,number) REFERENCES parcels ON DELETE CASCADE)""")
        conn.execute("""CREATE INDEX IF NOT EXISTS notification_ready
                        ON notification_outbox(shop,channel,ready_at)""")
        conn.execute("""CREATE INDEX IF NOT EXISTS notification_parcel
                        ON notification_outbox(shop,order_id,number)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS notification_sent (
            shop TEXT, order_id TEXT, number TEXT, channel TEXT, status TEXT,
            PRIMARY KEY(shop,order_id,number,channel,status),
            FOREIGN KEY(shop,order_id,number) REFERENCES parcels ON DELETE CASCADE)""")
        conn.execute("DROP TRIGGER IF EXISTS notification_change")
        conn.execute("""CREATE TRIGGER notification_change AFTER UPDATE OF status ON shipments
            WHEN OLD.status IS NOT NEW.status AND EXISTS (
                SELECT 1 FROM notification_routes WHERE shop=NEW.shop)
            BEGIN
                DELETE FROM notification_outbox WHERE shop=NEW.shop AND number=NEW.number;
                INSERT INTO notification_outbox
                    (shop,channel,number,status,order_id,email_hash,event_id,occurred_at,ready_at)
                SELECT NEW.shop,r.channel,NEW.number,NEW.status,p.order_id,o.email_hash,
                       lower(hex(randomblob(16))),unixepoch(),unixepoch()
                FROM notification_routes r JOIN parcels p ON p.shop=r.shop
                JOIN orders o USING(shop,order_id)
                JOIN order_dates d USING(shop,order_id)
                WHERE r.shop=NEW.shop AND r.status=NEW.status AND p.number=NEW.number
                  AND d.created_date BETWEEN date('now','-45 days') AND date('now','+1 day')
                  AND NOT EXISTS (SELECT 1 FROM notification_sent s WHERE s.shop=NEW.shop
                    AND s.order_id=p.order_id AND s.number=NEW.number AND s.channel=r.channel AND s.status=NEW.status)
                  AND (SELECT count(*) FROM parcels WHERE shop=NEW.shop AND number=NEW.number COLLATE NOCASE)=1;
            END""")
        conn.execute("DELETE FROM notification_routes WHERE shop=? AND channel=?", (shop, channel))
        conn.executemany("INSERT INTO notification_routes VALUES(?,?,?)",
                         [(shop, channel, state) for state in set(states)])
        conn.execute("""DELETE FROM notification_outbox WHERE shop=? AND channel=? AND status NOT IN
                        (SELECT status FROM notification_routes WHERE shop=? AND channel=?)""",
                     (shop, channel, shop, channel))
        if not conn.execute("SELECT 1 FROM notification_routes LIMIT 1").fetchone():
            conn.execute("DROP TRIGGER notification_change")


def klaviyo_sender(pool, key):
    def send(event):
        payload = {"data": {"type": "event", "attributes": {
            "unique_id": event["event_id"], "time": event["time"],
            "metric": {"data": {"type": "metric", "attributes": {"name": "Shipment Updated"}}},
            "profile": {"data": {"type": "profile", "attributes": {"email": event["email"]}}},
            "properties": event["properties"],
        }}}
        try:
            status, _, _ = pool.request("POST", "https://a.klaviyo.com/api/events",
                headers={"Authorization": f"Klaviyo-API-Key {key}", "revision": "2026-10-15",
                         "Content-Type": "application/vnd.api+json", "Accept": "application/vnd.api+json"},
                body=json.dumps(payload).encode(), timeout=REQUEST_TIMEOUT, max_bytes=65536,
                idempotent=True)  # Klaviyo drops a repeated unique_id.
            return status == 202
        except (HTTPStatusError, HTTPException, OSError):
            return False
    return send


def sender(shop, channel, pool):
    suffix = shop.split(".")[0].replace("-", "_").upper()
    if channel == "klaviyo":
        var = f"KLAVIYO_PRIVATE_KEY_{suffix}"
        key = os.environ.get(var, "").strip()
        if not key:
            raise ValueError(f"Set {var} in the worker environment.")
        return klaviyo_sender(pool, key)
    post = signed_sender(f"TRACKER_EMAIL_URL_{suffix}", f"TRACKER_EMAIL_SECRET_{suffix}")
    return lambda event: post(event["event_id"], json.dumps(event).encode(), int(time.time()))


def ready(conn, shop, channel, limit=5):
    if not conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='notification_outbox'").fetchone():
        return []
    return conn.execute("""SELECT * FROM notification_outbox WHERE shop=? AND channel=?
                           AND ready_at<=unixepoch() ORDER BY ready_at LIMIT ?""",
                        (shop, channel, limit)).fetchall()


def verified(conn, row, order):
    if not order or order["cancelledAt"] or not order["email"] or email_hash(order["email"]) != row["email_hash"]:
        return False
    if not any((t["number"] or "").strip() == row["number"] for f in order["fulfillments"]
               if f["status"] != "CANCELLED" for t in f["trackingInfo"]):
        return False
    # Recheck after network I/O. A new status, a reassignment or a shared number invalidates this email.
    return conn.execute("""SELECT 1 FROM notification_outbox q JOIN orders o USING(shop,order_id,email_hash)
        JOIN shipments s USING(shop,number,status)
        WHERE q.shop=? AND q.channel=? AND q.number=? AND q.event_id=?
        AND (SELECT count(*) FROM parcels WHERE shop=q.shop AND number=q.number COLLATE NOCASE)=1""",
        (row["shop"], row["channel"], row["number"], row["event_id"])).fetchone() is not None


def deliver(conn, client, batch, base, send):
    now = int(time.time())
    ids = list(dict.fromkeys(r["order_id"] for r in batch if now - r["occurred_at"] < 86400))
    orders = {}
    if ids:
        result = client.request(RECIPIENTS, {"ids": ids})
        if result["shop"]["myshopifyDomain"] != client.shop:
            raise SyncError("Unexpected Shopify store")
        # Missing orders have explicit null slots. A partial batch is not evidence of cancellation.
        nodes = result.get("nodes")
        if not isinstance(nodes, list) or len(nodes) != len(ids):
            raise SyncError("Incomplete Shopify recipient batch")
        for order in nodes:
            if order is None:
                continue
            if not isinstance(order, dict) or order.get("id") not in ids or order["id"] in orders:
                raise SyncError("Unexpected Shopify recipient order")
            orders[order["id"]] = order
    sent = skipped = failed = 0
    for row in batch:
        order = orders.get(row["order_id"])
        key = (row["shop"], row["channel"], row["number"], row["event_id"])
        accepted = False
        if row["shop"] != client.shop:
            raise SyncError("Wrong notification shop")
        if now - row["occurred_at"] >= 86400 or not verified(conn, row, order):
            skipped += 1
        elif send({"event_id": row["event_id"], "email": order["email"],
                   "time": datetime.fromtimestamp(row["occurred_at"], UTC).isoformat(),
                   "properties": {"shop": client.shop, "order_name": order["name"], "status": row["status"],
                                  "tracking_url": page_url(base, row["number"])}}):
            accepted = True
            sent += 1
        else:
            failed += 1
            delay = min(3600, 60 * 2 ** min(6, row["attempts"]))
            with conn:
                conn.execute("""UPDATE notification_outbox SET attempts=attempts+1,ready_at=unixepoch()+?
                    WHERE shop=? AND channel=? AND number=? AND event_id=?""", (delay, *key))
            continue
        with conn:
            if accepted:
                conn.execute("""INSERT OR IGNORE INTO notification_sent
                    SELECT shop,order_id,number,?,? FROM parcels WHERE shop=? AND order_id=? AND number=?""",
                    (row["channel"], row["status"], row["shop"], row["order_id"], row["number"]))
                conn.execute("""DELETE FROM notification_outbox WHERE shop=? AND channel=? AND number=?
                                AND order_id=? AND status=?""", (*key[:3], row["order_id"], row["status"]))
            else:
                conn.execute("DELETE FROM notification_outbox WHERE shop=? AND channel=? AND number=? AND event_id=?", key)
    return sent, skipped, failed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=os.environ.get("TRACKING_DB", DEFAULT_DB))
    parser.add_argument("--shop", type=shop_domain, required=True)
    parser.add_argument("--channel", choices=("klaviyo", "webhook"), required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("enable").add_argument("--states", nargs="+", choices=STATES, default=STATES)
    commands.add_parser("disable", help="Stop capture and discard pending emails for this channel")
    run = commands.add_parser("deliver")
    run.add_argument("--send", action="store_true", help="Allow Shopify reads and delivery")
    run.add_argument("--limit", type=int, default=5, choices=range(1, MAX_BATCH+1), metavar="1–25")
    args = parser.parse_args()
    shop, channel, path = args.shop, args.channel, args.db.resolve()
    if not path.is_file():
        parser.error("Use an existing tracker database.")
    if args.command == "deliver" and not args.send:
        with closing(connect_readonly(path)) as conn:
            print(f"Preview only. Next batch has {len(ready(conn, shop, channel, args.limit))} queued updates.")
        return 0
    os.umask(0o077)
    with bounded_flock(f"{path}.{shop}.{channel}.lock", wait_seconds=0) as acquired:
        if not acquired:
            parser.error("Notification worker already running.")
        with closing(connect(path)) as conn:
            if args.command != "deliver":
                enable(conn, shop, channel, args.states if args.command == "enable" else ())
                print(f"{channel} notifications {args.command}d.")
                return 0
            batch = ready(conn, shop, channel, args.limit)
            if not batch:
                print("No updates ready.")
                return 0
            with closing(HTTPSPool()) as pool:
                try:
                    send = sender(shop, channel, pool)
                except ValueError as error:
                    parser.error(str(error))
                try:
                    base = tracking_pages().get(shop)
                    if not base:
                        parser.error("Set the shop's HTTPS tracking_url in TRACKER_STORES_FILE.")
                    token, refresh = os.environ.get(token_env(shop)), None
                    if not token:
                        token, refresh = token_from_env(shop)
                    if not token:
                        parser.error(f"Set {token_env(shop)} or Shopify OAuth credentials.")
                    with closing(Shopify(shop, token, token_refresh=refresh)) as client:
                        sent, skipped, failed = deliver(conn, client, batch, base, send)
                except (KeyError, ValueError, RuntimeError, HTTPException, OSError):
                    parser.error("Check notification credentials, shop configuration and Shopify access. Queue retained.")
            print(f"Accepted {sent}. Skipped {skipped}. Deferred {failed}.")
            return int(failed > 0)


if __name__ == "__main__":
    raise SystemExit(main())
