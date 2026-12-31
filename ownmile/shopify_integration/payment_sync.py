"""Export confirmed tracking numbers for PayPal or Stripe.

Prints a summary by default. `--output` writes the pending records to a new CSV and `--mark-exported`
remembers them, so the next export lists only new parcels and changed statuses. This command never
contacts PayPal or Stripe.
"""
from __future__ import annotations

import argparse
from collections.abc import Iterable
from contextlib import closing
import csv
from datetime import datetime, timedelta, UTC
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unicodedata

from ownmile.operations.csv_export import safe_cell
from ownmile.tracking.db import connect, connect_readonly

# Codes from https://developer.paypal.com/docs/tracking/reference/carriers/. Carriers missing there use OTHER
# with the name, which PayPal accepts. Do not guess: PPL, for example, is a different company in that list.
PAYPAL_CARRIERS = {
    "4px": "FOUR_PX_EXPRESS",
    "cainiao": "CAINIAO",
    "ceska posta": "CESKA_CZ",
    "colissimo": "FR_COLIS",
    "correos": "CORREOS_ES",
    "correos express": "CORREOS_EXPRESS",
    "ctt": "PRT_CTT",
    "dhl": "DHL",
    "dpd": "DPD",
    "dpd poland": "DPD_POLAND",
    "dpd portugal": "DPD_PRT",
    "fedex": "FEDEX",
    "gls": "GLS",
    "inpost": "INPOST_PACZKOMATY",
    "la poste": "LA_POSTE_SUIVI",
    "landmark global": "LANDMARK_GLOBAL",
    "packeta": "PACKETA",
    "poczta polska": "PL_POCZTA_POLSKA",
    "royal mail": "ROYAL_MAIL",
    "sunyou": "SYPOST",
    "ups": "UPS",
    "usps": "USPS",
    "yanwen": "YANWEN",
    "yunexpress": "YUNEXPRESS",
    "zasilkovna": "PACKETA",
}
FIELDS = ("order_name", "order_id", "tracking_number", "carrier_code", "carrier_name", "status", "shop", "gateway")

PAYPAL_STATUS = {
    "picked_up": "SHIPPED",
    "in_transit": "SHIPPED",
    "customs_processing": "SHIPPED",
    "customs_cleared": "SHIPPED",
    "out_for_delivery": "SHIPPED",
    "available_for_pickup": "SHIPPED",
    "delivered": "DELIVERED",
}


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS payment_exports (
            shop TEXT NOT NULL,
            order_id TEXT NOT NULL,
            number TEXT NOT NULL,
            gateway TEXT NOT NULL,
            synced_status TEXT NOT NULL,
            synced_at INTEGER NOT NULL,
            PRIMARY KEY (shop, order_id, number, gateway)
        )
    """)


def map_carrier(name: str, gateway: str = "paypal") -> str:
    if gateway != "paypal":
        return name  # Stripe takes the carrier name as text.
    plain = "".join(c for c in unicodedata.normalize("NFKD", name.casefold()) if not unicodedata.combining(c))
    return PAYPAL_CARRIERS.get(" ".join(plain.split()), "OTHER")


def pending_records(
    conn: sqlite3.Connection,
    shop: str,
    *,
    gateway: str = "paypal",
    days: int = 30,
    limit: int = 100,
) -> list[dict]:
    """Return each order's parcels whose confirmed status is not exported yet. A shared parcel counts for every order."""
    if limit <= 0:
        return []
    cutoff = (datetime.now(UTC).date() - timedelta(days=days)).isoformat()
    has_sync = bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='payment_exports'"
    ).fetchone())
    synced: dict[tuple[str, str], str] = {}
    if has_sync:
        synced = {(order_id, number): status for order_id, number, status in conn.execute(
            "SELECT order_id, number, synced_status FROM payment_exports WHERE shop=? AND gateway=?",
            (shop, gateway),
        )}

    rows = conn.execute(
        """SELECT s.number, COALESCE(s.carrier, '') AS carrier, s.status,
                  p.order_id, o.name AS order_name,
                  lm.carrier AS lm_carrier, lm.suffix AS lm_suffix
           FROM order_dates d
           CROSS JOIN parcels p ON p.shop=d.shop AND p.order_id=d.order_id
           CROSS JOIN shipments s ON s.shop=p.shop AND s.number=p.number
           CROSS JOIN orders o ON o.shop=p.shop AND o.order_id=p.order_id
           LEFT JOIN shipment_last_mile lm ON lm.shop=s.shop AND lm.number=s.number
           WHERE d.shop=? AND d.created_date >= ?
             AND s.status IN ('picked_up','in_transit','customs_processing','customs_cleared',
                              'out_for_delivery','available_for_pickup','delivered')
             AND EXISTS (SELECT 1 FROM notification_tracking_evidence e
                         WHERE e.shop=s.shop AND e.number=s.number)
           ORDER BY d.created_date DESC, p.order_id, s.number""",
        (shop, cutoff),
    )

    out: list[dict] = []
    for number, carrier, status, order_id, order_name, lm_carrier, lm_number in rows:
        target_status = PAYPAL_STATUS.get(status, "SHIPPED")
        if synced.get((order_id, number)) == target_status:
            continue
        # Name the final carrier only with its own number. Otherwise the pair would not resolve.
        final = lm_carrier and len(lm_number or "") > 4
        name = lm_carrier if final else carrier
        out.append({
            "shop": shop,
            "number": number,
            "order_id": order_id,
            "order_name": order_name,
            "tracking_number": lm_number if final else number,
            "carrier_code": map_carrier(name, gateway),
            "carrier_name": name,
            "status": target_status,
            "gateway": gateway,
        })
        if len(out) >= limit:
            break
    return out


def mark_synced(conn: sqlite3.Connection, records: list[dict], *, now: int | None = None) -> int:
    if not records:
        return 0
    ensure_schema(conn)
    ts = int(time.time()) if now is None else int(now)
    with conn:
        conn.executemany(
            """INSERT INTO payment_exports(shop, order_id, number, gateway, synced_status, synced_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(shop, order_id, number, gateway) DO UPDATE SET
                   synced_status=excluded.synced_status, synced_at=excluded.synced_at""",
            [(r["shop"], r["order_id"], r["number"], r["gateway"], r["status"], ts) for r in records],
        )
    return len(records)


def _write_csv(path: Path, records: Iterable[dict]) -> None:
    # Publish only complete exports and wait for the directory entry before marking records.
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / "pending.csv"
        with open(staged, "x", encoding="utf-8", newline="", opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
            writer = csv.writer(file)
            writer.writerow(FIELDS)
            writer.writerows([safe_cell(str(record[field] or "")) for field in FIELDS] for record in records)
            file.flush()
            os.fsync(file.fileno())
        os.link(staged, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--shop", required=True)
    parser.add_argument("--gateway", choices=("paypal", "stripe"), default="paypal")
    parser.add_argument("--days", type=int, default=30, help="orders placed in this window")
    parser.add_argument("--limit", type=int, default=100, help="most records in one export")
    parser.add_argument("--output", type=Path, help="write the pending records to this new CSV file")
    parser.add_argument("--mark-exported", action="store_true", help="remember the records written to --output")
    args = parser.parse_args()
    if args.mark_exported and not args.output:
        parser.error("--mark-exported needs --output")

    with closing(connect(args.db.resolve(strict=True)) if args.mark_exported else connect_readonly(args.db)) as conn:
        records = pending_records(conn, args.shop, gateway=args.gateway, days=args.days, limit=args.limit)
        if args.output:
            try:
                _write_csv(args.output, records)
            except OSError as error:
                print(f"Could not finish export to {args.output}: {error.strerror}", file=sys.stderr)
                return 1
        if args.mark_exported:
            mark_synced(conn, records)
    print(json.dumps({
        "shop": args.shop, "gateway": args.gateway, "pending": len(records),
        "output": str(args.output) if args.output else None, "marked": args.mark_exported,
        "sample": [] if args.output else [{field: record[field] for field in FIELDS} for record in records[:5]],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
