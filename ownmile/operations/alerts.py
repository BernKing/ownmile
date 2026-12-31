"""Find shipments that need attention and report them to a chat or webhook.

Reports:
  - pickup_pending   : parcel sitting at a pickup point (return-to-sender risk)
  - delivery_issue   : failed delivery, attempted delivery, exception, or return in progress
  - stale_transit    : open parcel with no scan for >= stale_days (default 7)
  - handling_overdue : order placed >= handling_days ago (default 5) with no scan yet

Without `--send` it only prints a summary. `--send` posts to an HTTPS webhook on a public address.
An alert counts as sent only after the webhook accepted the message that contains it.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta, UTC
from http.client import HTTPException
import ipaddress
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
import time
from urllib.parse import urlsplit

from ownmile.providers.http_pool import HTTPSPool, HTTPStatusError
from ownmile.shopify_integration.shopify_writeback import get_tracking_pages, page_url
from ownmile.tracking.db import connect, connect_readonly

_ISSUE_STATES = ("delivery_attempted", "delivery_failed", "exception", "return_in_progress")
_CLOSED_STATES = ("delivered", "returned", "expired")
# Characters per message. Discord rejects more than 2000; long Slack messages are cut in the channel.
_TEXT_LIMIT = {"discord": 1900, "slack": 3500}
MAX_MESSAGES = 10


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS operator_alerts_sent (
            shop TEXT NOT NULL,
            number TEXT NOT NULL,
            alert_type TEXT NOT NULL,
            sent_at INTEGER NOT NULL,
            PRIMARY KEY (shop, number, alert_type)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS alerts_sent_time ON operator_alerts_sent(shop, sent_at)")


def _safe_webhook_url(url: str) -> str:
    parts = urlsplit(url.strip())
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ValueError("Webhook URL must be HTTPS without embedded credentials.")
    host = parts.hostname.lower()
    if host in ("localhost", "localhost.localdomain"):
        raise ValueError("Refusing loopback webhook host.")
    _public_addresses(host, parts.port or 443)
    return url.strip()


def _public_addresses(host, port):
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Could not resolve webhook host {host}: {exc}") from None
    for _, _, _, _, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0])
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            raise ValueError(f"Refusing non-public webhook destination IP: {ip}")
    return infos


def _public_connection(address, timeout, source_address):
    # Connect to the checked numeric address. HTTPSConnection retains the hostname for TLS.
    last_error = OSError("No webhook addresses")
    for family, kind, proto, _, target in _public_addresses(*address):
        sock = None
        try:
            sock = socket.socket(family, kind, proto)
            sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(target)
            return sock
        except OSError as error:
            if sock is not None:
                sock.close()
            last_error = error
    raise last_error


_POOL = HTTPSPool(max_idle=2, connect=_public_connection)


def detect_anomalies(
    conn: sqlite3.Connection,
    shop: str,
    *,
    now: int | None = None,
    stale_days: int = 7,
    handling_days: int = 5,
    max_age_days: int = 45,
    cooldown_hours: int = 72,
) -> list[dict]:
    """Return problems that have not been alerted within the cooldown."""
    now = int(time.time()) if now is None else int(now)
    stale_cutoff = now - stale_days * 86400
    age_floor = now - max_age_days * 86400
    handling_cutoff = (datetime.fromtimestamp(now, UTC).date() - timedelta(days=handling_days)).isoformat()
    cooldown_cutoff = now - cooldown_hours * 3600

    has_alerts = bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='operator_alerts_sent'"
    ).fetchone())
    seen: set[tuple[str, str]] = set()
    if has_alerts:
        seen = {
            (row[0], row[1]) for row in conn.execute(
                "SELECT number, alert_type FROM operator_alerts_sent WHERE shop=? AND sent_at >= ?",
                (shop, cooldown_cutoff),
            )
        }

    def order_names(number: str) -> list[str]:
        return [row[0] for row in conn.execute(
            """SELECT DISTINCT o.name FROM parcels p
               CROSS JOIN orders o ON o.shop=p.shop AND o.order_id=p.order_id
               WHERE p.shop=? AND p.number=? AND o.name <> '' ORDER BY o.name""", (shop, number))]

    anomalies: list[dict] = []
    base_url = get_tracking_pages().get(shop)

    def add(number: str, alert_type: str, status: str, carrier: str, last_scan: str | None, detail: str):
        if (number, alert_type) in seen:
            return
        entry = {
            "shop": shop,
            "number": number,
            "orders": order_names(number),
            "alert_type": alert_type,
            "status": status,
            "carrier": carrier or "",
            "last_scan": last_scan or "",
            "detail": detail,
        }
        if base_url:
            entry["tracking_url"] = page_url(base_url, number)
        seen.add((number, alert_type))
        anomalies.append(entry)

    # 1. Pickup pending + 2. Delivery issues + 3. Stale transit (single indexed pass over open shipments)
    rows = conn.execute(
        f"""SELECT s.number, COALESCE(NULLIF(s.status,''),'unknown') AS status,
                   COALESCE(s.carrier,'') AS carrier, scan.last_scan, scan.last_scan_ts
            FROM shipments s
            LEFT JOIN shipment_summary scan ON scan.shop=s.shop AND scan.number=s.number
            WHERE s.shop=? AND COALESCE(NULLIF(s.status,''),'unknown') NOT IN ({','.join('?' * len(_CLOSED_STATES))})""",
        (shop, *_CLOSED_STATES),
    ).fetchall()
    for number, status, carrier, last_scan, last_scan_ts in rows:
        if last_scan_ts is not None and last_scan_ts < age_floor:
            continue
        if status == "available_for_pickup":
            age = max(0, (now - last_scan_ts) // 86400) if last_scan_ts else 0
            add(number, "pickup_pending", status, carrier, last_scan, f"Awaiting pickup ({age}d since scan)")
        elif status in _ISSUE_STATES:
            add(number, "delivery_issue", status, carrier, last_scan, f"Carrier reported {status}")
        elif last_scan_ts is not None and last_scan_ts <= stale_cutoff:
            age = max(0, (now - last_scan_ts) // 86400)
            add(number, "stale_transit", status, carrier, last_scan, f"No new scan for {age}d")

    # 4. Handling overdue: recent orders (>= handling_days old, <= 30d old) with no carrier scan yet
    recent_floor = (datetime.fromtimestamp(now, UTC).date() - timedelta(days=30)).isoformat()
    overdue = conn.execute(
        """SELECT s.number, COALESCE(NULLIF(s.status,''),'unknown'), COALESCE(s.carrier,''), d.created_date
           FROM order_dates d
           CROSS JOIN parcels p ON p.shop=d.shop AND p.order_id=d.order_id
           CROSS JOIN shipments s ON s.shop=p.shop AND s.number=p.number
           LEFT JOIN shipment_summary scan ON scan.shop=s.shop AND scan.number=s.number
           WHERE d.shop=? AND d.created_date BETWEEN ? AND ?
             AND COALESCE(NULLIF(s.status,''),'unknown') IN ('pending','info_received','unknown')
             AND scan.last_scan_ts IS NULL""",
        (shop, recent_floor, handling_cutoff),
    ).fetchall()
    for number, status, carrier, created_date in overdue:
        add(number, "handling_overdue", status, carrier, None, f"Order placed {created_date}, still no carrier scan")

    return anomalies


def _line(alert: dict) -> str:
    orders = ", ".join("#" + name for name in alert["orders"]) or alert["number"]
    return f"• [{alert['alert_type']}] {orders[:150]} — {alert['detail']}"


def messages(shop: str, anomalies: list[dict], *, style: str = "generic") -> list[tuple[dict, list[dict]]]:
    """Return (payload, alerts it contains) pairs. Chat messages are split so that every alert is shown."""
    if style == "generic":
        counts: dict[str, int] = {}
        for item in anomalies:
            counts[item["alert_type"]] = counts.get(item["alert_type"], 0) + 1
        return [({"shop": shop, "count": len(anomalies), "by_type": counts, "alerts": anomalies}, anomalies)]
    field, limit = ("content" if style == "discord" else "text"), _TEXT_LIMIT[style]
    header = f"Tracker alerts for {shop}, {len(anomalies)} in total"
    result, text, included = [], header, []
    for alert in anomalies:
        line = "\n" + _line(alert)
        if included and len(text) + len(line) > limit:
            result.append(({field: text}, included))
            text, included = header + " (continued)", []
        text += line
        included.append(alert)
    if included:
        result.append(({field: text}, included))
    return result


def _post(url: str, payload: dict) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode()
    for attempt in range(3):
        try:
            _POOL.request("POST", url, body=body, headers={"Content-Type": "application/json"}, timeout=15.0)
            return
        except HTTPStatusError as err:
            if err.code not in {429, 500, 502, 503, 504} or attempt == 2:
                raise
            wait = err.headers.get("retry-after", "")
            time.sleep(min(30, max(2 ** attempt, int(wait))) if wait.isdigit() else 2 ** attempt)
        except (HTTPException, OSError):
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def send_alerts(
    conn: sqlite3.Connection,
    shop: str,
    anomalies: list[dict],
    webhook_url: str,
    *,
    style: str = "generic",
    now: int | None = None,
) -> int:
    """Post the alerts and remember each accepted message. Anything beyond MAX_MESSAGES waits for the next run."""
    if not anomalies:
        return 0
    url = _safe_webhook_url(webhook_url)
    ensure_schema(conn)
    sent = 0
    for payload, included in messages(shop, anomalies, style=style)[:MAX_MESSAGES]:
        _post(url, payload)
        stamp = int(time.time()) if now is None else int(now)
        with conn:
            conn.executemany(
                """INSERT INTO operator_alerts_sent(shop, number, alert_type, sent_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(shop, number, alert_type) DO UPDATE SET sent_at=excluded.sent_at""",
                [(shop, a["number"], a["alert_type"], stamp) for a in included],
            )
        sent += len(included)
    return sent


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--shop", required=True)
    parser.add_argument("--stale-days", type=int, default=7)
    parser.add_argument("--handling-days", type=int, default=5)
    parser.add_argument("--max-age-days", type=int, default=45, help="Ignore historical shipments older than N days")
    parser.add_argument("--cooldown-hours", type=int, default=72)
    parser.add_argument("--send", action="store_true", help="Actually dispatch webhook & record sent alerts")
    parser.add_argument("--webhook-url", default=os.environ.get("TRACKER_ALERT_WEBHOOK_URL", ""),
                        help="defaults to TRACKER_ALERT_WEBHOOK_URL, which keeps the address out of process listings")
    parser.add_argument("--style", choices=("generic", "slack", "discord"), default="generic")
    args = parser.parse_args()

    if args.send:
        if not args.webhook_url:
            print("Set TRACKER_ALERT_WEBHOOK_URL or --webhook-url to use --send", file=sys.stderr)
            return 2
        with closing(connect(args.db, timeout=30)) as conn:
            anomalies = detect_anomalies(
                conn, args.shop, stale_days=args.stale_days,
                handling_days=args.handling_days, max_age_days=args.max_age_days, cooldown_hours=args.cooldown_hours,
            )
            try:
                sent = send_alerts(conn, args.shop, anomalies, args.webhook_url, style=args.style)
            except (HTTPStatusError, HTTPException, OSError, ValueError) as error:
                # HTTP exceptions can contain a response line or part of the webhook URL.
                reason = f"HTTP {error.code}" if isinstance(error, HTTPStatusError) else type(error).__name__
                print(f"Alert delivery failed ({reason}). Check the webhook and its configuration.", file=sys.stderr)
                return 1
        print(json.dumps({"shop": args.shop, "mode": "live", "sent": sent}))
        return 0

    with closing(connect_readonly(args.db, timeout=30)) as conn:
        anomalies = detect_anomalies(
            conn, args.shop, stale_days=args.stale_days,
            handling_days=args.handling_days, max_age_days=args.max_age_days, cooldown_hours=args.cooldown_hours,
        )
    by_type: dict[str, int] = {}
    for a in anomalies:
        by_type[a["alert_type"]] = by_type.get(a["alert_type"], 0) + 1
    print(json.dumps({"shop": args.shop, "mode": "dry-run", "count": len(anomalies), "by_type": by_type,
                      "sample": anomalies[:5]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
