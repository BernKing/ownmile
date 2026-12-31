"""Delete old orders, or one order on request, together with everything stored about its parcels.

Without --apply nothing changes and only counts are printed. Existing backups are not rewritten.
An erased order can come back if it changes in Shopify and is imported again.
"""
import argparse
from contextlib import closing
from datetime import datetime, timedelta, UTC
import json
import os
import sqlite3
import sys
from pathlib import Path

from ownmile.storefront.feedback import parcel_hash
from ownmile.shopify_integration.shopify_sync import shop_domain
from ownmile.tracking.db import DEFAULT_DB, connect, connect_readonly

MIN_DAYS = 30
BATCH = 50  # Short transactions keep customer lookups responsive during a large cleanup.
_BY_SHOP = ("status_hook_outbox", "operator_alerts_sent")
_BY_WORKER = ("lastscanned_tracking", "carrier_tracking")


class CheckpointBusy(sqlite3.OperationalError):
    """The logical deletion committed, but SQLite could not truncate the WAL."""


def matching(conn, *, shop=None, older_than=None, order=None):
    """Return (shop, order_id) pairs. Orders imported without a purchase date never match by age."""
    if order is not None:
        name = order.strip().lstrip("#").casefold()
        if not shop or not name:
            raise ValueError("A store and a non-empty order name are required.")
        matches = [tuple(row) for row in conn.execute(
            "SELECT shop, order_id FROM orders WHERE shop=? AND name=? LIMIT 2", (shop, name))]
        if len(matches) > 1:
            raise ValueError("The order name is ambiguous in this store. Review the matching orders first.")
        return matches
    cutoff = (datetime.now(UTC).date() - timedelta(days=older_than)).isoformat()
    return [tuple(row) for row in conn.execute(
        "SELECT shop, order_id FROM order_dates WHERE created_date < ? AND (? IS NULL OR shop=?)",
        (cutoff, shop, shop))]


def delete(conn, orders):
    """Remove the orders and return how many shipments went with them. A shipment shared with a kept order stays."""
    conn.execute("PRAGMA secure_delete=ON")
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    shipments = 0
    for start in range(0, len(orders), BATCH):
        with conn:
            for shop, order_id in orders[start:start + BATCH]:
                numbers = [row[0] for row in conn.execute(
                    "SELECT number FROM parcels WHERE shop=? AND order_id=?", (shop, order_id))]
                # Dates, products, customer link, evidence and queued notifications follow by foreign key.
                conn.execute("DELETE FROM orders WHERE shop=? AND order_id=?", (shop, order_id))
                conn.execute("DELETE FROM shopify_order_queue WHERE shop=? AND order_id=?",
                             (shop, order_id.rsplit("/", 1)[-1]))
                if "payment_exports" in tables:
                    conn.execute("DELETE FROM payment_exports WHERE shop=? AND order_id=?", (shop, order_id))
                for number in numbers:
                    gone = conn.execute("""DELETE FROM shipments WHERE shop=? AND number=? AND NOT EXISTS
                        (SELECT 1 FROM parcels WHERE shop=? AND number=?)""", (shop, number, shop, number)).rowcount
                    if not gone:
                        continue
                    shipments += 1
                    for table in tables.intersection(_BY_SHOP):
                        conn.execute(f"DELETE FROM {table} WHERE shop=? AND number=?", (shop, number))
                    if "delivery_feedback" in tables:
                        conn.execute("DELETE FROM delivery_feedback WHERE shop=? AND parcel_hash=?",
                                     (shop, parcel_hash(shop, number)))
                    for table in tables.intersection(_BY_WORKER):
                        conn.execute(f"""DELETE FROM {table} WHERE number=upper(trim(?)) AND NOT EXISTS
                            (SELECT 1 FROM shipments s WHERE upper(trim(s.number))=upper(trim(?)))""", (number, number))
    if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
        raise CheckpointBusy("Deletion committed, but the WAL is busy. Retry pruning after readers finish.")
    return shipments


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, default=os.environ.get("TRACKING_DB", DEFAULT_DB))
    parser.add_argument("--shop", type=shop_domain, help="limit to one store; required with --order")
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--older-than", type=int, metavar="DAYS", help=f"orders placed more than DAYS ago, at least {MIN_DAYS}")
    choice.add_argument("--order", help="one order by name, for example #1001")
    parser.add_argument("--apply", action="store_true", help="delete; the default only counts")
    args = parser.parse_args()
    if args.older_than is not None and args.older_than < MIN_DAYS:
        parser.error(f"--older-than must be at least {MIN_DAYS}")
    if args.order is not None and not args.shop:
        parser.error("--order needs --shop")
    path = args.db.resolve(strict=True)
    with closing(connect(path) if args.apply else connect_readonly(path)) as conn:
        try:
            orders = matching(conn, shop=args.shop, older_than=args.older_than, order=args.order)
        except ValueError as error:
            parser.error(str(error))
        undated = conn.execute("SELECT count(*) FROM orders LEFT JOIN order_dates USING(shop,order_id) "
                               "WHERE created_date IS NULL").fetchone()[0]
        result = {"orders": len(orders), "deleted": args.apply, "orders_without_date": undated}
        if args.apply:
            try:
                result["shipments"] = delete(conn, orders)
            except CheckpointBusy as error:
                print(str(error), file=sys.stderr)
                return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
