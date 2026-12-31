"""Register and poll shipments using the 17TRACK v2.4 API."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, UTC
import http.client
from itertools import groupby
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

from ownmile.tracking.db import connect, connect_readonly
from ownmile.providers.http_pool import HTTPSPool, HTTPStatusError, bounded_flock, retry_after
from ownmile.tracking.filters import _scan_state
from ownmile.tracking.last_mile import record as record_last_mile
from ownmile.tracking.shipment_history import decode_events, reconcile_snapshot

BASE_URL = "https://api.17track.net/track/v2.4"
BATCH_SIZE = 40
NUMBER = re.compile(r"[A-Z0-9-]{5,50}", re.ASCII)
STATUS = {
    "NotFound": "pending",
    "InfoReceived": "info_received",
    "InTransit": "in_transit",
    "AvailableForPickup": "available_for_pickup",
    "OutForDelivery": "out_for_delivery",
    "DeliveryFailure": "delivery_failed",
    "Delivered": "delivered",
    "Exception": "exception",
    "Expired": "expired",
}
SUB_STATUS = {
    "Exception_Returning": "return_in_progress",
    "Exception_Returned": "returned",
    "Exception_Delayed": "delayed",
    "InTransit_PickedUp": "picked_up",
    "InTransit_CustomsProcessing": "customs_processing",
    "InTransit_CustomsRequiringInformation": "exception",
}
DEFAULT_CARRIERS = {
    "4px": 190094,
    "ctt": 16101,
    "ctt correios": 16101,
    "ctt express": 100114,
    "sunyou": 190072,
    "sun you": 190072,
    "yunexpress": 190008,
    "yun express": 190008,
}
TERMINAL = ("delivered", "returned")
PHYSICAL_MILESTONES = frozenset((
    "picked_up", "in_transit", "customs_processing", "available_for_pickup",
    "out_for_delivery", "delivery_attempted", "delivery_failed", "delivered",
    "return_in_progress", "returned",
))
ALREADY_REGISTERED = -18019901
NOT_REGISTERED = -18019902
NO_INFO = -18019909
DAILY_LIMIT = -18019907
NO_QUOTA = -18019908
TEMPORARY_API_ERROR = -18010003
UNSUPPORTED = {-18019903, -18019910, -18019911, -18010018, -18010019, -18010020, -18010022}
HISTORICAL_SOURCE = "historical_import"  # marks events that did not come from a live carrier read
MAX_RESPONSE = 8 * 1024 * 1024


class ProviderError(RuntimeError):
    def __init__(self, code, retry_after=0, retryable=False):
        super().__init__(f"17TRACK request failed ({code})")
        self.code = code
        self.retry_after = retry_after
        self.retryable = retryable


class Track17:
    def __init__(self, token):
        self.token = token
        self.pool = HTTPSPool(max_idle=4)
        self.next_request = 0.0

    def close(self):
        self.pool.close()

    def post(self, endpoint, items=()):
        # A potentially accepted registration is reconciled with a later read.
        attempts = 1 if endpoint == "register" else 3
        for index in range(attempts):
            wait = self.next_request - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self.next_request = time.monotonic() + 0.4
            try:
                return self._post(endpoint, items)
            except ProviderError as error:
                if not error.retryable or index + 1 == attempts or error.retry_after > 20:
                    raise
                time.sleep(max(2 ** index, error.retry_after))

    def _post(self, endpoint, items):
        try:
            _, _, data = self.pool.request(
                "POST",
                f"{BASE_URL}/{endpoint}",
                body=json.dumps(items).encode("utf-8"),
                headers={"17token": self.token, "Content-Type": "application/json"},
                timeout=15.0,
                max_bytes=MAX_RESPONSE,
                idempotent=endpoint != "register",
            )
        except HTTPStatusError as error:
            wait = retry_after(error.headers.get("retry-after"))
            raise ProviderError(
                f"http_{error.code}", wait,
                error.code in (408, 425, 429) or 500 <= error.code < 600,
            ) from None
        except (http.client.HTTPException, OSError):
            raise ProviderError("network", retryable=True) from None
        try:
            result = json.loads(data) if len(data) <= MAX_RESPONSE else None
        except (ValueError, UnicodeError):
            result = None
        if not isinstance(result, dict) or not isinstance(result.get("code"), int):
            raise ProviderError("invalid_response", retryable=True)
        if result["code"] != 0:
            code = result["code"]
            raise ProviderError(code, retryable=code == TEMPORARY_API_ERROR)
        if not isinstance(result.get("data"), dict):
            raise ProviderError("invalid_response", retryable=True)
        return result["data"]


def objects(values):
    if isinstance(values, list):
        return [value for value in values if isinstance(value, dict)]
    return []


def obj(value):
    return value if isinstance(value, dict) else {}


def carrier_code(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 10:
        return int(value) or None
    return None


def iso_time(value, *, as_utc=True):
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if len(value) == 10:
            return result.date().isoformat()
        if as_utc and result.tzinfo:
            result = result.astimezone(UTC)
        return result.isoformat().replace("+00:00", "Z")
    except (ValueError, OverflowError):
        return None


def snapshot(result):
    track = obj(result.get("track_info"))
    latest_status = obj(track.get("latest_status"))
    status = SUB_STATUS.get(latest_status.get("sub_status")) or STATUS.get(latest_status.get("status"))
    latest = obj(track.get("latest_event"))
    latest_scan = _scan_state(latest.get("description"))
    if status == "delivery_failed" and latest_scan not in {"delivery_attempted", "delivery_failed"}:
        status = "exception"
    if status == "return_in_progress" and latest_scan == "returned":
        status = "returned"
    entries = [latest] if latest else []
    for provider in objects(obj(track.get("tracking")).get("providers")):
        entries.extend(objects(provider.get("events")))
    events = {}
    for event in entries:
        raw = obj(event.get("time_raw"))
        date, clock, offset = raw.get("date"), raw.get("time"), raw.get("timezone") or ""
        original_time = f"{date}T{clock}{offset}" if date and clock else date
        stamp = iso_time(event.get("time_utc")) or iso_time(event.get("time_iso")) or iso_time(original_time)
        # v2.4 often omits stage while still classifying the scan in sub_status.
        sub_status = event.get("sub_status")
        parent = sub_status.partition("_")[0] if isinstance(sub_status, str) else ""
        state = SUB_STATUS.get(sub_status) or STATUS.get(event.get("stage")) or STATUS.get(parent, "unknown")
        if sub_status == "InTransit_CustomsReleased":
            state = "customs_cleared"
        description = event.get("description")
        text = description.strip() if isinstance(description, str) else ""
        if state == "return_in_progress" and _scan_state(text) == "returned":
            state = "returned"
        if sub_status == "DeliveryFailure_Other" and text:
            # This bucket also contains depot movements and scheduled returns.
            state = _scan_state(text) or "carrier_update"
        if not stamp or (not text and state == "unknown"):
            continue
        events.setdefault((stamp, state, text), {"time": stamp, "status": state, "text": text})
    dates = obj(obj(track.get("time_metrics")).get("estimated_delivery_date"))
    eta = iso_time(dates.get("to"), as_utc=False) or iso_time(dates.get("from"), as_utc=False)
    return status, sorted(events.values(), key=lambda event: event["time"], reverse=True), eta


def indexed_results(response):
    results = defaultdict(list)
    for item in objects(response.get("accepted")) + objects(response.get("rejected")):
        number = item.get("number")
        if isinstance(number, str):
            results[number.strip().upper()].append(item)
    return results


def match_result(results, number, code, *, registration=False):
    candidates = results[number]
    if code:
        exact = [candidate for candidate in candidates if carrier_code(candidate.get("carrier")) == code]
        if len(exact) == 1:
            return exact[0]
        if len(candidates) == 1 and (registration or obj(candidates[0].get("error"))):
            return candidates[0]
        return {}
    return candidates[0] if len(candidates) == 1 else {}


def state_schema(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS carrier_tracking (
            number TEXT NOT NULL,
            source_carrier TEXT NOT NULL,
            carrier_code INTEGER,
            registered INTEGER NOT NULL,
            next_check INTEGER NOT NULL,
            failures INTEGER NOT NULL,
            PRIMARY KEY (number, source_carrier)
        );
        CREATE TABLE IF NOT EXISTS carrier_registrations (
            day TEXT PRIMARY KEY,
            attempts INTEGER NOT NULL
        );
    """)


def save_state(conn, row, code, registered, when, failures=0):
    conn.execute("""
        INSERT INTO carrier_tracking VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (number, source_carrier) DO UPDATE SET
            carrier_code = excluded.carrier_code, registered = excluded.registered,
            next_check = excluded.next_check, failures = excluded.failures
    """, (row["number"], row["source_carrier"], code, registered, when, failures))


def save_snapshot(conn, row, result, now):
    status, events, eta = snapshot(result)
    record_last_mile(conn, row, obj(result.get("track_info")).get("misc_info"))
    evidence = status
    headline = obj(obj(result.get("track_info")).get("latest_status"))
    if headline.get("status") == "DeliveryFailure" or str(headline.get("sub_status")).startswith("DeliveryFailure_"):
        latest = obj(obj(result.get("track_info")).get("latest_event"))
        if _scan_state(latest.get("description")) not in {"delivery_attempted", "delivery_failed"}:
            evidence = "unknown"
    return write_snapshot(conn, row, status, events, eta, now, provider="17track",
                          evidence_status=evidence)


def write_snapshot(conn, row, status, events, eta, now, *, provider=None, evidence_status=None, evidence_time=None):
    if provider is None and not status and not events and not eta:
        return False
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    # Read after taking the write lock. Shopify may have supplied new scans
    # or corrected the carrier while the provider request was in flight.
    matches = conn.execute("""
        SELECT s.number, s.status, s.events, s.eta, s.provider_updated FROM shipments s
        WHERE s.shop = ? AND upper(trim(s.number)) = ? AND COALESCE(s.carrier, '') = ?
          AND NOT EXISTS (SELECT 1 FROM shipments other
              WHERE upper(trim(other.number))=upper(trim(s.number)) AND other.shop<>s.shop)
    """, (row["shop"], row["number"], row["source_carrier"])).fetchall()
    updated = False
    for number, old_status, old_raw_events, old_eta, provider_updated in matches:
        if provider:
            # Keep carrier evidence separate from the merged storefront timeline.
            conn.execute("""
                INSERT INTO notification_tracking_evidence
                SELECT shop,order_id,number,?,?,? FROM parcels WHERE shop=? AND number=?
                ON CONFLICT(shop,order_id,number,provider) DO UPDATE SET
                    status=excluded.status, checked_at=excluded.checked_at
                WHERE excluded.checked_at > checked_at
                   OR (excluded.checked_at = checked_at AND excluded.status <> status)
            """, (provider, evidence_status or status or "unknown", now if evidence_time is None else evidence_time, row["shop"], number))
        old_events = decode_events(old_raw_events)
        new_status, new_events, new_eta = reconcile_snapshot(
            old_status, old_events, old_eta, status, events or [], eta
        )
        if now < provider_updated:
            new_status, new_eta = old_status, old_eta
        if (new_status, new_events, new_eta) == (old_status, old_events, old_eta):
            continue
        changed_history = new_events != old_events
        authoritative = changed_history or new_eta != old_eta or new_status not in (
            None, "pending", "info_received", "unknown",
        )
        conn.execute("""
            UPDATE shipments SET status=?, events=?, eta=?, provider_updated=?
            WHERE shop=? AND number=?
        """, (new_status, json.dumps(new_events, ensure_ascii=False) if changed_history else old_raw_events,
              new_eta, max(provider_updated, now) if authoritative else provider_updated, row["shop"], number))
        updated = True
    return updated


def has_physical_milestone(events):
    try:
        decoded = json.loads(events) if events else []
    except (TypeError, ValueError):
        return False
    return any(
        event.get("source") != HISTORICAL_SOURCE and event.get("status") in PHYSICAL_MILESTONES
        and iso_time(event.get("time"))
        for event in objects(decoded)
    )


def candidate_rows(conn, now, limit, gaps_only, *, summarize=False, state_source="17track", number=None, shops=None,
                   orders_since=None):
    table, provider_field = {
        "17track": ("carrier_tracking", "carrier_code"),
        "lastscanned": ("lastscanned_tracking", "watch_id"),
    }[state_source]
    has_state = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if has_state:
        state = f"""ct.{provider_field} AS provider_key, COALESCE(ct.registered, 0) AS registered,
                         COALESCE(ct.next_check, 0) AS next_check,
                         COALESCE(ct.failures, 0) AS failures"""
        join = f"LEFT JOIN {table} ct USING (number, source_carrier)"
    else:
        state = "NULL AS provider_key, 0 AS registered, 0 AS next_check, 0 AS failures"
        join = ""
    due_filter = "WHERE COALESCE(ct.next_check, 0) <= ?" if has_state and not summarize else ""
    number_filter = "AND upper(trim(s.number)) = ?" if number else ""
    shop_filter = f"AND s.shop IN ({','.join('?' * len(shops))})" if shops else ""
    # Only parcels of orders placed on or after this date (YYYY-MM-DD); keeps a paid
    # provider's quota for new parcels while older ones finish on the previous source.
    # A parcel that already has a watch is always kept: polling it costs nothing, and
    # dropping it would freeze its carrier evidence until it looks stale.
    watched = (f"""OR EXISTS (SELECT 1 FROM {table} w WHERE w.number = upper(trim(s.number))
                  AND w.source_carrier = COALESCE(s.carrier, '') AND w.{provider_field} IS NOT NULL)"""
               if has_state else "")
    since_filter = f"""AND (EXISTS (SELECT 1 FROM parcels p JOIN order_dates d USING (shop, order_id)
                  WHERE p.shop = s.shop AND p.number = s.number AND d.created_date >= ?) {watched})""" if orders_since else ""
    parameters = [*TERMINAL]
    if number:
        parameters.append(number)
    if shops:
        parameters.extend(shops)
    if orders_since:
        parameters.append(orders_since)
    if due_filter:
        parameters.append(now)
    # History is only used to decide whether an unregistered parcel has a gap.
    # A provider update always re-reads the current history under the write lock.
    history = "NULL"
    if gaps_only or summarize:
        history = "CASE WHEN NOT COALESCE(ct.registered, 0) THEN active.events END" if has_state else "active.events"
    rows = conn.execute(f"""
        WITH active AS (
            SELECT s.shop,upper(trim(s.number)) AS number, COALESCE(s.carrier, '') AS source_carrier, events
            FROM shipments s
            WHERE number IS NOT NULL AND trim(number) <> ''
              AND COALESCE(status, '') NOT IN (?, ?) {number_filter} {shop_filter} {since_filter}
              AND upper(trim(s.number)) NOT IN (
                  SELECT upper(trim(number)) FROM shipments WHERE number IS NOT NULL
                  GROUP BY upper(trim(number)) HAVING min(shop) <> max(shop))
        )
        SELECT active.shop, active.number, active.source_carrier, {history} AS events, {state}
        FROM active {join}
        {due_filter}
        ORDER BY registered DESC, next_check, active.number, active.source_carrier
    """, parameters)
    counts = Counter(active=0, invalid_number=0, gaps=0, already_tracked=0, eligible=0, due=0)
    selected = []
    for (number, _), group in groupby(rows, key=lambda row: (row["number"], row["source_carrier"])):
        records = list(group)
        row = records[0]
        counts["active"] += 1
        if not NUMBER.fullmatch(number) or not any(char.isalnum() for char in number):
            counts["invalid_number"] += 1
            continue
        gap = not row["registered"] and (gaps_only or summarize) and any(
            not has_physical_milestone(record["events"]) for record in records
        )
        counts["gaps"] += int(gap and not row["registered"])
        counts["already_tracked"] += row["registered"]
        if gaps_only and not (gap or row["registered"]):
            continue
        counts["eligible"] += 1
        if row["next_check"] > now:
            continue
        counts["due"] += 1
        if len(selected) < limit:
            selected.append(row)
        if not summarize and len(selected) >= limit:
            break
    counts["selected"] = len(selected)
    return selected, counts


def wire_items(rows, codes):
    return [
        {"number": row["number"], **({"carrier": code} if code else {})}
        for row, code in zip(rows, codes)
    ]


def backoff(failures):
    return min(3600, 300 * 2 ** min(failures, 4))


def quota_budget(conn, provider, day, maximum):
    used = conn.execute("SELECT attempts FROM carrier_registrations WHERE day = ?", (day,)).fetchone()
    remaining = maximum - (used[0] if used else 0)
    if remaining <= 0:
        return 0
    quota = provider.post("getquota")
    if type(quota.get("quota_remain")) is not int:
        raise ProviderError("invalid_quota_response")
    daily_limit, used_today = quota.get("max_track_daily"), quota.get("today_used")
    if type(daily_limit) is int and daily_limit > 0 and type(used_today) is int:
        remaining = min(remaining, daily_limit - used_today)
    return max(0, min(remaining, quota["quota_remain"]))


def register_batch(conn, provider, rows, now, counts):
    day = datetime.fromtimestamp(now, UTC).date().isoformat()
    # Reserve attempts before making a potentially billable request.
    with conn:
        conn.execute("""
            INSERT INTO carrier_registrations VALUES (?, ?)
            ON CONFLICT (day) DO UPDATE SET attempts = attempts + excluded.attempts
        """, (day, len(rows)))
        for row, code in rows:
            save_state(conn, row, code, 0, now + 600, row["failures"] + 1)
    counts["registration_attempts"] += len(rows)
    entries, codes = zip(*rows)
    try:
        results = indexed_results(provider.post("register", wire_items(entries, codes)))
    except ProviderError as error:
        if error.code in (NO_QUOTA, DAILY_LIMIT):
            counts["registration_quota_deferred"] += len(rows)
            return False
        raise
    with conn:
        quota_exhausted = False
        for row, code in rows:
            result = match_result(results, row["number"], code, registration=True)
            error_code = obj(result.get("error")).get("code")
            resolved_code = carrier_code(result.get("carrier"))
            accepted = result and "error" not in result
            if accepted or error_code == ALREADY_REGISTERED:
                if code and resolved_code and resolved_code != code:
                    counts["unexpected_carrier"] += 1
                save_state(conn, row, code or resolved_code, 1, now + 300)
                counts["already_registered" if error_code else "registered"] += 1
            else:
                when = 86400 if error_code in UNSUPPORTED or error_code in (NO_QUOTA, DAILY_LIMIT) else backoff(row["failures"])
                save_state(conn, row, code, 0, now + when, row["failures"] + 1)
                counts["registration_deferred"] += 1
                quota_exhausted |= error_code in (NO_QUOTA, DAILY_LIMIT)
    return not quota_exhausted


def run(conn, provider, max_poll, max_register, poll_interval, carriers, gaps_only=False, *, number=None):
    conn.row_factory = sqlite3.Row
    state_schema(conn)
    now = int(time.time())
    day = datetime.fromtimestamp(now, UTC).date().isoformat()
    rows, _ = candidate_rows(conn, now, max_poll, gaps_only, number=number)
    counts = Counter()
    budget = None
    for offset in range(0, len(rows), BATCH_SIZE):
        batch = rows[offset:offset + BATCH_SIZE]
        # Serialize colliding numbers into separate batches so replies are unambiguous.
        groups = []
        for row in batch:
            for group in groups:
                if row["number"] not in group:
                    group[row["number"]] = row
                    break
            else:
                groups.append({row["number"]: row})
        for group in groups:
            entries = list(group.values())
            codes = [row["provider_key"] or carrier_code(row["source_carrier"])
                     or carriers.get(row["source_carrier"].strip().casefold()) for row in entries]
            results = indexed_results(provider.post("gettrackinfo", wire_items(entries, codes)))
            registrations = []
            with conn:
                for row, code in zip(entries, codes):
                    result = match_result(results, row["number"], code)
                    error_code = obj(result.get("error")).get("code")
                    counts["polled"] += 1
                    accepted = result and "error" not in result
                    if accepted or error_code == NO_INFO:
                        resolved_code = carrier_code(result.get("carrier")) or code
                        save_state(conn, row, resolved_code, 1, now + poll_interval)
                        if save_snapshot(conn, row, result, now):
                            counts["updated"] += 1
                    elif error_code == NOT_REGISTERED and not row["registered"] and max_register:
                        save_state(conn, row, code, 0, now + 900)
                        registrations.append((row, code))
                    else:
                        delay = 86400 if row["registered"] and error_code == NOT_REGISTERED else backoff(row["failures"])
                        save_state(conn, row, code, row["registered"], now + delay, row["failures"] + 1)
                        counts["poll_deferred"] += 1
            if not registrations:
                continue
            if budget is None:
                budget = quota_budget(conn, provider, day, max_register)
            selected = registrations[:budget]
            counts["registration_quota_deferred"] += len(registrations) - len(selected)
            if selected:
                budget -= len(selected)
                if not register_batch(conn, provider, selected, now, counts):
                    budget = 0
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="existing shipment SQLite database")
    parser.add_argument("--max-poll", type=int, default=200, help="maximum tracking identifiers checked per run")
    parser.add_argument("--max-register", type=int, default=0,
                        help="maximum new registration attempts per UTC day in this DB")
    parser.add_argument("--poll-seconds", type=int, default=3600, help="time between successful polls")
    parser.add_argument("--number", type=lambda value: value.strip().upper(),
                        help="restrict a backup lookup or registration to this one local tracking number")
    parser.add_argument("--gaps-only", action="store_true",
                        help="check active parcels with no dated physical milestone, plus existing registrations")
    parser.add_argument("--dry-run", action="store_true", help="count eligible local parcels without network or DB writes")
    args = parser.parse_args()
    if args.number is not None and not NUMBER.fullmatch(args.number):
        parser.error("invalid tracking number")
    if not (1 <= args.max_poll <= 10000 and args.max_register >= 0 and args.poll_seconds >= 300):
        parser.error("use 1–10000 for --max-poll, zero or larger for --max-register, and at least 300 for --poll-seconds")
    try:
        db = args.db.resolve(strict=True)
        if args.dry_run:
            with closing(connect_readonly(db, timeout=30)) as conn:
                _, counts = candidate_rows(conn, int(time.time()), args.max_poll, args.gaps_only, summarize=True, number=args.number)
            print(json.dumps(dict(counts), sort_keys=True))
            return 0
        key = os.environ.get("TRACK17_API_KEY", "").strip()
        if not key:
            print("TRACK17_API_KEY is missing", file=sys.stderr)
            return 2
        raw = json.loads(os.environ.get("TRACK17_CARRIERS", "{}"))
        if not isinstance(raw, dict) or any(not carrier_code(code) for code in raw.values()):
            raise ValueError
        carriers = DEFAULT_CARRIERS | {name.strip().casefold(): carrier_code(code) for name, code in raw.items()}
        lock_path = db.with_suffix(f"{db.suffix}.17track.lock")
        with bounded_flock(lock_path, wait_seconds=15.0) as locked:
            if not locked:
                print("Carrier worker is running")
                return 0
            provider = Track17(key)
            try:
                with closing(connect(db, timeout=30)) as conn:
                    counts = run(conn, provider, args.max_poll, args.max_register, args.poll_seconds, carriers, args.gaps_only, number=args.number)
            finally:
                provider.close()
    except ValueError:
        parser.error("TRACK17_CARRIERS must be a JSON object mapping carrier names to 17TRACK IDs")
    except (ProviderError, OSError, sqlite3.Error) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(json.dumps(dict(counts), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
