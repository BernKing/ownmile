"""Optional lastscanned Watches worker for local shipment enrichment."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta, UTC
from itertools import groupby
import http.client
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from urllib.parse import urlencode

from ownmile.providers.carrier import MAX_RESPONSE, backoff, candidate_rows, iso_time, objects, write_snapshot
from ownmile.providers.http_pool import HTTPSPool, HTTPStatusError, bounded_flock, retry_after
from ownmile.tracking.db import connect as connect_db, connect_readonly
from ownmile.tracking.filters import _fold, _scan_state, _text_state
from ownmile.tracking.last_mile import confirmed_handoff, message_handoff, record as record_last_mile

BASE_URL = "https://api.lastscanned.com/v1"
WATCH_ID = re.compile(r"wat_[A-Za-z0-9]{1,64}")
SLUG = re.compile(r"[a-z0-9]{1,48}")
NEVER = 2 ** 62
CARRIERS = {
    "4px": "4px", "ctt": "ctt", "ctt correios": "ctt", "ctt express": "cttexpress",
    "sunyou": "sunyou", "sun you": "sunyou", "yunexpress": "yunexpress", "yun express": "yunexpress",
    "correos": "correos", "correos express": "correosexpress", "seur": "seur",
    "dpd portugal": "dpdpt", "dpd polska": "dpdpl", "inpost": "inpost", "poczta polska": "polishpost",
}
STATES = {
    "label_created": "info_received", "pre_shipment": "info_received", "pending": "pending",
    "in_transit": "in_transit", "out_for_delivery": "out_for_delivery", "delivered": "delivered",
    "exception": "exception", "returned": "returned", "expired": "expired",
    "available_for_pickup": "available_for_pickup", "delivery_failed": "delivery_failed",
    "unknown": "unknown",
}
ISSUE_STATES = {"delivery_attempted", "delivery_failed", "delayed", "exception", "return_in_progress", "returned"}
MOVEMENT_STATES = {"picked_up", "customs_processing", "customs_cleared", "out_for_delivery", "delivered"}
DETAIL_STATES = ISSUE_STATES | {"available_for_pickup", "customs_processing", "picked_up"}
# Adjacent carrier system messages can follow a scan without changing its status.
ISSUE_SCAN_WINDOW = timedelta(minutes=15)
GENERIC_TRANSIT = re.compile(r"\b(?:in transit|em transito|en transito)\b|运输中|转运中")
FACILITY_SCAN = re.compile(r"\b(?:arrived at|departed(?: from)?|left|processed at) (?:a |the |our )?"
                           r"(?:local |distribution )?(?:facility|depot|hub)\b")
ISSUE_CLEARED = re.compile(
    r"\b(?:not|never|nao|no)\b[^.;!?]{0,30}\b(?:returned|returning|failed|exception|devolvid[ao]|devuelt[ao])\b"
    r"|\b(?:return|delivery failure|exception|delay) (?:was |has been )?(?:cancelled|canceled|cleared|resolved)\b"
    r"|(?:未|不会|取消)(?:退回|退还)|(?:退回|异常|延误)已(?:取消|解除)"
)


class LastscannedError(RuntimeError):
    def __init__(self, status, *, retryable=False, wait=0):
        super().__init__(f"lastscanned request failed ({status})")
        self.status = status
        self.retryable = retryable
        self.wait = wait


class Lastscanned:
    supports_bulk_poll = True

    def __init__(self, key):
        self.key = key
        self.pool = HTTPSPool(max_idle=6)
        self.next_request = 0.0

    def close(self):
        self.pool.close()

    def request(self, path, body=None):
        # Only cached reads can retry in place. Creation is reconciled by listing watches.
        attempts = 1 if body is not None else 3
        for index in range(attempts):
            remaining = self.next_request - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
            self.next_request = time.monotonic() + (0.2 if body is not None else 0.05)
            try:
                return self._request(path, body)
            except LastscannedError as error:
                if not error.retryable or index + 1 == attempts or error.wait > 20:
                    raise
                time.sleep(max(2 ** index, error.wait))

    def _request(self, path, body):
        payload = None if body is None else json.dumps(body).encode()
        method = "POST" if payload is not None else "GET"
        try:
            _, _, raw = self.pool.request(
                method,
                f"{BASE_URL}{path}",
                body=payload,
                headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"},
                timeout=15.0,
                max_bytes=MAX_RESPONSE,
            )
        except HTTPStatusError as error:
            raise LastscannedError(
                error.code, retryable=error.code in {408, 425, 429} or 500 <= error.code < 600,
                wait=retry_after(error.headers.get("retry-after")),
            ) from None
        except (http.client.HTTPException, OSError):
            raise LastscannedError("network", retryable=True) from None
        try:
            result = json.loads(raw) if len(raw) <= MAX_RESPONSE else None
        except ValueError:
            result = None
        if not isinstance(result, dict):
            raise LastscannedError("invalid_response", retryable=True)
        return result


def normalize_state(value, description):
    state = STATES.get(value) if isinstance(value, str) else None
    detail = _text_state(description)
    if state in (None, "exception", "in_transit", "unknown") and detail in DETAIL_STATES:
        return detail
    if state == "returned" and detail == "return_in_progress":
        return detail
    return state or "unknown"


def _explicit_movement(text):
    activity = FACILITY_SCAN.sub("departed from carrier facility", GENERIC_TRANSIT.sub("", text))
    return _scan_state(activity) == "in_transit"


def _headline_scan(event):
    state = event["status"]
    text = _fold(event["text"])
    if state in ISSUE_STATES or state == "available_for_pickup":
        # A scheduled return is an open issue until a scan confirms it started.
        return "exception" if _scan_state(text) == "return_scheduled" else state
    if (state in MOVEMENT_STATES or text.strip(" .") == "shipment picked up"
            or ISSUE_CLEARED.search(text) or _explicit_movement(text)):
        return "in_transit"
    return None


def _depot_updates_after_return(events):
    # These scans describe sorting, without specifying the parcel's destination.
    neutral = {"departure from operations centre", "arrival at operations centre", "necessita traducao"}
    for _, batch in groupby(sorted(events, key=lambda x: x[0], reverse=True), key=lambda x: x[0]):
        group = [event for _, event in batch]
        signals = [_scan_state(e["text"]) for e in group]
        if all(e["status"] in {"unknown", "carrier_update", "in_transit"} and
               _fold(e["text"]).strip(" .") in neutral for e in group):
            continue
        return all(signal == "return_scheduled" for signal in signals)
    return False


def _headline_from_events(events):
    dated = [(datetime.fromisoformat(event["time"]), _headline_scan(event))
             for event in events if len(event["time"]) > 10]
    if not dated or len({stamp.tzinfo is None for stamp, _ in dated}) > 1:
        # Provider-local clocks and UTC scans cannot be safely compared without an offset.
        return None
    newest = max(stamp for stamp, _ in dated)
    if any(len(event["time"]) == 10 and event["time"] >= newest.date().isoformat() for event in events):
        return None
    timed = [(datetime.fromisoformat(event["time"]), event) for event in events if len(event["time"]) > 10]
    if (len(timed) == len(events) and any(_scan_state(event["text"]) == "return_scheduled" for _, event in timed)
            and _depot_updates_after_return(timed)):
        return "exception"
    dated.sort(key=lambda scan: scan[0], reverse=True)
    for stamp, scans in groupby(dated, key=lambda scan: scan[0]):
        if newest - stamp > ISSUE_SCAN_WINDOW:
            break
        signals = {signal for _, signal in scans} - {None}
        if stamp != newest:
            signals.discard("available_for_pickup")
            if "returned" in signals:
                # A later scan makes older return completion unsafe to store as terminal.
                signals.discard("returned")
                signals.add("exception")
        if signals == {"available_for_pickup", "in_transit"}:
            return "in_transit"
        if len(signals) > 1:
            # Equal timestamps establish an issue but cannot order competing outcomes.
            return "exception"
        if signals:
            return signals.pop()
    return None


def _channel_diagnostic(carrier, description):
    return (carrier == "4px" and isinstance(description, str)
            and description.strip().casefold().rstrip(".").strip() == "no channel available")


def normalized_snapshot(result):
    raw_state = result.get("status")
    headline = result.get("statusDescription")
    diagnostic = raw_state == "exception" and _channel_diagnostic(result.get("carrier"), headline)
    if diagnostic:
        raw_state, headline = "unknown", ""
    status = normalize_state(raw_state, headline)
    if status == "return_in_progress" and _scan_state(headline) == "return_scheduled":
        status = "exception"
    events = {}
    for entry in objects(result.get("events")):
        stamp = iso_time(entry.get("timestamp")) or iso_time(entry.get("localTime"))
        description = entry.get("description")
        if _channel_diagnostic(result.get("carrier"), description):
            continue
        state = normalize_state(entry.get("status"), description)
        if stamp and (state != "unknown" or isinstance(description, str) and description.strip()):
            text = description.strip() if isinstance(description, str) else ""
            if state == "unknown" and _explicit_movement(_fold(text)):
                state = "in_transit"
            events.setdefault((stamp, state, text), {"time": stamp, "status": state, "text": text})
    if raw_state in (None, "in_transit", "unknown"):
        scan = _headline_from_events(events.values())
        stale_headline = not scan and status in ISSUE_STATES and isinstance(headline, str) and any(
            event["text"] == headline.strip() and _headline_scan(event) == status for event in events.values()
        )
        if scan == "in_transit" or stale_headline:
            status = "in_transit" if raw_state == "in_transit" or diagnostic and scan == "in_transit" else "unknown"
        elif scan:
            status = scan
    eta = iso_time(result.get("estimatedDelivery"), as_utc=False) or iso_time(result.get("estimatedDeliveryAt"))
    return status if status != "unknown" else None, list(events.values()), eta


def state_schema(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS lastscanned_tracking (
            number TEXT NOT NULL,
            source_carrier TEXT NOT NULL,
            watch_id TEXT,
            registered INTEGER NOT NULL,
            next_check INTEGER NOT NULL,
            failures INTEGER NOT NULL,
            PRIMARY KEY (number, source_carrier)
        );
        CREATE TABLE IF NOT EXISTS lastscanned_creations (
            day TEXT PRIMARY KEY,
            attempts INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS lastscanned_shop_creations (
            day TEXT NOT NULL,
            shop TEXT NOT NULL,
            attempts INTEGER NOT NULL,
            PRIMARY KEY (day, shop)
        );
    """)


def save_state(conn, row, watch_id, next_check, failures=0):
    conn.execute("""
        INSERT INTO lastscanned_tracking VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (number, source_carrier) DO UPDATE SET
            watch_id=excluded.watch_id, registered=excluded.registered,
            next_check=excluded.next_check, failures=excluded.failures
    """, (row["number"], row["source_carrier"], watch_id, bool(watch_id), next_check, failures))


def reschedule_watch(conn, row, next_check, failures=0):
    # Preserve a newer webhook that arrived while the cached GET was in flight.
    conn.execute("""
        UPDATE lastscanned_tracking SET next_check=?, failures=?
        WHERE number=? AND source_carrier=? AND watch_id=?
          AND (next_check=? OR ?=?)
    """, (next_check, failures, row["number"], row["source_carrier"], row["provider_key"],
          row["next_check"], next_check, NEVER))


def matches_shipment(watch, number, expected_carrier=None):
    identifier = watch.get("id")
    if not isinstance(identifier, str) or not WATCH_ID.fullmatch(identifier):
        return False
    if watch.get("trackingNumber") != number:
        return False
    if expected_carrier and watch.get("carrier") != expected_carrier:
        return False
    result = watch.get("result")
    return result is None or (
        isinstance(result, dict) and result.get("trackingNumber") == number
        and result.get("carrier") == watch.get("carrier")
    )


def store_watch(conn, row, watch, now, interval, counts, *, commit=True):
    engine_next_check = iso_time(watch.get("nextCheckAt"))
    if engine_next_check and engine_next_check.endswith("Z"):
        next_check = max(now + interval, int(datetime.fromisoformat(engine_next_check.replace("Z", "+00:00")).timestamp()))
    else:
        status = (watch.get("result") or {}).get("status")
        cadence = {"out_for_delivery": 900, "exception": 1800, "label_created": 7200}.get(status, 3600)
        next_check = now + max(interval, cadence)

    def _apply():
        nonlocal next_check
        if watch.get("active") is False:
            next_check = NEVER
        if row["provider_key"]:
            reschedule_watch(conn, row, next_check)
        else:
            save_state(conn, row, watch["id"], next_check)
        result = watch.get("result")
        if result:
            state, events, eta = normalized_snapshot(result)
            explicit = message_handoff(result.get("message"))
            if explicit:
                handoff_updated = record_last_mile(conn, row, explicit)
            else:
                carrier = confirmed_handoff((result.get("message"), result.get("statusDescription"),
                                             *(event["text"] for event in events)))
                handoff_updated = carrier and record_last_mile(conn, row, {"local_provider": carrier}, structured=False)
            # Reading a cached watch does not mean the carrier was just checked.
            checked = iso_time(watch.get("checkedAt"))
            checked_at = (int(datetime.fromisoformat(checked.replace("Z", "+00:00")).timestamp())
                          if checked and checked.endswith("Z") else 0)
            evidence = state
            description = result.get("statusDescription")
            if (not 0 < checked_at <= now or
                    (result.get("status") == "exception" and _channel_diagnostic(watch.get("carrier"), description))):
                evidence = "unknown"
            if write_snapshot(conn, row, state, events, eta, now, provider="lastscanned",
                              evidence_status=evidence, evidence_time=min(checked_at, now)) or handoff_updated:
                counts["updated"] += 1

    if commit:
        with conn:
            _apply()
    else:
        _apply()


def recent_watches(client, numbers):
    matches = defaultdict(list)
    for active in ("true", "false"):
        cursor = None
        seen = set()
        for _ in range(26):
            params = {"active": active, "limit": 200}
            if cursor:
                params["cursor"] = cursor
            data = client.request("/watches?" + urlencode(params))
            if not isinstance(data.get("watches"), list):
                raise LastscannedError("invalid_watch_list")
            for watch in data["watches"]:
                number = watch.get("trackingNumber") if isinstance(watch, dict) else None
                if not isinstance(number, str) or not number.strip():
                    return matches, False
                if number in numbers:
                    matches[number].append(watch)
            cursor = data.get("nextCursor")
            if cursor is None or cursor == "":
                break
            if not isinstance(cursor, str) or cursor in seen:
                return matches, False
            seen.add(cursor)
        else:
            return matches, False
    return matches, True


def period_start(day, anchor_day):
    """First day of the provider billing period that contains `day` (anchor_day clamped to the month)."""
    def anchor(year, month):
        last = (date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)).day
        return date(year, month, min(anchor_day, last))
    start = anchor(day.year, day.month)
    if start > day:
        start = anchor(day.year - (day.month == 1), 12 if day.month == 1 else day.month - 1)
    return start


def _bulk_active_watches(client, wanted_ids):
    """Fetch full watch snapshots in 200-item pages (exact same payload as GET /watches/{id})."""
    found = {}
    remaining = set(wanted_ids)
    cursor = None
    for _ in range(15):
        params = {"active": "true", "limit": 200}
        if cursor:
            params["cursor"] = cursor
        data = client.request("/watches?" + urlencode(params))
        watches = data.get("watches")
        if not isinstance(watches, list):
            break
        for watch in objects(watches):
            wid = watch.get("id")
            if isinstance(wid, str) and wid in remaining:
                found[wid] = watch
                remaining.discard(wid)
        if not remaining:
            break
        cursor = data.get("nextCursor")
        if not isinstance(cursor, str) or not cursor:
            break
    return found


def quota_budget(conn, client, day, per_day, per_period, anchor_day=None, shop=None):
    day_key = day.isoformat()
    start = (period_start(day, anchor_day) if anchor_day else day - timedelta(days=30)).isoformat()
    used_today_global, used_period = conn.execute("""
        SELECT COALESCE(SUM(CASE WHEN day = ? THEN attempts ELSE 0 END), 0),
               COALESCE(SUM(attempts), 0)
        FROM lastscanned_creations WHERE day >= ?
    """, (day_key, start)).fetchone()
    if shop:
        used_today = conn.execute(
            "SELECT COALESCE(attempts, 0) FROM lastscanned_shop_creations WHERE day=? AND shop=?",
            (day_key, shop),
        ).fetchone()
        used_today = used_today[0] if used_today else 0
    else:
        used_today = used_today_global
    available = min(per_day - used_today, per_period - used_period)
    if available <= 0:
        return 0
    account = client.request("/account")
    limit, used = account.get("dailyLimit"), account.get("usedToday")
    if "dailyLimit" not in account or (limit is not None and (type(limit) is not int or type(used) is not int)):
        raise LastscannedError("invalid_account_response")
    return available if limit is None else max(0, min(available, limit - used))


def _defer_polls(conn, rows, error, counts, *, untried=False):
    # Base the delay on the end of the request. reschedule_watch preserves a concurrent wakeup.
    failed_at = int(time.time())
    with conn:
        for row in rows:
            if row["provider_key"]:
                # Give untouched IDs priority over the same three failed probes next time.
                delay = max(min(error.wait, 2 ** 60), 60 if untried else backoff(row["failures"]))
                failures = row["failures"] if untried else row["failures"] + 1
                reschedule_watch(conn, row, failed_at + delay, failures)
                counts["poll_deferred"] += 1


def run(conn, client, max_poll, max_create, max_create_31_days, interval, carriers, gaps_only=True, shops=None,
        orders_since=None, period_day=None):
    conn.row_factory = sqlite3.Row
    state_schema(conn)
    now = int(time.time())
    day = datetime.fromtimestamp(now, UTC).date()
    rows, _ = candidate_rows(conn, now, max_poll, gaps_only, state_source="lastscanned", shops=shops,
                             orders_since=orders_since)
    counts = Counter()
    uncertain = {row["number"] for row in rows if row["provider_key"] == ""}
    recovered, complete = recent_watches(client, uncertain) if uncertain else ({}, False)
    # Bulk-read due watches when running against the real Lastscanned client (50-150x fewer HTTP calls).
    due_ids = [row["provider_key"] for row in rows if row["provider_key"] and WATCH_ID.fullmatch(row["provider_key"])]
    bulk_cache = {}
    bulk_failed = False
    consecutive_failures = 0
    if getattr(client, "supports_bulk_poll", False) and len(due_ids) >= 4:
        try:
            bulk_cache = _bulk_active_watches(client, due_ids)
        except LastscannedError as error:
            if error.status == 429:
                _defer_polls(conn, rows, error, counts)
                return counts
            # A broken listing alone does not mean individual reads are down.
            bulk_failed = error.retryable
    single_shop = shops[0] if shops and len(shops) == 1 else None
    budget = None
    pending_writes = 0
    for index, row in enumerate(rows):
        number, watch_id = row["number"], row["provider_key"]
        hint = carriers.get(row["source_carrier"].strip().casefold())
        if watch_id:
            if not WATCH_ID.fullmatch(watch_id):
                raise LastscannedError("invalid_local_watch_id")
            watch = bulk_cache.get(watch_id)
            if watch is None:
                if pending_writes:
                    conn.commit()
                    pending_writes = 0
                try:
                    watch = client.request(f"/watches/{watch_id}")
                    consecutive_failures = 0
                except LastscannedError as error:
                    if error.status == 429:
                        _defer_polls(conn, rows[index:], error, counts)
                        return counts
                    if error.status != 404 and not error.retryable:
                        raise
                    consecutive_failures = consecutive_failures + 1 if error.retryable else 0
                    if bulk_failed and consecutive_failures >= 3:
                        # Both the listing and three individual reads exhausted their retries.
                        _defer_polls(conn, [row], error, counts)
                        _defer_polls(conn, rows[index + 1:], error, counts, untried=True)
                        return counts
                    if error.status == 404:
                        with conn:
                            reschedule_watch(conn, row, int(time.time()) + 86400, row["failures"] + 1)
                        counts["poll_deferred"] += 1
                    else:
                        _defer_polls(conn, [row], error, counts)
                    continue
            if watch.get("id") != watch_id or not matches_shipment(watch, number, hint):
                if pending_writes:
                    conn.commit()
                    pending_writes = 0
                # Reject this snapshot, keep the known binding and let unrelated reads progress.
                with conn:
                    reschedule_watch(conn, row, int(time.time()) + backoff(row["failures"]), row["failures"] + 1)
                counts["watch_identity_mismatch"] += 1
                continue
            counts["polled"] += 1
        elif watch_id == "":
            possibilities = [watch for watch in recovered.get(number, ()) if matches_shipment(watch, number, hint)]
            unique = {watch["id"]: watch for watch in possibilities}
            if not complete or len(unique) != 1:
                if pending_writes:
                    conn.commit()
                    pending_writes = 0
                with conn:
                    clean = complete and not recovered.get(number)
                    save_state(conn, row, None if clean else "", now + backoff(row["failures"]), row["failures"] + 1)
                counts["recovery_deferred"] += 1
                continue
            watch = next(iter(unique.values()))
            counts["recovered"] += 1
        else:
            if counts["watch_identity_mismatch"]:
                # Do not start new paid work after an identity failure.
                counts["creation_deferred"] += 1
                continue
            if not max_create:
                counts["creation_disabled"] += 1
                continue
            if pending_writes:
                conn.commit()
                pending_writes = 0
            if budget is None:
                budget = quota_budget(conn, client, day, max_create, max_create_31_days, period_day, shop=single_shop)
            if budget <= 0:
                counts["creation_quota_deferred"] += 1
                continue
            with conn:
                conn.execute("""
                    INSERT INTO lastscanned_creations VALUES (?, 1)
                    ON CONFLICT(day) DO UPDATE SET attempts = attempts + 1
                """, (day.isoformat(),))
                conn.execute("""
                    INSERT INTO lastscanned_shop_creations VALUES (?, ?, 1)
                    ON CONFLICT(day, shop) DO UPDATE SET attempts = attempts + 1
                """, (day.isoformat(), row["shop"]))
                save_state(conn, row, "", now + 600, row["failures"] + 1)
            budget -= 1
            counts["creation_attempts"] += 1
            payload = {"trackingNumber": number}
            if hint:
                payload["carrier"] = hint
            try:
                watch = client.request("/watches", payload)
            except LastscannedError as error:
                if error.status not in {400, 422, 429} and not error.retryable:
                    raise
                if error.status in {400, 422, 429}:
                    with conn:
                        save_state(conn, row, None, now + 86400, row["failures"] + 1)
                counts["creation_deferred"] += 1
                if error.status == 429:
                    budget = 0
                continue
            if not matches_shipment(watch, number, hint):
                raise LastscannedError("watch_identity_mismatch")
            counts["watches_recorded"] += 1
        # A long run (hundreds of creations) must judge each carrier check against the current
        # clock, not the start of the run, or fresh checks look like future timestamps.
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        store_watch(conn, row, watch, max(now, int(time.time())), interval, counts, commit=False)
        pending_writes += 1
        if pending_writes >= 50:
            conn.commit()
            pending_writes = 0
    if pending_writes:
        conn.commit()
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="existing shipment SQLite database")
    parser.add_argument("--max-poll", type=int, default=40, help="maximum local shipment identifiers considered per run")
    parser.add_argument("--max-create", type=int, default=0, help="maximum watch creation attempts per UTC day in this DB")
    parser.add_argument("--max-create-31-days", type=int, default=1000,
                        help="maximum watch creation attempts over 31 UTC calendar days in this DB")
    parser.add_argument("--poll-seconds", type=int, default=None, help="minimum time between scheduled cached reads (default 5 min, or 2 h in webhook mode)")
    parser.add_argument("--webhook-mode", action="store_true",
                        help="process webhook wakeups on each run, with periodic cached reads for missed events")
    parser.add_argument("--all-active", action="store_true", help="consider all active shipments, including those with carrier milestones")
    parser.add_argument("--shop", action="append", help="limit to this myshopify.com domain (repeatable); default all shops")
    parser.add_argument("--orders-since", type=lambda v: date.fromisoformat(v).isoformat(),
                        help="only parcels of orders placed on or after this date (YYYY-MM-DD)")
    parser.add_argument("--max-order-age-days", type=int,
                        help="only parcels of orders placed in the last N days (older ones are delivered or lost; "
                        "following them only spends quota)")
    parser.add_argument("--period-day", type=int, help="billing period start day (1-31): --max-create-31-days then "
                        "counts creations since the current period began instead of the last 30 days")
    parser.add_argument("--dry-run", action="store_true", help="count eligible local parcels without network or DB writes")
    args = parser.parse_args()
    if args.max_order_age_days is not None:
        if args.max_order_age_days < 1:
            parser.error("--max-order-age-days must be positive")
        cutoff = (datetime.now(UTC).date() - timedelta(days=args.max_order_age_days)).isoformat()
        args.orders_since = max(args.orders_since or cutoff, cutoff)
    if args.poll_seconds is None:
        args.poll_seconds = 7200 if args.webhook_mode else 300
    if not (1 <= args.max_poll <= 500 and args.max_create >= 0 and args.max_create_31_days >= 1 and args.poll_seconds >= 300
            and (args.period_day is None or 1 <= args.period_day <= 31)):
        parser.error("invalid poll or watch creation limits")
    try:
        db = args.db.resolve(strict=True)
        if args.dry_run:
            with closing(connect_readonly(db, timeout=30)) as conn:
                _, counts = candidate_rows(conn, int(time.time()), args.max_poll, not args.all_active,
                                           summarize=True, state_source="lastscanned", shops=args.shop,
                                           orders_since=args.orders_since)
            print(json.dumps(dict(counts), sort_keys=True))
            return 0
        key = os.environ.get("LASTSCANNED_API_KEY", "").strip()
        if not key:
            print("LASTSCANNED_API_KEY is missing", file=sys.stderr)
            return 2
        try:
            aliases = json.loads(os.environ.get("LASTSCANNED_CARRIERS", "{}"))
            if not isinstance(aliases, dict) or any(not isinstance(slug, str) or not SLUG.fullmatch(slug) for slug in aliases.values()):
                raise ValueError
        except ValueError:
            parser.error("LASTSCANNED_CARRIERS must be a JSON object mapping carrier names to lastscanned slugs")
        carriers = CARRIERS | {name.strip().casefold(): slug for name, slug in aliases.items()}
        # Shops drawing from the same database share its rolling creation budget.
        lock_path = db.with_suffix(f"{db.suffix}.lastscanned.lock")
        with bounded_flock(lock_path, wait_seconds=20.0) as locked:
            if not locked:
                print("Carrier worker is running")
                return 0
            client = Lastscanned(key)
            try:
                with closing(connect_db(db, timeout=30)) as conn:
                    counts = run(conn, client, args.max_poll, args.max_create, args.max_create_31_days,
                                 args.poll_seconds, carriers, not args.all_active, shops=args.shop,
                                 orders_since=args.orders_since, period_day=args.period_day)
            finally:
                client.close()
    except (LastscannedError, OSError, sqlite3.Error) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(json.dumps(dict(counts), sort_keys=True))
    return int(bool(counts["watch_identity_mismatch"]))


if __name__ == "__main__":
    sys.exit(main())
