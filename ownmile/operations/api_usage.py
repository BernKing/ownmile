"""Write a snapshot of paid Lastscanned usage for the dashboard's API quota panel.

Reads the Lastscanned account usage endpoint and the local tracker database, then writes a
small JSON file. No customer data is included: only counts, dates and plan figures.

Plan amounts are monthly examples as of 2026-12-29. Set the environment values in
docs/configuration.md to match your own contract. This counts active and ended watches,
including those that may have failed, and misses numbers only looked up outside watches.
It cannot measure billed usage or model annual plans.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import date, datetime, timedelta, UTC
from http.client import HTTPException
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from urllib.parse import urlencode

from ownmile.providers.http_pool import HTTPSPool, HTTPStatusError
from ownmile.tracking.db import connect_readonly
from ownmile.shopify_integration.shop_registry import load as load_registry, monthly_estimates as load_monthly_estimates

BASE_URL = "https://api.lastscanned.com/v1"
TERMINAL = ("delivered", "returned")

_POOL = HTTPSPool(max_idle=4)


def api(path, key):
    for attempt in range(3):
        try:
            _, _, raw = _POOL.request(
                "GET",
                BASE_URL + path,
                headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
                timeout=20.0,
                max_bytes=8 * 1024 * 1024,
            )
            return json.loads(raw)
        except HTTPStatusError as err:
            if err.code not in {408, 425, 429, 500, 502, 503, 504} or attempt == 2:
                raise
            ra = err.headers.get("retry-after", "")
            time.sleep(min(20, max(2 ** attempt, int(ra))) if ra.isdigit() else 2 ** attempt)
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def watched_numbers(key, start, end):
    """Distinct tracking numbers whose watch was running at some point in [start, end)."""
    numbers = set()
    for active in ("true", "false"):
        cursor = None
        seen = set()
        for _ in range(100):
            data = api("/watches?" + urlencode({"active": active, "limit": 200, **({"cursor": cursor} if cursor else {})}), key)
            if not isinstance(data, dict) or not isinstance(data.get("watches"), list):
                raise ValueError("Incomplete watch list")
            for watch in data["watches"]:
                if not isinstance(watch, dict) or not isinstance(watch.get("trackingNumber"), str):
                    raise ValueError("Invalid watch")
                number = watch["trackingNumber"].strip()
                if not number or not isinstance(watch.get("createdAt"), str):
                    raise ValueError("Missing watch number or creation time")
                created = date.fromisoformat(watch["createdAt"][:10])
                ended = date.fromisoformat(watch["endedAt"][:10]) if watch.get("endedAt") else None
                if created < end and (not ended or ended >= start):
                    numbers.add(number)
            cursor = data.get("nextCursor")
            if cursor is None or cursor == "":
                break
            if not isinstance(cursor, str) or cursor in seen:
                raise ValueError("Invalid watch cursor")
            seen.add(cursor)
        else:
            raise ValueError("Incomplete watch list")
    return len(numbers)


def period(today, anchor_day):
    """Billing period [start, end) anchored on a day of the month (clamped to month length)."""
    def anchored(year, month):
        last = (date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)).day
        return date(year, month, min(anchor_day, last))
    start = anchored(today.year, today.month)
    if start > today:
        start = anchored(today.year - (today.month == 1), (today.month - 2) % 12 + 1)
    end = anchored(start.year + start.month // 12, start.month % 12 + 1)
    return start, end


def _configured_shops(env=None):
    stores_file = (env or os.environ).get("TRACKER_STORES_FILE")
    stores, _, _ = load_registry(stores_file if stores_file and Path(stores_file).is_file() else None)
    return {shop: brand for _, (shop, brand) in stores.items()}


def local_counts(db):
    with closing(connect_readonly(db, timeout=30)) as conn:
        watched = dict(conn.execute("""
            SELECT s.shop, count(DISTINCT upper(trim(s.number))) FROM shipments s
            JOIN lastscanned_tracking t ON upper(trim(s.number)) = t.number AND t.watch_id <> ''
            GROUP BY s.shop""").fetchall())
        active = dict(conn.execute(f"""
            SELECT shop, count(*) FROM shipments
            WHERE COALESCE(status,'') NOT IN ({','.join('?' * len(TERMINAL))}) GROUP BY shop""", TERMINAL).fetchall())
        # Parcels of orders placed in the last 7 full days: the steady rate of new numbers, which
        # (unlike watch creations) is not inflated by one-off backlog enrolments.
        new_7d = dict(conn.execute("""
            SELECT p.shop, count(DISTINCT upper(trim(p.number))) FROM parcels p JOIN order_dates d USING (shop, order_id)
            WHERE d.created_date >= date('now', '-7 days') AND d.created_date < date('now') GROUP BY p.shop""").fetchall())
    return watched, active, new_7d


def plan_cost(numbers, price, limit, extra):
    return round(price + max(0, numbers - limit) * extra, 2)


def build(key, db, today, env):
    account = api("/account", key)
    usage = api("/usage", key).get("usage", [])
    anchor = int(env.get("LASTSCANNED_PERIOD_DAY") or account["createdAt"][8:10])
    start, end = period(today, anchor)
    limit = int(env.get("LASTSCANNED_PLAN_LIMIT", 1000))
    price = float(env.get("LASTSCANNED_PLAN_PRICE_USD", 19.99))
    extra = float(env.get("LASTSCANNED_EXTRA_USD", 0.015))
    growth = (float(env.get("LASTSCANNED_GROWTH_PRICE_USD", 99.99)), int(env.get("LASTSCANNED_GROWTH_LIMIT", 15000)),
              float(env.get("LASTSCANNED_GROWTH_EXTRA_USD", 0.014)))
    days = {row["day"]: int(row.get("live") or 0) for row in usage}
    used = watched_numbers(key, start, end)
    watched, active, new_7d = local_counts(db)
    shops_map = _configured_shops(env)
    stores = [{
        "shop": shop, "name": name, "watched": watched.get(shop, 0), "active": active.get(shop, 0),
        "enrolled": watched.get(shop, 0) > 0, "new_per_day": round(new_7d.get(shop, 0) / 7, 1),
    } for shop, name in shops_map.items()]
    enrolled = [s for s in stores if s["enrolled"]]
    per_day = sum(new_7d.get(s["shop"], 0) for s in enrolled) / 7
    remaining_days = (end - today).days
    period_days = (end - start).days
    projected = round(used + per_day * remaining_days)
    # Next period: every parcel still in transit counts again, plus the new ones.
    next_period = round(sum(s["active"] for s in enrolled) + per_day * period_days)
    ratio = used / limit if limit else 0
    cost, next_cost = plan_cost(projected, price, limit, extra), plan_cost(next_period, price, limit, extra)
    growth_cost = plan_cost(max(projected, next_period), *growth)
    status = ("review" if growth_cost < max(cost, next_cost)
              else "extras" if max(projected, next_period) > limit else "ok")
    # What the period would look like if every store were followed by Lastscanned from today.
    monthly_new = load_monthly_estimates((env or os.environ).get("TRACKER_STORES_FILE"))
    unenrolled = [s for s in stores if not s["enrolled"]]
    projected_all = round(projected + sum(s["active"] + monthly_new.get(s["shop"], 0) * remaining_days / 30
                                          for s in unenrolled))
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "providers": [{
            "id": "lastscanned",
            "name": "Lastscanned",
            "plan": {"name": env.get("LASTSCANNED_PLAN_NAME", "Pro"), "limit": limit, "price_usd": price,
                     "extra_usd": extra, "growth_price_usd": growth[0],
                     "break_even": round(limit + (growth[0] - price) / extra) if extra else None},
            "period": {"start": start.isoformat(), "end": end.isoformat(), "days_left": remaining_days},
            "used": used, "limit": limit, "ratio": round(ratio, 4),
            "used_today": int(account.get("usedToday") or 0),
            "daily_limit": account.get("dailyLimit"),
            "new_per_day_7d": round(per_day, 1), "projected": projected, "status": status,
            "extras_so_far": max(0, used - limit), "cost_so_far_usd": plan_cost(used, price, limit, extra),
            "projected_cost_usd": cost, "next_period": next_period, "next_period_cost_usd": next_cost,
            "projected_all_stores": projected_all,
            "daily": [{"day": d, "live": n} for d, n in sorted(days.items())][-31:],
            "stores": stores,
        }],
    }


def write_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as tmp:
            tmp_name = tmp.name
            json.dump(data, tmp, indent=1)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(tmp_name, 0o640)
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    key = os.environ.get("LASTSCANNED_API_KEY", "").strip()
    if not key:
        print("LASTSCANNED_API_KEY is missing", file=sys.stderr)
        return 2
    try:
        data = build(key, args.db, datetime.now(UTC).date(), os.environ)
    except (ValueError, KeyError, TypeError, OSError, HTTPException, HTTPStatusError):
        print("Incomplete forecast. Check provider access, watch listings and plan settings.", file=sys.stderr)
        return 1
    write_atomic(args.out, data)
    p = data["providers"][0]
    print(json.dumps({key: p[key] for key in ("used", "limit", "projected", "projected_cost_usd", "next_period",
                                              "next_period_cost_usd", "status")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
