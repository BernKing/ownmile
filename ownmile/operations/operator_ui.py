"""Private shipment workspace and CSV export."""

import csv
import io
import json
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, UTC
from html import escape
import os
from pathlib import Path
from urllib.parse import urlencode

from ownmile.operations.csv_export import safe_cell
from ownmile.providers.carrier import HISTORICAL_SOURCE
from ownmile.storefront.customer_ui import timeline_preview
from ownmile.shopify_integration.shopify_writeback import get_tracking_pages, page_url
from ownmile.tracking.db import STATE_DIR
from ownmile.tracking.filters import public_eta
from ownmile.operations.tracking_settings import get as get_settings


HTML = "text/html; charset=utf-8"
CSV = "text/csv; charset=utf-8"
PAGE_SIZE = 50
STALE_DAYS = 7
STATUS = {
    "pending": ("Pending", "neutral"),
    "info_received": ("Label created", "neutral"),
    "picked_up": ("Picked up", "blue"),
    "in_transit": ("In transit", "blue"),
    "customs_processing": ("At customs", "blue"),
    "out_for_delivery": ("Out for delivery", "purple"),
    "available_for_pickup": ("Ready for pickup", "purple"),
    "delivered": ("Delivered", "green"),
    "delivery_attempted": ("Delivery attempted", "amber"),
    "delivery_failed": ("Delivery failed", "red"),
    "exception": ("Exception", "red"),
    "delayed": ("Delayed", "amber"),
    "return_in_progress": ("Returning to sender", "red"),
    "returned": ("Returned", "red"),
    "expired": ("Expired", "amber"),
    "unknown": ("Unknown", "neutral"),
}
EXCEPTIONS = frozenset({"delivery_attempted", "delivery_failed", "exception", "delayed", "return_in_progress", "returned", "expired"})
CLOSED = frozenset({"delivered", "returned", "expired"})
STATUS_TABS = {
    "moving": ("In transit", {"picked_up", "in_transit", "customs_processing"}),
    "delivery": ("Out for delivery", {"out_for_delivery", "available_for_pickup"}),
    "delivered": ("Delivered", {"delivered"}),
    "waiting": ("Pending", {"pending", "info_received", "unknown"}),
}
QUEUES = {
    "exceptions": ("Exceptions", "Failed deliveries, delays, returns and expired tracking"),
    "pickup": ("Awaiting pickup", "At pickup point / post office — risk of return to sender"),
    "stale": ("Stale scans", f"Open parcels with a last scan ≥ {STALE_DAYS} days ago"),
    "no_scans": ("No scans", "Open parcels without a dated carrier event"),
}


@dataclass(frozen=True)
class Shipment:
    number: str
    carrier: str
    status: str
    events: tuple
    latest_scan: str
    eta: str
    provider_updated: int
    orders: tuple
    queues: frozenset


def _stamp(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def _events(value):
    try:
        data = json.loads(value or "[]")
    except (ValueError, TypeError):
        return ()
    if not isinstance(data, list):
        return ()
    return tuple(event for event in data if isinstance(event, dict))


_FROM = """FROM shipments s
    LEFT JOIN shipment_summary scan ON scan.shop=s.shop AND scan.number=s.number"""
_STATUS_SQL = "COALESCE(NULLIF(s.status,''),'unknown')"
_OPEN_SQL = f"{_STATUS_SQL} NOT IN {tuple(sorted(CLOSED))}"
_QUEUE_SQL = {
    "exceptions": f"{_STATUS_SQL} IN {tuple(sorted(EXCEPTIONS))}",
    "pickup": f"{_STATUS_SQL} = 'available_for_pickup'",
    "stale": f"{_OPEN_SQL} AND scan.last_scan_ts <= :cutoff",
    "no_scans": f"{_OPEN_SQL} AND scan.last_scan_ts IS NULL",
}
_COLUMNS = f"""s.number, s.carrier, {_STATUS_SQL} AS status, s.eta, s.provider_updated, scan.last_scan,
    (
        SELECT json_group_array(name) FROM (
            SELECT DISTINCT o.name FROM parcels p
            CROSS JOIN orders o ON o.shop=p.shop AND o.order_id=p.order_id
            WHERE p.shop=s.shop AND p.number=s.number AND o.name<>''
            ORDER BY o.name
        )
    ) AS orders"""


def _params(shop):
    cutoff = datetime.now(UTC) - timedelta(days=STALE_DAYS)
    return {"shop": shop, "cutoff": int(cutoff.timestamp())}


def _totals(conn, params):
    queues_sql = ", ".join(f"SUM(CASE WHEN {clause} THEN 1 ELSE 0 END) AS {key}"
                           for key, clause in _QUEUE_SQL.items())
    rows = conn.execute(f"""SELECT {_STATUS_SQL} AS status, COUNT(*) AS total, {queues_sql}
                            {_FROM} WHERE s.shop=:shop GROUP BY 1""", params)
    statuses, queues = Counter(), Counter()
    for row in rows:
        statuses[row["status"]] = row["total"]
        for key in QUEUES:
            queues[key] += row[key]
    return statuses, queues


def _shipment(row, events=(), queues=frozenset()):
    return Shipment(row["number"], row["carrier"] or "", row["status"], events,
                    row["last_scan"] or "", public_eta(row["eta"]) or "",
                    row["provider_updated"], tuple(json.loads(row["orders"])), queues)


def _fetch_detail(conn, shop, number):
    params = dict(_params(shop), number=number)
    queue_flags = ", ".join(f"({clause}) AS {key}" for key, clause in _QUEUE_SQL.items())
    row = conn.execute(f"""SELECT {_COLUMNS}, s.events, {queue_flags}
                           {_FROM} WHERE s.shop=:shop AND s.number=:number""", params).fetchone()
    if row is None:
        return None
    queues = frozenset(key for key in QUEUES if row[key])
    return _shipment(row, _events(row["events"]), queues)


def _href(path, **params):
    tail = urlencode({key: value for key, value in params.items() if value})
    return escape(f"{path}?{tail}" if tail else path)


def _value(query, key, limit=150):
    return query.get(key, [""])[0].strip()[:limit]


def _filter_args(query):
    queue = _value(query, "queue")
    return {
        "ref": _value(query, "ref") or _value(query, "q"),
        "carrier": _value(query, "carrier"),
        "status": _value(query, "status"),
        "queue": queue if queue in QUEUES else "",
    }


def _filter_sql(conn, filters, params):
    clauses = ["s.shop=:shop"]
    exact_order = filters["ref"].startswith("#")
    ref = filters["ref"].lstrip("#").strip().casefold()
    carrier = filters["carrier"].casefold()
    # An ASCII search can also match a non-ASCII value after Unicode case folding.
    if (ref and not exact_order) or carrier:
        conn.create_function("casefold", 1, str.casefold, deterministic=True)
    if ref or exact_order:
        params["ref"] = ref
        # Materialize order-name matches once instead of a per-shipment correlated scan.
        order_match = "o.name=:ref AND o.name<>''" if exact_order else "instr(o.name, :ref)>0"
        tracking_match = "" if exact_order else "instr(casefold(COALESCE(s.number,'')), :ref)>0 OR "
        clauses.append(f"""({tracking_match}s.number IN (
            SELECT p.number FROM orders o
            CROSS JOIN parcels p ON p.shop=o.shop AND p.order_id=o.order_id
            WHERE o.shop=:shop AND {order_match}
        ))""")
    if carrier:
        params["carrier"] = carrier
        clauses.append("casefold(COALESCE(s.carrier,''))=:carrier")
    if filters["queue"]:
        clauses.append(_QUEUE_SQL[filters["queue"]])
    return " AND ".join(clauses)


def _status_sql(filters, params):
    status = filters["status"]
    if not status:
        return ""
    states = STATUS_TABS[status][1] if status in STATUS_TABS else {status}
    bound = []
    for index, state in enumerate(sorted(states)):
        key = f"status{index}"
        params[key] = state
        bound.append(f":{key}")
    return f" AND {_STATUS_SQL} IN ({', '.join(bound)})"


def _label(status):
    return STATUS.get(status, (status.replace("_", " ").capitalize(), "neutral"))[0]


def _badge(status):
    tone = STATUS.get(status, ("", "neutral"))[1]
    return f'<span class="badge {tone}">{escape(_label(status))}</span>'


def _scan_label(value, *, show_age=False, is_open=False):
    stamp = _stamp(value)
    if stamp is None:
        return "—"
    if len(value.strip()) == 10:
        text = stamp.strftime("%d %b %Y")
    else:
        text = stamp.strftime("%d %b %Y, %H:%M") + (" UTC" if value.strip().endswith(("Z", "+00:00", "+0000")) else "")
    if not show_age:
        return text
    days = (datetime.now(UTC) - stamp).days
    if days < 0 or days > 365:
        return text
    age = "today" if days == 0 else f"{days}d ago"
    cls = "scan-age stale" if is_open and days >= STALE_DAYS else "scan-age"
    return f'{text}<span class="{cls}">{age}</span>'


# 24×24 stroke icons drawn for this workspace (inline SVG: no fonts, no network).
ICONS = {
    "switch": '<path d="m8 9 4-4 4 4M8 15l4 4 4-4"/>',
    "overview": '<rect x="3.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="3.5" y="13.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="13.5" width="7" height="7" rx="1.5"/>',
    "package": '<path d="M20.5 7.8 12 3 3.5 7.8v8.4L12 21l8.5-4.8z"/><path d="m3.8 8 8.2 4.6L20.2 8"/><path d="M12 12.6V21"/><path d="m7.8 5.4 8.4 4.8"/>',
    "chart": '<path d="M3.5 3.5v17h17"/><path d="M8 16.5v-5"/><path d="M12.5 16.5v-9"/><path d="M17 16.5v-3"/>',
    "settings": '<path d="M4 6.5h9M17 6.5h3M4 12h3M11 12h9M4 17.5h11M19 17.5h1"/><circle cx="15" cy="6.5" r="2"/><circle cx="9" cy="12" r="2"/><circle cx="17" cy="17.5" r="2"/>',
    "external": '<path d="M7.5 16.5 16.5 7.5"/><path d="M8.5 7.5h8v8"/>',
    "chevron": '<path d="m9.5 6 6 6-6 6"/>',
    "back": '<path d="M19 12H5"/><path d="m11 18-6-6 6-6"/>',
    "download": '<path d="M12 4v11"/><path d="m7 10 5 5 5-5"/><path d="M5 20h14"/>',
    "file": '<path d="M14 3.5H6.5a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h11a2 2 0 0 0 2-2V9z"/><path d="M14 3.5V9h5.5"/><path d="M12 12v5.5"/><path d="m9.5 15 2.5 2.5 2.5-2.5"/>',
    "search": '<circle cx="11" cy="11" r="6.5"/><path d="m20 20-4.2-4.2"/>',
    "alert": '<path d="M10.3 4.2 2.9 17.5a2 2 0 0 0 1.7 3h14.8a2 2 0 0 0 1.7-3L13.7 4.2a2 2 0 0 0-3.4 0z"/><path d="M12 9.5v4"/><path d="M12 17h.01"/>',
    "pin": '<path d="M19 10.2c0 5.3-7 10.3-7 10.3s-7-5-7-10.3a7 7 0 0 1 14 0z"/><circle cx="12" cy="10" r="2.5"/>',
    "clock": '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
    "dashed": '<circle cx="12" cy="12" r="8.5" stroke-dasharray="2.6 3.1"/>',
    "check": '<circle cx="12" cy="12" r="8.5"/><path d="m8.5 12.2 2.4 2.4 4.6-5"/>',
    "timer": '<path d="M10 2.5h4"/><path d="M12 14.5l3-3"/><circle cx="12" cy="14" r="7.5"/>',
    "route": '<circle cx="6" cy="18" r="2.2"/><circle cx="18" cy="6" r="2.2"/><path d="M8.2 18H14a3 3 0 0 0 0-6h-4a3 3 0 0 1 0-6h5.8"/>',
    "smile": '<circle cx="12" cy="12" r="8.5"/><path d="M8.5 14s1.3 1.8 3.5 1.8 3.5-1.8 3.5-1.8"/><path d="M9 9.5h.01M15 9.5h.01"/>',
    "eye": '<path d="M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12z"/><circle cx="12" cy="12" r="2.8"/>',
    "calendar": '<rect x="3.5" y="5" width="17" height="15.5" rx="2"/><path d="M3.5 10h17M8 3v4M16 3v4"/>',
}


def icon(name, cls="icon"):
    """Return a 16px monochrome stroke icon that inherits the text colour."""
    return (f'<svg class="{cls}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" '
            f'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">{ICONS[name]}</svg>')


def _nav_link(href, label, section, current, icon_name):
    selected = ' aria-current="page"' if section == current else ""
    return f'<a href="{href}"{selected}><span class="nav-icon">{icon(icon_name)}</span>{escape(label)}</a>'


def layout(stores, title, content, code=None, section="overview", head=""):
    """Render the navigation shared by private operator pages."""
    selected_code = code or next(iter(stores))
    nav = "".join((
        _nav_link("/", "Overview", "overview", section, "overview"),
        _nav_link(f"/shipments/{selected_code}", "Shipments", "shipments", section, "package"),
        _nav_link(f"/analytics/{selected_code}", "Analytics", "analytics", section, "chart"),
        _nav_link(f"/settings/{selected_code}", "Settings", "settings", section, "settings"),
    ))
    store_section = section if section in {"analytics", "settings", "system"} else "shipments"
    active_store = ' aria-current="page"'
    store_nav = "".join(
        f'<a href="/{store_section}/{key}"{active_store if code == key else ""}>'
        f'<span class="store-code">{escape(key.upper())}</span><span translate="no">{escape(brand)}</span></a>'
        for key, (_, brand) in stores.items()
    )
    store_name = escape(stores[code][1]) if code else "All stores"
    customer_preview = f'<a class="top-link" href="/{selected_code}" aria-label="Customer lookup"><span>Customer lookup</span>{icon("external")}</a>' if code else ""
    switcher = (f'<details class="store-switch"><summary><span class="brand-icon">{icon("package")}</span>'
                f'<span translate="no">{store_name}</span>{icon("switch")}</summary>'
                f'<nav aria-label="Switch store">{store_nav}</nav></details>')
    section_name = {"overview": "Overview", "shipments": "Shipments", "analytics": "Analytics", "settings": "Settings", "system": "System health"}.get(section, "")
    crumbs = (f'<span class="crumbs"><span>{escape(section_name)}</span><span class="sep" aria-hidden="true">/</span>'
              f'<span class="current">{store_name}</span></span>')
    return f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#ffffff">
{head}<title>{escape(title)} · Parcel Operations</title><style>{CSS}</style></head>
<body><a class="skip" href="#content">Skip to content</a><div class="shell">
<aside class="sidebar"><a class="brand" href="/"><span class="brand-icon">{icon("package")}</span>Parcel Operations</a>
<nav class="main-nav" aria-label="Workspace">{nav}</nav>
<nav class="store-nav" aria-label="Stores"><span class="nav-label">Stores</span>{store_nav}</nav>
<p class="sidebar-foot">Self-hosted · private workspace</p>
</aside><div class="workspace"><header class="topbar">{switcher}{crumbs}{customer_preview}</header>
<main id="content">{content}</main></div></div></body></html>'''


METRIC_ICONS = {"exceptions": "alert", "pickup": "pin", "stale": "clock", "no_scans": "dashed"}


def _stat(label, count, note, icon_name, tone="neutral", href=None, selected=False):
    """Stat card: muted label + monochrome icon, tabular figure, one-line helper."""
    head = f'<span class="metric-head"><span class="metric-label">{escape(label)}</span>{icon(icon_name)}</span>'
    body = f'<strong>{count:,}</strong><span class="metric-note">{escape(note)}</span>'
    if href is None:
        return f'<div class="metric {tone}">{head}{body}</div>'
    current = ' aria-current="true"' if selected else ""
    return f'<a class="metric {tone}" href="{href}"{current}>{head}{body}</a>'


USAGE_FILE = Path(os.environ.get("API_USAGE_FILE", STATE_DIR / "api-usage.json"))
QUOTA_TONE = {"ok": ("Within plan", "green"), "extras": ("Above allowance", "amber"), "review": ("Review plan", "red")}


_QUOTA_CACHE = {}


def _quota_panel(path=None):
    """Paid tracking-API usage written by the scheduled usage command."""
    path = Path(path or USAGE_FILE)
    try:
        st = path.stat()
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        cached = _QUOTA_CACHE.get(path)
        if cached and cached[0] == stamp:
            data = cached[1]
        else:
            data = json.loads(path.read_text())
            _QUOTA_CACHE[path] = (stamp, data)
        stale = datetime.now(UTC).timestamp() - st.st_mtime > 3 * 3600
    except (OSError, ValueError):
        return ('<section class="panel quota"><div class="panel-heading"><div><h2>API quota</h2>'
                '<p>Run the usage job to refresh this estimate.</p></div></div>'
                '<p class="quota-empty">No usage reading yet.</p></section>')
    cards = []
    for p in data.get("providers", []):
        try:
            cards.append(_quota_card(p, stale))
        except (KeyError, TypeError, ValueError):
            cards.append('<section class="panel quota"><div class="panel-heading"><div><h2>API quota</h2></div></div>'
                         '<p class="quota-empty">Usage reading has an unexpected format. Check the usage job.</p></section>')
    return f'<div class="quota-stack">{"".join(cards)}</div>'


def _quota_card(p, stale):
    label, tone = QUOTA_TONE.get(p.get("status"), QUOTA_TONE["ok"])
    plan, period = p["plan"], p["period"]
    advice = "Monthly estimate from listed watches. Check actual charges and rates with the provider."
    if p.get("status") == "review":
        advice += " Compare your configured plans for the projected volume."
    elif p.get("status") == "extras":
        advice += " This forecast exceeds the configured allowance."
    if any(not s["enrolled"] for s in p.get("stores", [])):
        advice += f' With every store on Lastscanned the forecast is {p["projected_all_stores"]:,}.'
    stores = "".join(
        f'<li><b>{escape(s["name"])}</b>'
        + (f'{s["watched"]:,} followed · {s["active"]:,} active</li>' if s["enrolled"] else 'Not enrolled</li>')
        for s in p.get("stores", []))
    stale_badge = '<span class="badge amber">Stale reading</span>' if stale else ""
    percent = round(p["ratio"] * 100)
    stats = (
        ("Extra so far", f'{p["extras_so_far"]:,}', "Numbers beyond the plan"),
        ("Today", f'{p["used_today"]:,}', f'{p["new_per_day_7d"]} new parcels/day (7d)'),
        ("Forecast this period", f'{p["projected"]:,}',
         f'${p["projected_cost_usd"]:.2f} · so far ${p["cost_so_far_usd"]:.2f}'),
        ("Next period", f'{p["next_period"]:,}',
         f'${p["next_period_cost_usd"]:.2f} · includes in-transit parcels'),
    )
    stat_row = "".join(f'<div><dt>{name}</dt><dd>{value}<small>{escape(note)}</small></dd></div>'
                       for name, value, note in stats)
    return (f'''<section class="panel quota"><div class="panel-heading"><div><h2>{escape(p["name"])} quota</h2>
<p>Plan {escape(plan["name"])} · ${plan["price_usd"]:.2f}/month for {p["limit"]:,} numbers · then ${plan["extra_usd"]:.3f} each</p></div>
<span class="heading-meta">{stale_badge}<span class="badge {tone}">{label}</span></span></div>
<div class="quota-body"><div class="quota-usage">
<div class="quota-figure"><span><strong>{p["used"]:,}</strong> <span>of {p["limit"]:,} included</span></span><span class="tabular">{percent}%</span></div>
<progress class="{tone}" value="{min(p["used"], p["limit"])}" max="{max(1, p["limit"])}" aria-label="{escape(p["name"])} quota used">{percent}%</progress>
<div class="quota-meta"><span>{escape(period["start"])} → {escape(period["end"])}</span><span>{period["days_left"]} days left</span></div></div>
<dl class="stat-row">{stat_row}</dl>
<div class="quota-foot"><p class="quota-advice">{advice}</p><ul class="quota-stores">{stores}</ul></div></div></section>''')


def _all_totals(conn, shops):
    cutoff = int((datetime.now(UTC) - timedelta(days=STALE_DAYS)).timestamp())
    queues_sql = ", ".join(f"SUM(CASE WHEN {clause} THEN 1 ELSE 0 END) AS {key}"
                           for key, clause in _QUEUE_SQL.items())
    by_shop = {shop: (Counter(), Counter()) for shop in shops}
    if not shops:
        return by_shop
    rows = conn.execute(
        f"""SELECT s.shop, {_STATUS_SQL} AS status, COUNT(*) AS total, {queues_sql}
            {_FROM} WHERE s.shop IN ({','.join(f':s{i}' for i in range(len(shops)))}) GROUP BY 1, 2""",
        {"cutoff": cutoff, **{f"s{i}": shop for i, shop in enumerate(shops)}},
    )
    for row in rows:
        statuses, queues = by_shop[row["shop"]]
        statuses[row["status"]] = row["total"]
        for key in QUEUES:
            queues[key] += row[key]
    return by_shop


def _count_link(href, value, *, alert_tone=""):
    cls = "count zero" if not value else f"count alert {alert_tone}" if alert_tone else "count"
    return f'<a class="{cls}" href="{href}">{value:,}</a>'


def _dashboard(conn, stores):
    totals = Counter()
    states = Counter()
    rows = []
    by_shop = _all_totals(conn, [shop for shop, _ in stores.values()])
    queue_tones = {"exceptions": "red", "pickup": "", "stale": "", "no_scans": ""}
    for code, (shop, brand) in stores.items():
        statuses, queues = by_shop[shop]
        delivered = statuses["delivered"]
        tracked_here = statuses.total()
        totals.update(queues)
        states.update(statuses)
        share = f'<span class="share">{delivered * 100 / tracked_here:.0f}%</span>' if tracked_here else ""
        counts = "".join(
            f'<td class="num" data-label="{escape(QUEUES[queue][0])}">{_count_link(f"/shipments/{code}?queue={queue}", queues[queue], alert_tone=queue_tones[queue])}</td>'
            for queue in QUEUES)
        rows.append(f'''<tr><td><a class="store-name" href="/shipments/{code}"><span class="store-code">{escape(code.upper())}</span>{escape(brand)}</a></td>
<td class="num" data-label="Tracked">{_count_link(f"/shipments/{code}", tracked_here)}</td><td class="num" data-label="Delivered">{_count_link(f"/shipments/{code}?status=delivered", delivered)}{share}</td>
{counts}<td class="num"><a class="link-action" href="/{code}" aria-label="{escape(brand)} customer lookup">Lookup {icon("external")}</a></td></tr>''')
    tracked = states.total()
    delivered_all = states["delivered"]
    in_flight = tracked - sum(states[state] for state in CLOSED)
    metrics = "".join((
        _stat("Tracked parcels", tracked, f"{in_flight:,} open across {len(stores)} {'store' if len(stores) == 1 else 'stores'}", "package"),
        _stat("Awaiting pickup", totals["pickup"], "At pickup point · return risk", "pin", "purple"),
        _stat("Exceptions", totals["exceptions"], "Carrier issues and returns", "alert", "red"),
        _stat("Stale scans", totals["stale"], f"No new scan for {STALE_DAYS}+ days", "clock", "amber"),
    ))
    distribution = ""
    for status, count in states.most_common():
        share = round(count * 100 / tracked, 1)
        tone = STATUS.get(status, ("", "neutral"))[1]
        distribution += f'''<li><div class="distribution-label"><span class="status-label"><span class="dot {tone}"></span>{escape(_label(status))}</span><span>{count:,}<small class="share">{share:g}%</small></span></div>
<progress class="{tone}" value="{count}" max="{tracked}" aria-label="{escape(_label(status))}">{share:g}%</progress></li>'''
    delivered_note = f"{delivered_all * 100 / tracked:.1f}% delivered" if tracked else "No parcels yet"
    content = f'''<div class="heading"><div><h1>Shipment dashboard</h1><p>Shipment progress and issues across all stores.</p></div>
<a class="button secondary" href="/system/{next(iter(stores))}">System health</a></div>
<div class="metrics">{metrics}</div>
<section class="panel"><div class="panel-heading"><div><h2>Store performance</h2><p>Open a store’s shipment list or work queue.</p></div></div>
<div class="table-scroll store-list"><table><thead><tr><th scope="col">Store</th><th scope="col" class="num">Tracked</th><th scope="col" class="num">Delivered</th><th scope="col" class="num">Exceptions</th><th scope="col" class="num">Pickup</th><th scope="col" class="num">Stale</th><th scope="col" class="num">No scans</th><th scope="col" class="num">Customer page</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></div></section>
<div class="dashboard-grid"><section class="panel"><div class="panel-heading"><div><h2>Status breakdown</h2><p class="tabular">{tracked:,} parcels · {delivered_note}</p></div></div>
<ul class="distribution">{distribution or '<li class="muted">No tracked parcels yet.</li>'}</ul></section>
{_quota_panel()}</div>'''
    return layout(stores, "Shipment dashboard", content)


def _shipments(conn, stores, code, query):
    shop, brand = stores[code]
    path = f"/shipments/{code}"
    filters = _filter_args(query)
    params = _params(shop)
    totals, queue_totals = _totals(conn, params)
    where = _filter_sql(conn, filters, params)
    counts = totals
    if where != "s.shop=:shop":
        counts = Counter(dict(conn.execute(f"""SELECT {_STATUS_SQL}, COUNT(*)
                                              {_FROM} WHERE {where} GROUP BY 1""", params)))
    queue = filters["queue"]
    cards = "".join(
        _stat(label, queue_totals[key], note, METRIC_ICONS[key], tone, _href(path, queue=key), queue == key)
        for (key, (label, note)), tone in zip(QUEUES.items(), ("red", "purple", "amber", "neutral"))
    )
    tabs, statuses = [], []
    status = filters["status"]
    known_tabs = {"": ("All", None), **STATUS_TABS}
    if status not in known_tabs:
        known_tabs[status] = (_label(status), {status})
    visible_count = counts.total()
    for key, (label, states) in known_tabs.items():
        count = counts.total() if states is None else sum(counts[state] for state in states)
        if key == status:
            visible_count = count
        current = ' aria-current="true"' if status == key else ""
        href = _href(path, **dict(filters, status=key))
        selected = " selected" if status == key else ""
        statuses.append(f'<option value="{escape(key)}"{selected}>{escape(label) if key else "All statuses"} ({count:,})</option>')
        tabs.append(f'<a href="{href}"{current}>{escape(label)} <span>{count:,}</span></a>')

    page_value = _value(query, "page", 8)
    requested_page = int(page_value) if page_value.isascii() and page_value.isdecimal() else 1
    last_page = max(1, (visible_count + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(requested_page, 1), last_page)
    first_index = (page - 1) * PAGE_SIZE
    status_clause = _status_sql(filters, params)
    page_rows = conn.execute(f"""WITH page AS MATERIALIZED (
                                    SELECT s.rowid {_FROM} WHERE {where}{status_clause}
                                    ORDER BY s.rowid DESC LIMIT :limit OFFSET :offset
                                )
                                SELECT {_COLUMNS}
                                FROM page CROSS JOIN shipments s ON s.rowid=page.rowid
                                LEFT JOIN shipment_summary scan ON scan.shop=s.shop AND scan.number=s.number
                                ORDER BY page.rowid DESC""",
                             dict(params, limit=PAGE_SIZE, offset=first_index)).fetchall()
    lines = []
    for row in page_rows:
        parcel = _shipment(row)
        orders = ", ".join(f"#{order}" for order in parcel.orders) or "—"
        detail = _href(f"/detail/{code}", number=parcel.number, **dict(filters, page=page if page > 1 else ""))
        lines.append(f'''<tr><td class="order-cell">{escape(orders)}</td><td><a class="tracking" translate="no" href="{detail}">{escape(parcel.number)}</a></td>
<td>{escape(parcel.carrier or '—')}</td><td>{_badge(parcel.status)}</td><td class="tabular">{_scan_label(parcel.latest_scan, show_age=True, is_open=parcel.status not in CLOSED)}</td>
<td class="tabular eta-cell{' missing' if not parcel.eta else ''}">{escape(parcel.eta or '—')}</td><td class="num"><a class="row-link" href="{detail}" aria-label="Open shipment {escape(parcel.number)}">{icon("chevron")}</a></td></tr>''')

    carrier_names = {name.casefold(): name for (name,) in conn.execute(
        "SELECT DISTINCT carrier FROM shipments WHERE shop=? AND carrier<>'' ORDER BY carrier", (shop,)
    )}
    carrier = filters["carrier"]
    if carrier:
        carrier_names.setdefault(carrier.casefold(), carrier)
    options = []
    for key in sorted(carrier_names):
        selected = " selected" if carrier.casefold() == key else ""
        option = escape(carrier_names[key])
        options.append(f'<option value="{option}"{selected}>{option}</option>')
    hidden = "".join(f'<input type="hidden" name="{key}" value="{escape(filters[key])}">'
                     for key in ("queue",) if filters[key])
    clear = f'<a class="button ghost" href="{path}">Clear filters</a>' if any(filters.values()) else ""
    export = _href(f"/export/{code}", **filters)
    previous = _href(path, **filters, page=page - 1) if page > 1 else ""
    following = _href(path, **filters, page=page + 1) if page < last_page else ""
    nav = [f'<a class="button secondary" href="{href}">{label}</a>' for href, label in ((previous, "Previous"), (following, "Next")) if href]
    summary = f"{first_index + 1:,}–{first_index + len(page_rows):,} of {visible_count:,} shipments" if page_rows else "0 shipments"
    if last_page > 1:
        summary += f" · page {page:,} of {last_page:,}"
    empty = '<tr><td class="empty" colspan="7">No shipments match these filters.</td></tr>' if totals else '<tr><td class="empty" colspan="7">No tracked parcels for this store yet.</td></tr>'
    results_label = QUEUES[queue][0] if queue else "Shipment list"
    heading_note = QUEUES[queue][0] if queue else f"{visible_count:,} matching parcels"
    content = f'''<div class="heading report-heading"><div><h1>Shipments</h1><p>{escape(heading_note)}</p></div>
<a class="button secondary" href="{export}" download="shipments-{code}.csv">{icon("download")} CSV</a></div>
<div class="metrics queue-metrics">{cards}</div><section class="panel" aria-label="{escape(results_label)}">
<div class="tabs"><nav aria-label="Shipment status">{''.join(tabs)}</nav></div>
<form class="filters" action="{path}">{hidden}
<label><span class="field-label">Order or tracking number</span>{icon("search", "field-icon")}<input name="ref" maxlength="150" autocomplete="off" spellcheck="false" type="search" placeholder="# for exact order, or search…" value="{escape(filters['ref'])}"></label>
<label class="status-select"><span class="field-label">Status</span><select name="status">{''.join(statuses)}</select></label>
<label><span class="field-label">Carrier</span><select name="carrier"><option value="">All carriers</option>{''.join(options)}</select></label>
<button class="button">Apply filters</button>{clear}</form>
<div class="table-scroll parcel-list"><table><thead><tr><th scope="col">Order</th><th scope="col">Tracking number</th>
<th scope="col">Carrier</th><th scope="col">Status</th><th scope="col">Latest scan</th><th scope="col">Estimated delivery</th>
<th scope="col"><span class="sr-only">Open shipment</span></th></tr></thead><tbody>{''.join(lines) or empty}</tbody></table></div>
<footer class="pagination"><span>{summary}</span><nav aria-label="Pages">{''.join(nav)}</nav></footer></section>'''
    return layout(stores, f"Shipments · {brand}", content, code, "shipments")


def _raw_timeline(events):
    chronological = sorted(events, key=lambda event: _stamp(event.get("time")) or datetime.min.replace(tzinfo=UTC), reverse=True)
    if not chronological:
        return '<p class="timeline-empty muted">No timeline events available.</p>'
    lines = []
    for event in chronological:
        stamp = event.get("time")
        label = escape(str(stamp or "—"))
        time_markup = f'<time class="timeline-time" datetime="{label}">{label}</time>' if _stamp(stamp) else f'<span class="timeline-time">{label}</span>'
        text = event.get("text") or event.get("description") or ""
        badge = _badge(str(event.get("status") or "unknown"))
        source = '<small class="muted">Historical import</small>' if event.get("source") == HISTORICAL_SOURCE else ""
        raw_text = f'<p>{escape(str(text))}</p>' if text else ""
        lines.append(f'<li>{time_markup}{badge}{source}{raw_text}</li>')
    return f'<ol class="raw-timeline">{"".join(lines)}</ol>'


def _detail(conn, stores, code, query, locale):
    shop, brand = stores[code]
    number = query.get("number", [""])[0]
    parcel = _fetch_detail(conn, shop, number) if number else None
    back = _href(f"/shipments/{code}", **_filter_args(query), page=_value(query, "page", 8))
    breadcrumb = f'<p class="breadcrumb"><a href="{back}">{icon("back")}Shipments</a></p>'
    if parcel is None:
        return layout(stores, "Shipment unavailable", f'{breadcrumb}<div class="heading"><div><h1>Shipment unavailable</h1><p>This tracking number could not be found in {escape(brand)}.</p></div></div>', code, "shipments")
    orders = ", ".join(f"#{order}" for order in parcel.orders) or "—"
    customer_label, customer_timeline = timeline_preview(parcel.events, parcel.status, locale, get_settings(conn, shop))
    carrier_updated = "—"
    if parcel.provider_updated:
        carrier_updated = _scan_label(datetime.fromtimestamp(parcel.provider_updated, UTC).isoformat())
    fields = [
        ("Order", escape(orders)),
        ("Carrier", escape(parcel.carrier or "—")),
        ("Latest scan", _scan_label(parcel.latest_scan, show_age=True, is_open=parcel.status not in CLOSED)),
        ("Estimated delivery", escape(parcel.eta or "—")),
        ("Provider updated", escape(carrier_updated)),
    ]
    tracking_pages = get_tracking_pages()
    if shop in tracking_pages:
        public_link = page_url(tracking_pages[shop], parcel.number)
        fields.append(("Customer link", f'<a href="{escape(public_link, quote=True)}" target="_blank" rel="noreferrer">{escape(public_link)}</a>'))
    facts = "".join(f'<div><dt>{label}</dt><dd>{value}</dd></div>' for label, value in fields)
    actions = "".join(f'<a class="button secondary" href="/shipments/{code}?queue={key}">{icon(METRIC_ICONS[key])}{QUEUES[key][0]}</a>'
                      for key in QUEUES if key in parcel.queues)
    action_bar = f'<div class="actions">{actions}</div>' if actions else ""
    content = f'''{breadcrumb}<div class="heading"><div><h1 class="tracking-title">{escape(parcel.number)}</h1>
<p class="heading-meta">{_badge(parcel.status)}<span>{escape(brand)}</span><span aria-hidden="true">·</span><span>{escape(parcel.carrier or "—")}</span></p></div>{action_bar}</div>
<section class="panel shipment-facts" aria-label="Shipment details"><dl>{facts}</dl></section>
<div class="timeline-grid"><section class="panel"><div class="panel-heading"><div><h2>Carrier timeline</h2><p>Original scan descriptions from the stored carrier data.</p></div></div>{_raw_timeline(parcel.events)}</section>
<section class="panel customer-preview"><div class="panel-heading"><div><h2>Customer timeline</h2><p lang="{escape(locale)}">{customer_label}</p></div><span class="badge plain">Preview · {escape(locale.upper())}</span></div><div lang="{escape(locale)}">{customer_timeline}</div></section></div>'''
    return layout(stores, f"Shipment {parcel.number}", content, code, "shipments")


def export_chunks(conn, stores, code, query):
    """Stream one CSV record at a time using the shipment list filters."""
    filters = _filter_args(query)
    shop = stores[code][0]
    params = _params(shop)
    where = _filter_sql(conn, filters, params)
    status = _status_sql(filters, params)
    # Preload order names per parcel once instead of running a correlated subquery per shipment.
    order_map = {}
    for number, name in conn.execute(
        """SELECT DISTINCT p.number, o.name FROM parcels p
           JOIN orders o ON o.shop=p.shop AND o.order_id=p.order_id
           WHERE p.shop=? AND o.name<>'' ORDER BY o.name""",
        (shop,),
    ):
        order_map.setdefault(number, []).append(name)
    rows = conn.execute(
        f"""SELECT s.number, s.carrier, {_STATUS_SQL} AS status, s.eta, scan.last_scan {_FROM}
            WHERE {where}{status} ORDER BY s.rowid DESC, s.number""",
        params,
    )
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(("Orders", "Tracking number", "Carrier", "Status", "Latest scan", "Estimated delivery"))
    yield output.getvalue()
    for row in rows:
        output.seek(0)
        output.truncate(0)
        orders = order_map.get(row["number"], ())
        cells = (", ".join(f"#{name}" for name in orders), row["number"], row["carrier"] or "",
                 _label(row["status"]), row["last_scan"] or "", public_eta(row["eta"]) or "")
        writer.writerow(safe_cell(cell) for cell in cells)
        yield output.getvalue()


def render(conn, stores, path, query, *, locale=None):
    section, _, code = path.partition("/")
    if section == "export":
        return CSV, "".join(export_chunks(conn, stores, code, query))
    owns_snapshot = not conn.in_transaction
    if owns_snapshot:
        conn.execute("BEGIN")
    try:
        if not path:
            return HTML, _dashboard(conn, stores)
        if section == "shipments":
            return HTML, _shipments(conn, stores, code, query)
        if section == "detail":
            return HTML, _detail(conn, stores, code, query, locale or code)
        raise ValueError(f"Unsupported operator section {section!r}")
    finally:
        if owns_snapshot:
            conn.rollback()


CSS = (Path(__file__).resolve().parents[1] / "assets/operator.css").read_text(encoding="utf-8")
