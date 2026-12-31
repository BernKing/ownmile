"""Read-only parcel view for customer support portals. No network or database writes.

External support portals call this module as a subprocess and receive JSON. It reuses
the exact rules that govern what the public tracking page may show:

* ``tracking.confirmation.confirmed_status`` confirms the stored headline with a
  Lastscanned/17TRACK reading no older than ``max_age`` (four hours by default);
* ``tracking.public_timeline.shipment_milestones`` projects carrier events into the same public state
  and milestones shown on the storefront (``tracking.filters.public_milestones``, which also
  drops untranslated placeholder events);
* ``tracking.last_mile.details`` returns the same customer-safe final-carrier details.

Delivered and returned parcels stop being watched by the carrier feeds, so they can never
have a recent reading. They are reported as ``final_scan`` only when the timeline holds a
dated public milestone of the same terminal state and no recent reading contradicts it.
Everything else without a recent matching reading is reported as unavailable.
"""
import argparse
from contextlib import closing
from datetime import datetime, UTC
import json
from pathlib import Path
import re
import sqlite3
import sys
import time

from ownmile.tracking import last_mile
from ownmile.operations import tracking_settings
from ownmile.tracking.confirmation import PROVIDERS, STATUS, TrackerUnavailable, confirmed_status
from ownmile.tracking.filters import canonical_status, public_eta, public_milestones, public_status, safe_status_label
from ownmile.tracking.public_timeline import shipment_milestones
from ownmile.tracking.scan_details import LABELS as SCAN_DETAILS
from ownmile.tracking.shipment_history import decode_events

_TERMINAL = {"delivered", "returned"}
_ORDER_ID = re.compile(r"gid://shopify/Order/([1-9][0-9]*)")
_NUMBER = re.compile(r"[A-Za-z0-9-]{6,64}")


def _iso(timestamp):
    if not isinstance(timestamp, int):
        return None
    return datetime.fromtimestamp(timestamp, UTC).isoformat().replace("+00:00", "Z")


def _carrier_texts(raw_events, keywords):
    """Map each public milestone to the first origin-safe carrier text that produced it."""
    texts = {}
    for event in raw_events:
        if not isinstance(event, dict):
            continue
        milestone = public_milestones([event], keywords, include_details=True)
        if not milestone:
            continue
        key = (milestone[0]["time"], milestone[0]["status"], milestone[0].get("detail"))
        for field in ("text", "description"):
            value = event.get(field)
            if isinstance(value, str) and value.strip() and safe_status_label(value, keywords):
                texts.setdefault(key, " ".join(value.split())[:300])
                break
    return texts


def _events(raw_events, visible, lang, keywords):
    texts = _carrier_texts(raw_events, keywords)
    events = []
    for milestone in visible:
        detail = milestone.get("detail")
        events.append({
            "time": milestone["time"],
            "status": milestone["status"],
            "label": SCAN_DETAILS[lang][detail] if detail else public_status(milestone["status"], lang),
            "detail": detail,
            "carrier_text": texts.get((milestone["time"], milestone["status"], detail)),
        })
    return events


def support_parcels(database, shop, order_id, numbers, *, now=None, max_age=14400, lang="en"):
    match = _ORDER_ID.fullmatch(order_id or "")
    if (not match or not database or not Path(database).is_absolute() or not shop
            or not numbers or any(not isinstance(n, str) or not _NUMBER.fullmatch(n.strip()) for n in numbers)):
        raise TrackerUnavailable("tracker_configuration_or_order_invalid")
    now = int(time.time()) if now is None else now
    from ownmile.tracking.db import connect_readonly
    try:
        with closing(connect_readonly(database, timeout=5)) as conn:
            conn.row_factory = sqlite3.Row
            # Keep ownership, carrier evidence and timeline on one SQLite snapshot.
            conn.execute("BEGIN")
            settings = tracking_settings.get(conn, shop)
            synced = None
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shopify_sync_state'").fetchone():
                synced = conn.execute("SELECT synced_through FROM shopify_sync_state WHERE shop=?", (shop,)).fetchone()
            parcels = [_parcel(conn, shop, order_id, match[1], number, settings, now, max_age, lang)
                       for number in dict.fromkeys(n.strip() for n in numbers)]
    except sqlite3.Error:
        raise TrackerUnavailable("tracker_database_unavailable") from None
    return {
        "shop": shop,
        "order_id": order_id,
        "generated_at": _iso(now),
        "max_age_seconds": max_age,
        "shopify_synced_through": synced[0] if synced else None,
        "parcels": parcels,
    }


def _parcel(conn, shop, order_id, legacy_id, number, settings, now, max_age, lang):
    rows = conn.execute("""
        SELECT p.order_id, s.number, s.carrier, s.status, s.events, s.eta,
            (SELECT count(*) FROM parcels other WHERE other.number=p.number COLLATE NOCASE) AS owners
        FROM parcels p JOIN shipments s USING(shop, number)
        WHERE p.shop=? AND p.number=? COLLATE NOCASE
    """, (shop, number)).fetchall()
    in_order = [row for row in rows if row["order_id"] in (order_id, legacy_id)]
    if not rows:
        return {"number": number, "available": False, "reason": "tracker_parcel_missing"}
    if not in_order:
        return {"number": number, "available": False, "reason": "tracker_parcel_not_in_order"}
    row = in_order[0]
    stored = row["number"]
    readings = conn.execute("""
        SELECT provider, status, checked_at FROM notification_tracking_evidence
        WHERE shop=? AND order_id=? AND number=? ORDER BY checked_at DESC
    """, (shop, row["order_id"], stored)).fetchall()
    readings = [r for r in readings if r["provider"] in PROVIDERS]
    checked_at = max((r["checked_at"] for r in readings), default=None)
    base = {"number": stored, "checked_at": _iso(checked_at)}
    if row["owners"] != 1:
        return base | {"available": False, "reason": "tracker_number_ambiguous"}

    headline = canonical_status(row["status"])
    raw_events = decode_events(row["events"])
    state, visible = shipment_milestones(raw_events, row["status"], settings)
    recent = [r for r in readings if now - max_age <= r["checked_at"] <= now]

    notification_status = STATUS.get(row["status"])
    conflict = any(STATUS.get(r["status"]) not in (None, notification_status) for r in recent)
    if confirmed_status(row["status"], (r["status"] for r in recent)):
        confirmation = "carrier_confirmed"
    elif (headline in _TERMINAL and any(event["status"] == headline for event in visible)
          and not conflict):
        confirmation = "final_scan"
    else:
        reason = "tracker_carrier_conflict" if conflict else "tracker_unconfirmed_or_stale"
        return base | {"available": False, "reason": reason}

    events = _events(raw_events, visible, lang, settings.get("hide_keywords", ()))
    return base | {
        "available": True,
        "confirmation": confirmation,
        "headline": headline,
        "status": state,
        "status_label": public_status(state, lang),
        "carrier": (row["carrier"] or "").strip() or None,
        "eta": public_eta(row["eta"]) if state not in _TERMINAL else None,
        "last_scan_at": events[0]["time"] if events else None,
        "readings": [{"provider": r["provider"], "status": canonical_status(r["status"]),
                      "checked_at": _iso(r["checked_at"])} for r in recent],
        "events": events,
        "last_mile": last_mile.details(conn, shop, stored),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True)
    parser.add_argument("--shop", required=True)
    parser.add_argument("--order-id", required=True)
    parser.add_argument("--number", action="append", required=True)
    parser.add_argument("--max-age", type=int, default=14400)
    args = parser.parse_args(argv)
    try:
        result = support_parcels(Path(args.db).resolve(), args.shop, args.order_id, args.number[:8], max_age=args.max_age)
    except TrackerUnavailable as error:
        json.dump({"error": str(error)}, sys.stdout)
        return 2
    json.dump(result, sys.stdout, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
