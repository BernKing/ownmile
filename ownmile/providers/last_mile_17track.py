"""Fetch the final carrier's own tracking number (e.g. CTT "DB…PT") from 17TRACK, sparingly.

Only pickup and failed deliveries are eligible. The two 17TRACK workers share a lock and
registration counter. Confirm the provider's allowance before enabling registration.

Only the last-mile details are stored. The 17TRACK reading does not touch the shipment status or
the carrier evidence used by the emails, so it can never contradict Lastscanned.
"""
import argparse
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from datetime import date, datetime, UTC
from pathlib import Path

from ownmile.providers.carrier import (BATCH_SIZE, ALREADY_REGISTERED, DEFAULT_CARRIERS, NO_INFO, NO_QUOTA, DAILY_LIMIT, NOT_REGISTERED,
                     UNSUPPORTED, ProviderError, Track17, carrier_code, indexed_results, match_result, obj,
                     state_schema, wire_items, save_state as save)
from ownmile.providers.lastscanned import period_start
from ownmile.tracking.db import connect
from ownmile.tracking.last_mile import record as record_last_mile

NEEDS_NUMBER = ("available_for_pickup", "delivery_attempted", "delivery_failed")
GIVE_UP_AFTER = 5 * 86400  # 17TRACK normally learns the handoff within hours.
RETRY = 3 * 3600
DONE = 2 ** 62


def candidates(conn, shops, orders_since, now):
    marks = ",".join("?" * len(shops))
    return conn.execute(f"""
        SELECT s.shop, upper(trim(s.number)) AS number, coalesce(s.carrier, '') AS source_carrier,
               ct.carrier_code, coalesce(ct.registered, 0) AS registered,
               coalesce(ct.next_check, 0) AS next_check, coalesce(ct.failures, 0) AS failures
        FROM shipments s
        LEFT JOIN carrier_tracking ct ON ct.number = upper(trim(s.number)) AND ct.source_carrier = coalesce(s.carrier, '')
        WHERE s.shop IN ({marks}) AND s.status IN ({",".join("?" * len(NEEDS_NUMBER))})
          AND NOT EXISTS (SELECT 1 FROM shipments other
                          WHERE upper(trim(other.number))=upper(trim(s.number)) AND other.shop<>s.shop)
          AND NOT EXISTS (SELECT 1 FROM shipment_last_mile lm
                          WHERE lm.shop = s.shop AND lm.number = s.number AND length(coalesce(lm.suffix, '')) >= 10)
          AND EXISTS (SELECT 1 FROM parcels p JOIN order_dates d USING (shop, order_id)
                      WHERE p.shop = s.shop AND p.number = s.number AND d.created_date >= ?)
          AND coalesce(ct.next_check, 0) <= ?
        ORDER BY s.number
    """, (*shops, *NEEDS_NUMBER, orders_since, now)).fetchall()


def registrations_since(conn, start):
    return conn.execute("SELECT coalesce(sum(attempts), 0) FROM carrier_registrations WHERE day >= ?",
                        (start.isoformat(),)).fetchone()[0]


def run(conn, provider, shops, *, max_register, per_period, period_day, orders_since, now=None):
    conn.row_factory = sqlite3.Row
    state_schema(conn)
    now = int(time.time()) if now is None else now
    today = datetime.fromtimestamp(now, UTC).date()
    rows = candidates(conn, shops, orders_since, now)
    counts = {"candidates": len(rows)}

    def bump(key, by=1):
        counts[key] = counts.get(key, 0) + by

    if not rows:
        return counts
    codes = [row["carrier_code"] or carrier_code(row["source_carrier"])
             or DEFAULT_CARRIERS.get(row["source_carrier"].strip().casefold()) for row in rows]
    to_register = []
    for offset in range(0, len(rows), BATCH_SIZE):
        batch, batch_codes = rows[offset:offset + BATCH_SIZE], codes[offset:offset + BATCH_SIZE]
        results = indexed_results(provider.post("gettrackinfo", wire_items(batch, batch_codes)))
        with conn:
            for row, code in zip(batch, batch_codes):
                result = match_result(results, row["number"], code)
                error = obj(result.get("error")).get("code")
                if result and not error or error == NO_INFO:
                    info = obj(obj(result.get("track_info")).get("misc_info"))
                    if info.get("local_number") and record_last_mile(conn, dict(row), info):
                        save(conn, row, code, 1, DONE, 0)
                        bump("recorded")
                    elif row["registered"] and row["failures"] >= GIVE_UP_AFTER // RETRY:
                        save(conn, row, code, 1, DONE, row["failures"])
                        bump("no_last_mile_number")
                    else:
                        save(conn, row, code, 1, now + RETRY, row["failures"] + 1)
                        bump("waiting_for_handoff")
                elif error == NOT_REGISTERED and not row["registered"]:
                    to_register.append((row, code))
                else:
                    save(conn, row, code, row["registered"], now + 86400, row["failures"] + 1)
                    bump("deferred")
    if not to_register:
        return counts
    used = registrations_since(conn, period_start(today, period_day))
    budget = min(max_register, per_period - used)
    if budget > 0:
        quota = provider.post("getquota")
        remain = quota.get("quota_remain")
        budget = min(budget, remain if type(remain) is int else 0)
        daily_limit, used_today = quota.get("max_track_daily"), quota.get("today_used")
        if type(daily_limit) is int and daily_limit > 0 and type(used_today) is int:
            budget = min(budget, daily_limit - used_today)
    selected, skipped = to_register[:max(budget, 0)], to_register[max(budget, 0):]
    bump("quota_deferred", len(skipped))
    if not selected:
        return counts
    for offset in range(0, len(selected), BATCH_SIZE):
        batch = selected[offset:offset + BATCH_SIZE]
        # Reserve only the current batch before a potentially billable request.
        with conn:
            conn.execute("""INSERT INTO carrier_registrations VALUES (?, ?)
                            ON CONFLICT (day) DO UPDATE SET attempts = attempts + excluded.attempts""",
                         (today.isoformat(), len(batch)))
        entries, entry_codes = zip(*batch)
        try:
            results = indexed_results(provider.post("register", wire_items(entries, entry_codes)))
        except ProviderError as error:
            if error.code in (NO_QUOTA, DAILY_LIMIT):
                bump("quota_deferred", len(selected) - offset)
                return counts
            raise
        with conn:
            for row, code in batch:
                result = match_result(results, row["number"], code, registration=True)
                error = obj(result.get("error")).get("code")
                if result and not error or error == ALREADY_REGISTERED:
                    save(conn, row, code or carrier_code(result.get("carrier")), 1, now + 1800, 0)
                    bump("registered")
                else:
                    delay = DONE if error in UNSUPPORTED else 86400
                    save(conn, row, code, 0, now + delay, row["failures"] + 1)
                    bump("registration_failed")
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--shop", action="append", required=True)
    parser.add_argument("--max-register", type=int, default=10, help="new 17TRACK numbers per run")
    parser.add_argument("--per-period", type=int, default=40, help="new 17TRACK numbers per billing period")
    parser.add_argument("--period-day", type=int, default=1, help="day of the month your 17TRACK quota renews")
    parser.add_argument("--max-order-age-days", type=int, default=60)
    args = parser.parse_args()
    if min(args.max_register, args.per_period, args.max_order_age_days) < 0 or not 1 <= args.period_day <= 31:
        parser.error("Use nonnegative limits and a billing day between 1 and 31.")
    key = os.environ.get("TRACK17_API_KEY", "").strip()
    if not key:
        print("TRACK17_API_KEY is missing", file=sys.stderr)
        return 2
    since = date.fromordinal(date.today().toordinal() - args.max_order_age_days).isoformat()
    from ownmile.providers.http_pool import bounded_flock
    db = args.db.resolve(strict=True)
    lock_path = db.with_suffix(f"{db.suffix}.17track.lock")
    with bounded_flock(lock_path, wait_seconds=15.0) as locked:
        if not locked:
            print("Another tracker worker holds the database lock")
            return 0
        provider = Track17(key)
        try:
            with closing(connect(db, timeout=30)) as conn:
                counts = run(conn, provider, args.shop, max_register=args.max_register,
                             per_period=args.per_period, period_day=args.period_day, orders_since=since)
        except (ProviderError, OSError, sqlite3.Error) as error:
            print(str(error), file=sys.stderr)
            return 1
        finally:
            provider.close()
    print(json.dumps(counts, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
