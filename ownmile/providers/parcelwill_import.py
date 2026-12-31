"""Import one existing parcel's dated history from ParcelWILL (formerly ParcelPanel)."""

import argparse
from contextlib import closing
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
from urllib.parse import urlencode, urlsplit

from ownmile.providers.carrier import HISTORICAL_SOURCE, MAX_RESPONSE, NUMBER, objects
from ownmile.providers.http_pool import HTTPSPool, HTTPStatusError
from ownmile.tracking.db import connect
from ownmile.tracking.filters import _public_time, public_milestones
from ownmile.tracking.last_mile import record as record_last_mile
from ownmile.tracking.shipment_history import decode_events, scan_time
from ownmile.shopify_integration.shop_registry import HOST, load as load_registry
from ownmile.shopify_integration.shopify_sync import shop_domain


ORDER_URL = "https://open.parcelwill.com/api/v2/tracking/order"
ORDER_ID = re.compile(r"(?:gid://shopify/Order/)?([1-9][0-9]{0,19})")
STATUS = {
    "PENDING": "pending", "INFO_RECEIVED": "info_received", "IN_TRANSIT": "in_transit",
    "OUT_FOR_DELIVERY": "out_for_delivery", "READY_FOR_PICKUP": "available_for_pickup",
    "DELIVERED": "delivered", "FAILED_ATTEMPT": "delivery_attempted", "EXCEPTION": "exception",
    "EXPIRED": "expired", "RETURNING": "return_in_progress", "RETURNED": "returned",
}
LAST_MILE_CODES = {"PT-CTT": "CTT"}


class MigrationError(RuntimeError):
    pass


def configured_key(env_file):
    if env_file is None:
        return os.environ.get("PARCELWILL_API_KEY")
    for line in env_file.read_text().splitlines():
        name, _, value = line.partition("=")
        if name.removeprefix("export ").strip() == "PARCELWILL_API_KEY":
            parts = shlex.split(value, comments=True)
            return parts[0] if len(parts) == 1 else None
    return None


def read_order(order_id, key):
    try:
        with closing(HTTPSPool(max_idle=1)) as pool:
            _, _, body = pool.request("GET", ORDER_URL + "?" + urlencode({"order_id": order_id}), headers={
                "x-parcelpanel-api-key": key, "accept": "application/json", "user-agent": "ownmile",
            }, timeout=30, max_bytes=MAX_RESPONSE)
        if len(body) > MAX_RESPONSE:
            raise MigrationError("ParcelWILL response exceeds size limit")
        result = json.loads(body)
    except (HTTPStatusError, HTTPException, OSError, ValueError):
        raise MigrationError("ParcelWILL order read failed") from None
    return result.get("order") if isinstance(result, dict) else None


def verified_shipment(payload, shop, order_id, number, merchant_hosts=()):
    if not isinstance(payload, dict) or str(payload.get("order_id")) != order_id:
        raise MigrationError("ParcelWILL order identity mismatch")
    store = payload.get("store")
    url = store.get("url") if isinstance(store, dict) else None
    try:
        host = urlsplit(url).hostname if isinstance(url, str) else None
    except ValueError:
        host = None
    if host != shop and host not in merchant_hosts:
        raise MigrationError("ParcelWILL store identity mismatch")
    matches = [shipment for shipment in objects(payload.get("shipments"))
               if isinstance(shipment.get("tracking_number"), str)
               and shipment["tracking_number"].strip().upper() == number]
    if len(matches) != 1:
        raise MigrationError("ParcelWILL shipment identity is missing or ambiguous")
    return matches[0]


def checkpoints(shipment):
    events = []
    for checkpoint in objects(shipment.get("checkpoints")):
        stamp = _public_time(checkpoint.get("checkpoint_time"))
        if not stamp:
            continue
        code = checkpoint.get("status")
        status = STATUS.get(code) if isinstance(code, str) else None
        milestone = public_milestones([{"time": stamp, "status": status, "text": checkpoint.get("detail")}],
                                      include_details=True)
        event = milestone[0] if milestone else {"time": stamp, "status": "carrier_update"}
        events.append({**event, "source": HISTORICAL_SOURCE})
    return events


def missing_checkpoints(stored, imported):
    details_by_scan = {}
    for event in public_milestones(stored, include_details=True):
        key = scan_time(event["time"]), event["status"]
        details_by_scan.setdefault(key, set()).add(event.get("detail"))
    new = []
    for event in imported:
        key = scan_time(event["time"]), event["status"]
        details = details_by_scan.setdefault(key, set())
        detail = event.get("detail")
        if detail in details or (detail is None and details):
            continue
        details.add(detail)
        new.append(event)
    return new


def local_parcel(conn, shop, order_id, number):
    rows = conn.execute("""
        SELECT s.number, coalesce(s.carrier, '') AS carrier, s.events
        FROM parcels p JOIN shipments s USING(shop,number)
        WHERE p.shop=? AND p.order_id IN (?,?) AND upper(trim(p.number))=?
    """, (shop, order_id, f"gid://shopify/Order/{order_id}", number)).fetchall()
    if len(rows) != 1:
        raise MigrationError("Local order and shipment match is missing or ambiguous")
    return rows[0]


def import_history(conn, shop, order_id, number, shipment, expected_parcel):
    events = checkpoints(shipment)
    if not events:
        raise MigrationError("ParcelWILL shipment has no usable dated checkpoints")
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        parcel = local_parcel(conn, shop, order_id, number)
        if (parcel["number"], parcel["carrier"]) != expected_parcel:
            raise MigrationError("Local shipment identity changed during the ParcelWILL read")
        before = decode_events(parcel["events"])
        added = missing_checkpoints(before, events)
        if added:
            conn.execute("UPDATE shipments SET events=? WHERE shop=? AND number=?",
                         (json.dumps(before + added, ensure_ascii=False), shop, parcel["number"]))
        handoff = shipment.get("last_mile")
        handoff_added = False
        if isinstance(handoff, dict):
            name = handoff.get("carrier_name")
            code = handoff.get("carrier_code")
            carrier = name if isinstance(name, str) and name.strip() else None
            if carrier is None and isinstance(code, str):
                carrier = LAST_MILE_CODES.get(code.upper())
            handoff_added = record_last_mile(conn, {"shop": shop, "number": number, "source_carrier": parcel["carrier"]}, {
                "local_provider": carrier, "local_number": handoff.get("tracking_number"),
            }, structured=False)
    return len(events), len(added), handoff_added


def merchant_host(value):
    host = value.strip().lower()
    if not HOST.fullmatch(host) or host.endswith(".myshopify.com"):
        raise argparse.ArgumentTypeError("expected a trusted custom merchant hostname")
    return host


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path, help="existing local tracker SQLite database")
    parser.add_argument("--shop", required=True, type=shop_domain, help="canonical Shopify store domain")
    parser.add_argument("--order", required=True, help="Shopify order ID or Order GID")
    parser.add_argument("--number", required=True, help="tracking number already associated with the order")
    parser.add_argument("--merchant-host", type=merchant_host, action="append", default=[],
                        help="trusted custom host of the selected merchant (repeatable)")
    parser.add_argument("--env-file", type=Path, help="optional file containing PARCELWILL_API_KEY")
    args = parser.parse_args()
    order_match, number = ORDER_ID.fullmatch(args.order.strip()), args.number.strip().upper()
    if not order_match or not NUMBER.fullmatch(number):
        parser.error("A valid Shopify order ID and tracking number are required")
    order_id = order_match[1]
    try:
        key = configured_key(args.env_file)
        if not key:
            raise MigrationError("PARCELWILL_API_KEY is unavailable")
        stores, _, hosts = load_registry(os.environ.get("TRACKER_STORES_FILE"))
        merchant_hosts = set(args.merchant_host) | {host for host, code in hosts.items() if stores[code][0] == args.shop}
        database = args.db.resolve(strict=True)
        with closing(connect(database)) as conn:
            parcel = local_parcel(conn, args.shop, order_id, number)
            payload = read_order(order_id, key)
            shipment = verified_shipment(payload, args.shop, order_id, number, merchant_hosts)
            expected = (parcel["number"], parcel["carrier"])
            dated, added, handoff = import_history(conn, args.shop, order_id, number, shipment, expected)
    except MigrationError as error:
        parser.exit(1, f"{error}\n")
    except (OSError, ValueError, sqlite3.Error):
        parser.exit(1, "Local configuration or tracking database is unavailable\n")
    print(f"ParcelWILL dated checkpoints {dated}, added {added}, last-mile added {int(handoff)}")


if __name__ == "__main__":
    main()
