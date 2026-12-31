"""Write tracking links and carrier progress back to Shopify.

1. Tracking link: every recent fulfillment points at the store's own tracking page
   (`https://<store>/apps/<page>?nums=<number>`), so shipping emails and the order status
   page lead to that portal instead of the carrier's site.
2. Fulfillment events: when the confirmed carrier status moves on, add the
   matching Shopify fulfillment event. Shopify then updates the order status page and sends
   its own "out for delivery" / "delivered" notifications if the store has them enabled.

Default is a dry run that only prints the plan. `--live` writes and needs the app scopes
write_fulfillments and write_merchant_managed_fulfillment_orders. Run it live only when no other
tracking app writes to the same store, otherwise both write the same events.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta, UTC
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from urllib.parse import quote

from ownmile.providers.http_pool import bounded_flock
from ownmile.tracking import shipment_history
from ownmile.tracking.db import connect_readonly
from ownmile.tracking.shipment_history import decode_events, scan_time
from ownmile.shopify_integration.oauth_token import token_from_env
from ownmile.shopify_integration.shop_registry import localized_tracking_pages, tracking_pages as _registry_tracking_pages
from ownmile.shopify_integration.shopify_sync import Shopify, SyncError, next_cursor, shop_domain, token_env


def get_tracking_pages() -> dict[str, str]:
    """Load configured {myshopify_domain: public_tracking_url} from TRACKER_STORES_FILE."""
    return _registry_tracking_pages()


# Local status -> Shopify FulfillmentEventStatus. Failures, returns and exceptions stay in the dashboard:
# Shopify may notify the customer about an event, so only ordinary progress is written.
EVENT_STATUS = {
    "picked_up": "IN_TRANSIT",
    "in_transit": "IN_TRANSIT",
    "customs_processing": "IN_TRANSIT",
    "customs_cleared": "IN_TRANSIT",
    "out_for_delivery": "OUT_FOR_DELIVERY",
    "available_for_pickup": "READY_FOR_PICKUP",
    "delivery_attempted": "ATTEMPTED_DELIVERY",
    "delivered": "DELIVERED",
}
FINAL = {"DELIVERED"}

ORDER_FIELDS = """
      id name updatedAt
      fulfillments {
        id status
        service { type }
        trackingInfo { number company url }
        events(first: 50, sortKey: HAPPENED_AT, reverse: true) { nodes { status happenedAt } }
      }"""
# Only asked for when a store has one address per language.
LOCALIZED_ORDER_FIELDS = ORDER_FIELDS.replace("id name", "id name customerLocale", 1)
ORDERS_BY_DATE = """query WritebackFulfillments($query: String!, $after: String) {
  orders(first: 50, query: $query, after: $after, sortKey: UPDATED_AT) {
    pageInfo { hasNextPage endCursor }
    nodes {%s
    }
  }
}"""
ORDERS_BY_ID = """query WritebackOrders($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on Order {%s
    }
  }
}"""
UPDATE_TRACKING = """mutation WritebackTracking($id: ID!, $info: FulfillmentTrackingInput!) {
  fulfillmentTrackingInfoUpdate(fulfillmentId: $id, trackingInfoInput: $info, notifyCustomer: false) {
    fulfillment { id }
    userErrors { field message }
  }
}"""
CREATE_EVENT = """mutation WritebackEvent($event: FulfillmentEventInput!) {
  fulfillmentEventCreate(fulfillmentEvent: $event) {
    fulfillmentEvent { id status }
    userErrors { field message }
  }
}"""


SHOP_IDENTITY = "query WritebackShop { shop { myshopifyDomain } }"


def check_shop(client, shop):
    """Refuse to run when the token answers for another store, so one store's data never lands in the other."""
    domain = (client.request(SHOP_IDENTITY, {}).get("shop") or {}).get("myshopifyDomain")
    if domain != shop:
        raise SyncError("Unexpected Shopify store")


def page_url(base, number):
    return f"{base}?nums={quote(number, safe='')}"


def _cutoff(days):
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _orders_since(client, since, fields):
    after, seen = None, set()
    for _ in range(200):
        page = client.request(ORDERS_BY_DATE % fields, {"query": f"updated_at:>={since}", "after": after}).get("orders")
        after = next_cursor(page, seen)
        yield from page["nodes"]
        if after is None:
            return
    raise SyncError("Shopify pagination limit exceeded")


def _orders_by_id(client, ids, fields):
    # Reads the orders themselves, so it does not wait for Shopify's search index. Deleted orders come back empty.
    for offset in range(0, len(ids), 50):
        batch = ids[offset:offset + 50]
        nodes = client.request(ORDERS_BY_ID % fields, {"ids": batch}).get("nodes")
        if not isinstance(nodes, list) or len(nodes) != len(batch):
            raise SyncError("Incomplete Shopify writeback batch")
        seen = set()
        for order in nodes:
            if order is None:
                continue
            if not isinstance(order, dict) or order.get("id") not in batch or order["id"] in seen:
                raise SyncError("Unexpected Shopify writeback order")
            seen.add(order["id"])
            yield order


def orders(client, days, fields=ORDER_FIELDS, delta=None):
    """Orders updated in the last `days`: all of them, or only the ones that can need a write since the last run."""
    oldest = _cutoff(days)
    since, ids = delta or (oldest, [])
    # An edit during pagination can return the same order twice. Plan only the latest copy.
    found = {}
    for order in _orders_since(client, max(since, oldest), fields):
        previous = found.get(order["id"])
        if previous is None or order["updatedAt"] >= previous["updatedAt"]:
            found[order["id"]] = order
    for order in _orders_by_id(client, [i for i in ids if i not in found], fields):
        if order["updatedAt"] >= oldest:
            found[order["id"]] = order
    yield from sorted(found.values(), key=lambda order: (order["updatedAt"], order["id"]))


def fulfillments(client, days, fields=ORDER_FIELDS, delta=None):
    seen = set()
    for order in orders(client, days, fields, delta):
        for fulfillment in order["fulfillments"]:
            if (fulfillment["status"] == "SUCCESS" and fulfillment["trackingInfo"]
                    and fulfillment["id"] not in seen):
                seen.add(fulfillment["id"])
                yield fulfillment | {"order": order["name"], "order_id": order["id"],
                                     "locale": order.get("customerLocale")}


def tracking_change(fulfillment, base):
    """Return the tracking input that points every number at our page, or None if already correct."""
    infos = [i for i in fulfillment["trackingInfo"] if (i["number"] or "").strip()]
    wanted = [page_url(base, i["number"].strip()) for i in infos]
    if not infos or [i["url"] for i in infos] == wanted:
        return None
    info = {"numbers": [i["number"].strip() for i in infos], "urls": wanted}
    if infos[0]["company"]:
        info["company"] = infos[0]["company"]
    return info


def _utc(value):
    """Shopify needs an instant. Carrier times without an offset, and bare dates, are read as UTC."""
    scan = scan_time(value)
    return scan[0].replace(tzinfo=UTC) if scan else None


def _event_timestamp(moment):
    # _utc has already normalized the offset. Keep fractions when present.
    return moment.isoformat().replace("+00:00", "Z")


def _changes(raw_events):
    """Carrier checkpoints as Shopify status changes, oldest first: [(status, time of the first checkpoint)]."""
    points = sorted(((moment, EVENT_STATUS[e["status"]]) for e in decode_events(raw_events)
                     if isinstance(e, dict) and e.get("status") in EVENT_STATUS
                     and (moment := _utc(e.get("time")))), key=lambda point: point[0])
    changes = []
    for moment, status in points:
        if not changes or changes[-1][0] != status:
            changes.append((status, moment))
    return changes


def event_changes(fulfillment, shipment):
    """Return the events to add, in order, so Shopify shows IN_TRANSIT plus our current carrier status.

    Uses the real checkpoint time and no message or place. One event per status change, never a repeat of the
    latest status, nothing after DELIVERED, and DELIVERED only when the carrier reported a delivery.
    """
    if shipment is None:
        return []
    status, raw_events = shipment
    existing = fulfillment["events"]["nodes"]  # newest first
    seen = {e["status"] for e in existing}
    if seen & FINAL:
        return []
    latest = existing[0] if existing else None
    changes = _changes(raw_events)
    events = []
    transit = next((time for kind, time in changes if kind == "IN_TRANSIT"), None)
    if transit and "IN_TRANSIT" not in seen:
        events.append({"fulfillmentId": fulfillment["id"], "status": "IN_TRANSIT", "happenedAt": _event_timestamp(transit)})
    wanted = EVENT_STATUS.get(status or "")
    # The current status must be the carrier's latest checkpoint; its time is when that status began.
    if wanted and wanted != "IN_TRANSIT" and changes and changes[-1][0] == wanted:
        since = changes[-1][1]
        newest = _utc(latest["happenedAt"]) if latest else None
        if (not latest or latest["status"] != wanted) and (not newest or since >= newest):
            events.append({"fulfillmentId": fulfillment["id"], "status": wanted, "happenedAt": _event_timestamp(since)})
    return events


def fulfillment_events(fulfillment, tracked):
    """Shopify records events for the whole fulfillment, at the last parcel's checkpoint."""
    common = None
    for item in fulfillment["trackingInfo"]:
        number = (item["number"] or "").strip().upper()
        shipment = tracked.get((fulfillment["order_id"], number))
        changes = {e["status"]: e for e in event_changes(fulfillment, shipment)}
        if common is None:
            common = changes
        else:
            common = {status: max(event, changes[status], key=lambda event: _utc(event["happenedAt"]))
                      for status, event in common.items() if status in changes}
        if not common:
            return []
    return list(common.values()) if common else []


def tracked_shipments(conn, shop):
    """Only use scans confirmed for this particular order and parcel."""
    return {
        (order_id, number.strip().upper()): (status, events)
        for order_id, number, status, events in conn.execute(
            """SELECT p.order_id, s.number, s.status, s.events FROM parcels p
               JOIN shipments s USING(shop,number)
               WHERE p.shop=? AND EXISTS (SELECT 1 FROM notification_tracking_evidence e
                   WHERE e.shop=p.shop AND e.order_id=p.order_id AND e.number=p.number)""", (shop,))
    }


def plan(conn, client, shop, days, events=True, *, tracking_url=None, localized=None, tracked=None, delta=None):
    base = tracking_url or get_tracking_pages().get(shop)
    if not base:
        raise SyncError(f"No tracking_url configured for {shop} (set tracking_url in TRACKER_STORES_FILE or --tracking-url)")
    if tracked is None:
        tracked = tracked_shipments(conn, shop)
    localized = localized or {}
    for fulfillment in fulfillments(client, days, LOCALIZED_ORDER_FIELDS if localized else ORDER_FIELDS, delta):
        # The language the customer bought in, e.g. "pt-PT". Without a matching address, use the main one.
        language = (fulfillment["locale"] or "")[:2].lower()
        info = tracking_change(fulfillment, localized.get(language, base))
        context = {"order": fulfillment.get("order"), "order_id": fulfillment.get("order_id"),
                   "third_party": (fulfillment.get("service") or {}).get("type") == "THIRD_PARTY"}
        if info:
            yield "tracking", fulfillment["id"], info | {"_context": context}
        if not events:
            continue
        for event in fulfillment_events(fulfillment, tracked):
            yield "event", fulfillment["id"], event | {"_context": context}


NO_ACCESS = "does not have access to the fulfillment"


class WriteRejected(SyncError):
    """Shopify answered and refused this one write. Other fulfillments can still be updated."""


def apply(client, kind, payload):
    payload = (payload[0], {key: value for key, value in payload[1].items() if key != "_context"})
    if kind == "tracking":
        result = client.request(UPDATE_TRACKING, {"id": payload[0], "info": payload[1]}).get("fulfillmentTrackingInfoUpdate")
    else:
        result = client.request(CREATE_EVENT, {"event": payload[1]}).get("fulfillmentEventCreate")
    if not isinstance(result, dict) or not isinstance(result.get("userErrors"), list):
        raise SyncError("Incomplete Shopify write response")
    if result["userErrors"]:
        # Provider messages can contain submitted order details. Keep only the retry category.
        denied = any(isinstance(e, dict) and NO_ACCESS in str(e.get("message")) for e in result["userErrors"])
        raise WriteRejected(NO_ACCESS if denied else "Shopify rejected " + kind)
    if kind == "tracking":
        updated = result.get("fulfillment")
        if not isinstance(updated, dict) or updated.get("id") != payload[0]:
            raise SyncError("Unconfirmed Shopify tracking update")
    else:
        event = result.get("fulfillmentEvent")
        if (not isinstance(event, dict) or not isinstance(event.get("id"), str) or not event["id"]
                or event.get("status") != payload[1]["status"]):
            raise SyncError("Unconfirmed Shopify fulfillment event")


SWEEP_INTERVAL_SECONDS = 6 * 3600
MAX_SKIP_SECONDS = 15 * 60
# Between full sweeps, orders are re-read from this long before the previous read, in case Shopify's search index
# or either clock is behind.
DELTA_OVERLAP_SECONDS = 2 * 3600
MAX_DELTA_ORDERS = 250


def _local_fingerprint(conn, shop):
    row = conn.execute(
        """SELECT
               (SELECT COALESCE(MAX(rowid), 0) || ':' || COUNT(*) FROM orders WHERE shop=?),
               (SELECT COALESCE(MAX(rowid), 0) || ':' || COUNT(*) FROM parcels WHERE shop=?),
               (SELECT COALESCE(MAX(provider_updated), 0) || ':' || COUNT(*) FROM shipments WHERE shop=?),
               (SELECT COALESCE(MAX(checked_at), 0) || ':' || COUNT(*)
                  FROM notification_tracking_evidence WHERE shop=?)""",
        (shop, shop, shop, shop),
    ).fetchone()
    return "|".join(str(x) for x in row)


def _rules(base, localized):
    """Changes with the addresses or the code that decides the writes; then every order must be checked again."""
    code = b"".join(Path(name).read_bytes() for name in (__file__, shipment_history.__file__))
    return hashlib.sha256(code + json.dumps([base, localized], sort_keys=True).encode()).hexdigest()


def _order_digests(conn, shop, tracked):
    """One short hash per order over everything `plan` reads locally about its parcels."""
    parcels = {}
    for order_id, number in conn.execute(
            "SELECT order_id, number FROM parcels WHERE shop=? ORDER BY order_id, number", (shop,)):
        parcels.setdefault(order_id, []).append((number, tracked.get((order_id, number.strip().upper()))))
    return {order_id: hashlib.sha256(json.dumps([order_id, items]).encode()).hexdigest()[:16]
            for order_id, items in parcels.items()}


def _delta(saved, digests, now_ts):
    """(updated since, order IDs) that cover every change since the saved run, or None when only a full sweep will do."""
    if not isinstance(saved, dict):
        return None
    read_ts, full_ts = saved.get("read_ts"), saved.get("sweep_ts")
    known, retry = saved.get("orders"), saved.get("retry")
    if (type(read_ts) is not int or type(full_ts) is not int or not 0 < full_ts <= read_ts <= now_ts
            or now_ts - full_ts >= SWEEP_INTERVAL_SECONDS or not isinstance(known, list)
            or not all(isinstance(d, str) and len(d) == 16 for d in known)
            or not isinstance(retry, list) or not all(isinstance(i, str) for i in retry)):
        return None
    previous = set(known)
    ids = list(dict.fromkeys(retry + [k for k, digest in digests.items() if digest not in previous]))
    if len(ids) > MAX_DELTA_ORDERS or not all(i.startswith("gid://shopify/Order/") for i in ids):
        return None
    since = datetime.fromtimestamp(read_ts - DELTA_OVERLAP_SECONDS, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return since, ids


def _watermark_path(db_path: Path, shop: str) -> Path:
    return db_path.parent / f".writeback-state.{shop}.json"


def _read_watermark(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_watermark(path: Path, payload: dict) -> None:
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as tmp:
            tmp_name = tmp.name
            json.dump(payload, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
        tmp_name = None
    except OSError:
        pass
    finally:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--shop", type=shop_domain, required=True)
    parser.add_argument("--tracking-url", default="", help="public storefront tracking page URL (overrides stores.json)")
    parser.add_argument("--days", type=int, default=45, help="fulfillments of orders updated in this window")
    parser.add_argument("--max-writes", type=int, default=50, help="maximum write attempts per run, including refusals")
    parser.add_argument("--live", action="store_true", help="write to Shopify (default: print the plan only)")
    parser.add_argument("--verbose", action="store_true", help="print each write, including private order references")
    parser.add_argument("--only-order", action="append", default=[],
                        help="restrict to these order names (e.g. #1211); for a one-order live test")
    parser.add_argument("--tracking-only", action="store_true",
                        help="only fix tracking URLs; skip fulfillment events if another worker writes them")
    parser.add_argument("--force", action="store_true",
                        help="bypass local watermark fast-skip and run a full Shopify reconciliation sweep")
    args = parser.parse_args()
    tracking_url = (args.tracking_url or "").strip().rstrip("/") or get_tracking_pages().get(args.shop)
    if not tracking_url or not tracking_url.startswith("https://"):
        print(f"No HTTPS tracking_url configured for {args.shop} (set tracking_url in TRACKER_STORES_FILE or --tracking-url)", file=sys.stderr)
        return 2
    db_path = args.db.resolve(strict=True)
    lock_path = db_path.with_suffix(f"{db_path.suffix}.writeback.{args.shop}.lock")
    with bounded_flock(lock_path, wait_seconds=30.0) as locked:
        if not locked:
            print(f"{args.shop} writeback already running", file=sys.stderr)
            return 0
        wm_path = _watermark_path(db_path, args.shop)
        localized = {} if args.tracking_url else localized_tracking_pages(args.shop)
        rules = _rules(tracking_url, localized)
        # Read one database snapshot, then release it before the first network call.
        # A carrier update during the run will be picked up on the next pass.
        with closing(connect_readonly(db_path, timeout=30)) as conn:
            conn.execute("BEGIN")
            if not args.tracking_url:
                from ownmile.operations.tracking_settings import get as page_settings
                if not page_settings(conn, args.shop).get("show_tracking_lookup", True):
                    print(f"{args.shop} The tracking page refuses links with only a tracking number. "
                          "Turn on tracking-number-only lookup in Settings first.", file=sys.stderr)
                    return 2
            fingerprint = _local_fingerprint(conn, args.shop)
            tracked = {} if args.tracking_only else tracked_shipments(conn, args.shop)
            digests = _order_digests(conn, args.shop, tracked)
        read_ts = int(time.time())
        saved = None
        delta = None
        if args.live and not args.only_order and not args.force:
            saved = _read_watermark(wm_path)
            if (saved and saved.get("rules") == rules and saved.get("days") == args.days
                    and saved.get("tracking_only") == args.tracking_only):
                delta = _delta(saved, digests, read_ts)
                # Recheck Shopify periodically even if no local record has changed.
                if (delta and not delta[1] and saved.get("fingerprint") == fingerprint
                        and read_ts - saved["read_ts"] < MAX_SKIP_SECONDS):
                    print(json.dumps({"mode": "live", "tracking": 0, "event": 0, "planned": 0,
                                      "by_status": {}, "third_party": {"tracking": 0, "event": 0}, "examples": {},
                                      "skipped_no_access": 0, "skipped_no_access_sample": [], "fast_skip": True}))
                    return 0
        token = os.environ.get(token_env(args.shop))
        refresh = None
        if not token:
            try:
                token, refresh = token_from_env(args.shop)
            except RuntimeError as error:
                print(f"{args.shop} {error}", file=sys.stderr)
                return 1
        if not token:
            print(f"{token_env(args.shop)} is missing", file=sys.stderr)
            return 2
        client = Shopify(args.shop, token, token_refresh=refresh) if refresh else Shopify(args.shop, token)
        try:
            check_shop(client, args.shop)
            counts = {"tracking": 0, "event": 0}
            by_status, third_party, examples = {}, {"tracking": 0, "event": 0}, {}

            # A failed incremental read can safely fall back to a full plan. Writes happen
            # only after the plan is complete and must never be replayed after a lost reply.
            def planned(scope):
                return list(plan(None, client, args.shop, args.days, events=not args.tracking_only,
                                 tracking_url=tracking_url, localized=localized, tracked=tracked, delta=scope))

            try:
                steps = planned(delta)
            except SyncError:
                if delta is None:
                    raise
                delta = None
                steps = planned(None)
            if args.only_order:
                steps = [step for step in steps if step[2].get("_context", {}).get("order") in args.only_order]
            skipped, blocked, rejected, retry = [], set(), [], set()
            attempts = 0
            for kind, fulfillment_id, payload in steps:
                if attempts >= args.max_writes:
                    break
                context = payload.get("_context", {})
                if args.live:
                    # Fulfillments owned by another app need write_third_party_fulfillment_orders. Without it every
                    # one fails the same way, so try one per run and skip the rest until the scope is granted.
                    if context.get("third_party") and kind in blocked:
                        skipped.append(fulfillment_id.rsplit("/", 1)[-1])
                        retry.add(context["order_id"])
                        continue
                    attempts += 1
                    try:
                        apply(client, kind, (fulfillment_id, payload))
                    except WriteRejected as e:
                        if NO_ACCESS not in str(e):
                            rejected.append(f"{fulfillment_id.rsplit('/', 1)[-1]}: {e}")
                            continue
                        skipped.append(fulfillment_id.rsplit("/", 1)[-1])
                        retry.add(context["order_id"])
                        if context.get("third_party"):
                            blocked.add(kind)
                        continue
                else:
                    attempts += 1
                if args.verbose:
                    print(json.dumps({"would" if not args.live else "wrote": kind, "order": context.get("order"), "fulfillment": fulfillment_id.rsplit("/", 1)[-1],
                                      "status": payload.get("status"), "happenedAt": payload.get("happenedAt"),
                                      "third_party": context.get("third_party")}))
                counts[kind] += 1
                label = payload.get("status") if kind == "event" else "url"
                by_status[label] = by_status.get(label, 0) + 1
                third_party[kind] += bool(context.get("third_party"))
                if ((not args.live or args.verbose) and context.get("order") and len(examples.setdefault(label, [])) < 3
                        and context["order"] not in examples[label]):
                    examples[label].append(context["order"])
            # After a refused write the next run reads Shopify again and reports it again.
            if args.live and not args.only_order and not rejected and attempts < args.max_writes:
                _write_watermark(wm_path, {
                    "fingerprint": fingerprint,
                    "sweep_ts": saved["sweep_ts"] if delta else read_ts,
                    "read_ts": read_ts,
                    "rules": rules,
                    "orders": sorted(digests.values()),
                    "retry": sorted(retry),
                    "tracking_only": bool(args.tracking_only),
                    "days": args.days,
                })
        except SyncError as error:
            print(f"{args.shop} writeback stopped: {error}", file=sys.stderr)
            return 1
        finally:
            client.close()
    print(json.dumps({"mode": "live" if args.live else "dry-run", **counts, "planned": len(steps),
                      "by_status": by_status, "third_party": third_party, "examples": examples,
                      "skipped_no_access": len(skipped), "skipped_no_access_sample": skipped[:3] if args.verbose else [],
                      "sweep": "delta" if delta else "full", "rejected": len(rejected), "rejected_sample": rejected[:3] if args.verbose else []}))
    return 1 if rejected else 0


if __name__ == "__main__":
    sys.exit(main())
