"""Local evidence of successful jobs. No provider requests and no customer identifiers."""
from datetime import datetime, UTC
from html import escape
import os
from pathlib import Path
import time

from ownmile.operations.operator_ui import layout
from ownmile.operations.tracking_health import report


def _when(stamp, now, max_age):
    if not stamp:
        return "Not recorded", "neutral"
    instant = datetime.fromtimestamp(stamp, UTC)
    return instant.strftime("%d %b %Y, %H:%M UTC"), "green" if 0 <= now - stamp <= max_age else "amber"


def render(conn, stores, code):
    shop, brand = stores[code]
    now = time.time()
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    checkpoint = None
    if "shopify_sync_state" in tables:
        checkpoint = conn.execute("SELECT unixepoch(synced_through) FROM shopify_sync_state WHERE shop=?",
                                  (shop,)).fetchone()
    last, tone = _when(checkpoint[0] if checkpoint else None, now, 1800)
    root = os.environ.get("TRACKER_MANAGED_DATA")
    jobs = {}
    if root:
        from ownmile.operations.managed import read_jobs
        try:
            jobs = read_jobs(Path(root) / "jobs.json")
        except (OSError, ValueError):
            pass
    backup, backup_tone = _when(jobs.get("backup_ok"), now, 90000)
    rows = []

    def row(title, detail, note, color):
        rows.append(f'<div class="panel-heading"><div><h2>{escape(title)}</h2><p>{escape(note)}</p></div>'
                    f'<span class="badge {color}">{escape(detail)}</span></div>')

    def job(key, title, stamp, color, note):
        if jobs.get(key + "_failed"):
            row(title, "Last attempt failed", f"Last success · {stamp}. {note}", "red")
        else:
            row(title, stamp, note, color)

    job("sync", "Shopify import", last, tone, "Orders are imported up to this time. Amber after 30 minutes.")
    job("backup", "Verified backup", backup, backup_tone,
        "All stores on this database. Confirm a separate off-site copy." if root else
        "External schedules are not monitored here. Check your backup destination.")
    if root and os.environ.get("TRACKER_RETENTION_DAYS", "").strip():
        pruned, prune_tone = _when(jobs.get("prune_ok"), now, 90000)
        job("prune", "Deletion of old orders", pruned, prune_tone,
            "Runs daily. Backups keep deleted orders until they are replaced.")
    data = report(conn, int(now))
    for table, label in (("lastscanned_tracking", "Lastscanned"), ("carrier_tracking", "17TRACK")):
        if table not in data:
            row(label, "Not configured", "No local worker state.", "neutral")
            continue
        overdue = data[table]["overdue_jobs"]
        pending = data[table]["pending_webhook_reads"]
        row(label, f"{overdue:,} overdue", f"All stores · {pending:,} pending callback reads. Check worker logs if rising.",
            "red" if overdue else "neutral")
    row("No dated scan", f'{data["open_parcels_without_dated_scan"]:,} parcels',
        "All stores · Open shipments without a dated carrier scan.", "neutral")
    row("Stale scans", f'{data["open_parcels_with_old_last_scan"]:,} parcels',
        "All stores · Last dated scan at least seven days ago.", "neutral")
    reconnect = '<a class="button secondary" href="/reconnect">Replace Shopify credentials</a>' if root else ""
    html = f"""<div class="heading"><div><h1>System health</h1>
<p>{escape(brand)} · Refresh to see the latest local records.</p></div>{reconnect}</div>
<section class="panel health">{''.join(rows)}</section>
<p class="panel-note">Zero overdue jobs does not prove a worker is running. Verify a recent shipment before switching links.</p>"""
    return layout(stores, "System health", html, code, section="system")
