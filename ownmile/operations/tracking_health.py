"""Report carrier jobs and scan age, with optional Shopify import and provider quota checks."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time


def report(conn, now, overdue_minutes=30, stale_days=7):
    def count(query, params=()):
        return conn.execute(query, params).fetchone()[0]

    results = {}
    enrollment_checks = []
    for table in ("lastscanned_tracking", "carrier_tracking"):
        if not count("SELECT count(*) FROM sqlite_schema WHERE type='table' AND name=?", (table,)):
            continue
        enrollment_checks.append(f"""EXISTS (SELECT 1 FROM {table} t
            WHERE t.number=upper(trim(s.number)) AND t.source_carrier=coalesce(s.carrier,'')
              AND t.registered=1)""")
        # Negative values encode new webhook wakeups, not an age.
        counts = conn.execute(f"""
            SELECT count(*), coalesce(sum(t.next_check < 0),0)
            FROM {table} t WHERE t.registered=1
                AND (t.next_check < 0 OR t.next_check BETWEEN 1 AND ?)
                AND EXISTS (SELECT 1 FROM shipments s WHERE upper(trim(s.number))=t.number
                    AND coalesce(s.carrier,'')=t.source_carrier AND coalesce(s.status,'') NOT IN ('delivered','returned'))
        """, (now - overdue_minutes*60,)).fetchone()
        results[table] = dict(overdue_jobs=counts[0]-counts[1], pending_webhook_reads=counts[1])
    results["open_parcels_with_old_last_scan"] = count("""
        SELECT count(*) FROM shipments JOIN shipment_summary USING(shop,number)
        WHERE coalesce(status,'') NOT IN ('delivered','returned') AND last_scan_ts <= ?
    """, (now - stale_days*86400,))
    results["open_parcels_without_dated_scan"] = count("""
        SELECT count(*) FROM shipments LEFT JOIN shipment_summary USING(shop,number)
        WHERE coalesce(status,'') NOT IN ('delivered','returned') AND last_scan_ts IS NULL
    """)
    enrolled = " OR ".join(enrollment_checks) or "0"
    results["open_parcels_without_local_provider_enrollment"] = count(f"""
        SELECT count(*) FROM shipments s WHERE coalesce(s.status,'') NOT IN ('delivered','returned')
          AND NOT ({enrolled})
    """)
    return results


def import_report(conn, shop, now, overdue_minutes):
    from ownmile.tracking.db import email_hash

    checkpoint = None
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='shopify_sync_state'").fetchone():
        checkpoint = conn.execute("SELECT unixepoch(synced_through) FROM shopify_sync_state WHERE shop=?",
                                  (shop,)).fetchone()
    age = now - checkpoint[0] if checkpoint and checkpoint[0] is not None else None
    if not checkpoint:
        state = "missing"
    elif age is None or age < 0:
        state = "invalid"
    else:
        state = "stale" if age > overdue_minutes * 60 else "current"
    orders, missing_email = conn.execute("""
        SELECT count(*), count(*) FILTER (WHERE email_hash IS NULL OR email_hash=?)
        FROM orders WHERE shop=?
    """, (email_hash(""), shop)).fetchone()
    shipments = conn.execute("SELECT count(*) FROM shipments WHERE shop=?", (shop,)).fetchone()[0]
    queued, retrying, overdue = conn.execute("""
        SELECT count(*), count(*) FILTER (WHERE attempts>0), count(*) FILTER (WHERE ready_at<?)
        FROM shopify_order_queue WHERE shop=?
    """, (now - overdue_minutes * 60, shop)).fetchone()
    return dict(checkpoint=state, age_seconds=age, orders=orders, shipments=shipments,
                orders_without_email=missing_email, queued=queued, retrying=retrying, overdue=overdue)


def provider_quota(name, client):
    if name == "17track":
        left = client.post("getquota").get("quota_remain")
    else:
        account = client.request("/account")
        limit, used = account["dailyLimit"], account.get("usedToday")
        if limit is None:
            return {"daily_limit": None}
        if type(limit) is not int or type(used) is not int:
            raise ValueError("Invalid daily allowance")
        left = max(0, limit - used)
    if type(left) is not int or left < 0:
        raise ValueError("Invalid provider quota")
    return {"remaining": left}


def main():
    from ownmile.shopify_integration.shopify_sync import shop_domain
    from ownmile.tracking.db import connect_readonly

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--shop", type=shop_domain,
                        help="Also check this store's import checkpoint and webhook queue against --overdue-minutes.")
    parser.add_argument("--overdue-minutes", default=30, type=int)
    parser.add_argument("--stale-days", default=7, type=int)
    parser.add_argument("--check-quota", choices=("17track", "lastscanned"), action="append", default=[])
    parser.add_argument("--warn-at", type=int, default=0, help="alert at or below this remaining allowance")
    args = parser.parse_args()
    if args.warn_at < 0:
        parser.error("--warn-at must be nonnegative")
    if min(args.overdue_minutes, args.stale_days) < 1:
        parser.error("Thresholds must be positive.")
    try:
        with closing(connect_readonly(args.db, timeout=30)) as conn:
            conn.execute("BEGIN")
            now = int(time.time())
            result = report(conn, now, args.overdue_minutes, args.stale_days)
            alert = any(v["overdue_jobs"] for v in result.values() if isinstance(v, dict))
            if args.shop:
                status = import_report(conn, args.shop, now, args.overdue_minutes)
                result["shopify_sync"] = status
                alert |= status["checkpoint"] != "current" or bool(status["overdue"])
    except (OSError, sqlite3.Error) as error:
        print(json.dumps({"error": "database_missing" if isinstance(error, FileNotFoundError) else "database_unavailable"}))
        return 1
    if args.check_quota:
        from ownmile.providers.carrier import ProviderError, Track17
        from ownmile.providers.lastscanned import Lastscanned, LastscannedError
        accounts = {"17track": ("TRACK17_API_KEY", Track17), "lastscanned": ("LASTSCANNED_API_KEY", Lastscanned)}
        for provider in dict.fromkeys(args.check_quota):
            env, factory = accounts[provider]
            try:
                quota = provider_quota(provider, factory(os.environ[env]))
            except (KeyError, ValueError, ProviderError, LastscannedError):
                quota = {"available": False}
                alert = True
            result[provider + "_quota"] = quota
            if "remaining" in quota and quota["remaining"] <= args.warn_at:
                alert = True
    print(json.dumps(result, sort_keys=True))
    return int(alert)


if __name__ == "__main__":
    raise SystemExit(main())
