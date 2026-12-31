"""Local, aggregate shipment reporting and estimates based on observed scans."""

from collections import Counter, OrderedDict, defaultdict
from datetime import date, datetime, timedelta, UTC
from html import escape
import json
from math import ceil
from pathlib import Path
import shutil
from statistics import median
from string import ascii_lowercase, ascii_uppercase
import subprocess
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Lock
from time import monotonic

from ownmile.tracking.filters import public_eta, public_milestones

MIN_ESTIMATE_SAMPLES = 20
ESTIMATE_HISTORY_DAYS = 180
_ESTIMATE_SCAN_LIMIT = 4000
_ESTIMATE_CACHE_TTL = 900
_ESTIMATE_CACHE_SIZE = 32
_ESTIMATE_CACHE = OrderedDict()
_ESTIMATE_LOCK = Lock()
_ESTIMATE_BUILDING = set()
_SQLITE_NOCASE = str.maketrans(ascii_uppercase, ascii_lowercase)
ACTIVE_STAGES = {"picked_up", "in_transit", "customs_processing", "out_for_delivery"}
_ESTIMATE_INTERRUPTS = {
    "delivered", "available_for_pickup", "delivery_attempted", "delivery_failed",
    "exception", "delayed", "returned", "return_in_progress", "expired",
}
_STATUS = {
    "pending": "Awaiting update", "info_received": "Label created", "picked_up": "Collected",
    "in_transit": "In transit", "customs_processing": "In customs",
    "out_for_delivery": "Out for delivery", "available_for_pickup": "Available for pickup",
    "delivered": "Delivered", "delivery_attempted": "Delivery attempted",
    "delivery_failed": "Delivery failed", "exception": "Exception", "delayed": "Delayed",
    "return_in_progress": "Returning to sender", "returned": "Returned", "expired": "Expired",
}
_PDF_SLOT = BoundedSemaphore()


def _milestones(raw):
    try:
        events = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return public_milestones(events)


def _ordered(a, b):
    if len(a) == 10 or len(b) == 10:
        return a[:10] <= b[:10]
    start, finish = datetime.fromisoformat(a), datetime.fromisoformat(b)
    if (start.tzinfo is None) != (finish.tzinfo is None):
        return a[:10] < b[:10]
    return start <= finish


def _first(milestones, stages):
    times = [event["time"] for event in milestones if event["status"] in stages]
    if not times:
        return None
    stamps = [datetime.fromisoformat(value) for value in times]
    if all(stamp.tzinfo is not None for stamp in stamps):
        return times[min(range(len(times)), key=stamps.__getitem__)]
    return min(times)


_REPORT_CACHE = OrderedDict()
_REPORT_LOCK = Lock()
_REPORT_CACHE_TTL = 60
_REPORT_CACHE_SIZE = 32


def _observed_delivery(milestones, stages, today, *, delivery=None):
    first_scan = _first(milestones, stages)
    if delivery is None:
        delivery = _first(milestones, {"delivered"})
    if not first_scan or not delivery or not _ordered(first_scan, delivery):
        return None
    start_day, end_day = (date.fromisoformat(value[:10]) for value in (first_scan, delivery))
    if start_day <= end_day <= today:
        return first_scan, delivery, (end_day - start_day).days
    return None


def _percentile(values, fraction):
    ordered = sorted(values)
    return ordered[ceil(fraction * len(ordered)) - 1]


def _historical_ranges(conn, shop, carrier, today):
    cutoff = (today - timedelta(days=ESTIMATE_HISTORY_DAYS)).isoformat()
    samples = defaultdict(dict)
    rows = conn.execute(
        """SELECT events FROM shipments
           WHERE shop = ? AND status = 'delivered' AND trim(carrier) = ? COLLATE NOCASE
           ORDER BY rowid DESC LIMIT ?""",
        (shop, carrier, _ESTIMATE_SCAN_LIMIT),
    )
    for (events,) in rows:
        milestones = _milestones(events)
        delivery = _first(milestones, {"delivered"})
        if not delivery:
            continue
        for stage in ACTIVE_STAGES:
            observed = _observed_delivery(milestones, {stage}, today, delivery=delivery)
            if observed:
                start, end, days = observed
                if start[:10] >= cutoff:
                    # Several parcels can share a fulfillment and its scan pair.
                    samples[stage][(start, end)] = days
    return {
        stage: (_percentile(days.values(), 0.10), _percentile(days.values(), 0.90))
        for stage, days in samples.items() if len(days) >= MIN_ESTIMATE_SAMPLES
    }


def _database_identity(conn):
    if conn.in_transaction:
        return None
    for _, schema, path in conn.execute("PRAGMA database_list"):
        if schema == "main" and path:
            try:
                info = Path(path).stat()
            except OSError:
                return None
            return path, info.st_dev, info.st_ino
    return None


def _cached(conn, key, compute, busy):
    """Serve public estimates from memory. One request refreshes; the others keep the known value or ``busy``."""
    identity = _database_identity(conn)
    if not identity:
        return compute()
    key = (identity, *key)
    with _ESTIMATE_LOCK:
        cached = _ESTIMATE_CACHE.get(key)
        if cached and monotonic() < cached[0]:
            _ESTIMATE_CACHE.move_to_end(key)
            return cached[1]
        if key in _ESTIMATE_BUILDING:
            return cached[1] if cached else busy
        _ESTIMATE_BUILDING.add(key)
    try:
        value = compute()
        with _ESTIMATE_LOCK:
            _ESTIMATE_CACHE[key] = (monotonic() + _ESTIMATE_CACHE_TTL, value)
            _ESTIMATE_CACHE.move_to_end(key)
            if len(_ESTIMATE_CACHE) > _ESTIMATE_CACHE_SIZE:
                _ESTIMATE_CACHE.popitem(last=False)
        return value
    finally:
        with _ESTIMATE_LOCK:
            _ESTIMATE_BUILDING.discard(key)


def _ranges(conn, shop, carrier, today):
    return _cached(conn, ("stage", shop, carrier.translate(_SQLITE_NOCASE), today),
                   lambda: _historical_ranges(conn, shop, carrier, today), {})


def estimate(conn, shop, shipment_row, *, today=None):
    """Estimate a same-carrier, same-stage date range from recent deliveries."""
    today = today or datetime.now(UTC).date()
    stage = shipment_row["status"]
    carrier = (shipment_row["carrier"] or "").strip()
    if stage not in ACTIVE_STAGES or not carrier or public_eta(shipment_row["eta"]):
        return None
    current = _milestones(shipment_row["events"])
    anchor = _first(current, {stage})
    if not anchor:
        return None
    if any(event["status"] in _ESTIMATE_INTERRUPTS and _ordered(anchor, event["time"])
           for event in current):
        return None
    anchor_day = date.fromisoformat(anchor[:10])
    if not today - timedelta(days=ESTIMATE_HISTORY_DAYS) <= anchor_day <= today:
        return None
    sample_range = _ranges(conn, shop, carrier, today).get(stage)
    if not sample_range:
        return None
    earliest, latest = (anchor_day + timedelta(days=days) for days in sample_range)
    if earliest < today:
        return None
    return earliest.isoformat(), latest.isoformat()


def _lookup_days(conn, shop, start, today):
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'lookup_daily'"
    ).fetchone()
    if not exists:
        return []
    return conn.execute(
        """SELECT day, lookups, matched FROM lookup_daily
           WHERE shop = ? AND day BETWEEN ? AND ? ORDER BY day""",
        (shop, start.isoformat(), today.isoformat()),
    ).fetchall()


_EXCEPTION_LABELS = frozenset({
    "Delivery attempted", "Delivery failed", "Exception", "Delayed",
    "Returning to sender", "Returned", "Expired",
})


def store_delivery_window(conn, shop, *, today=None):
    """Return cached (p10, p90) calendar days from order to delivery for a store, or None."""
    today = today or datetime.now(UTC).date()
    return _cached(conn, ("window", shop, today), lambda: _delivery_window(conn, shop, today), None)


def _delivery_window(conn, shop, today):
    cutoff = today - timedelta(days=ESTIMATE_HISTORY_DAYS)
    observations = {}
    rows = conn.execute(
        """SELECT s.events, (SELECT MIN(d.created_date) FROM parcels p
                  CROSS JOIN order_dates d ON d.shop=p.shop AND d.order_id=p.order_id
                  WHERE p.shop=s.shop AND p.number=s.number)
           FROM shipments s WHERE s.shop=? AND s.status='delivered'""", (shop,))
    for events, order_date in rows:
        if not order_date or order_date < cutoff.isoformat():
            continue
        observed = _observed_delivery(_milestones(events), ACTIVE_STAGES, today)
        if observed:
            first, delivered, _ = observed
            try:
                placed = date.fromisoformat(order_date)
            except ValueError:
                continue
            if cutoff <= placed <= date.fromisoformat(first[:10]):
                duration = (date.fromisoformat(delivered[:10]) - placed).days
                pair = first, delivered
                observations[pair] = max(duration, observations.get(pair, 0))
    samples = observations.values()
    if len(samples) < MIN_ESTIMATE_SAMPLES:
        return None
    return (_percentile(samples, 0.10), _percentile(samples, 0.90))


def _report_uncached(conn, shop, days, today):
    status_counts = Counter()
    carrier_counts = defaultdict(Counter)
    transit = defaultdict(list)
    handling_days = []
    door_to_door = []
    # CROSS JOIN fixes the join order in SQLite. The planner cannot be trusted to start from the parcel
    # before it has statistics, and the other order reads every order date once per shipment.
    rows = conn.execute(
        """SELECT s.status, s.carrier, s.events,
                      (SELECT MIN(d.created_date) FROM parcels p
                       CROSS JOIN order_dates d ON d.shop=p.shop AND d.order_id=p.order_id
                       WHERE p.shop=s.shop AND p.number=s.number) AS order_date
               FROM shipments s WHERE s.shop = ?""",
        (shop,),
    )
    for state, carrier, events, order_date in rows:
        state = _STATUS.get(state, "Status unavailable")
        carrier = (carrier or "").strip() or "Carrier unavailable"
        status_counts[state] += 1
        carrier_counts[carrier][state] += 1
        if state == "Delivered":
            milestones = _milestones(events)
            observed = _observed_delivery(milestones, ACTIVE_STAGES, today)
            if observed:
                first_scan, delivery, t_days = observed
                transit[carrier].append(t_days)
                if order_date:
                    try:
                        od = date.fromisoformat(order_date)
                        fs = date.fromisoformat(first_scan[:10])
                        dd = date.fromisoformat(delivery[:10])
                        if od <= fs <= dd <= today:
                            handling_days.append((fs - od).days)
                            door_to_door.append((dd - od).days)
                    except ValueError:
                        pass
    start = today - timedelta(days=days - 1)
    return status_counts, carrier_counts, transit, _lookup_days(conn, shop, start, today), handling_days, door_to_door


def _report(conn, shop, days, today):
    identity = _database_identity(conn)
    if not identity:
        return _report_uncached(conn, shop, days, today)
    data_ver = conn.execute("PRAGMA data_version").fetchone()[0]
    total_changes = conn.total_changes
    key = (identity, shop, days, today, data_ver, total_changes)
    with _REPORT_LOCK:
        cached = _REPORT_CACHE.get(key)
        if cached and monotonic() < cached[0]:
            _REPORT_CACHE.move_to_end(key)
            return cached[1]
    result = _report_uncached(conn, shop, days, today)
    with _REPORT_LOCK:
        _REPORT_CACHE[key] = (monotonic() + _REPORT_CACHE_TTL, result)
        _REPORT_CACHE.move_to_end(key)
        if len(_REPORT_CACHE) > _REPORT_CACHE_SIZE:
            _REPORT_CACHE.popitem(last=False)
    return result


_NUM = ' class="num"'


class _Html(str):
    """A table cell that is already escaped markup."""


def _cell(value):
    return value if isinstance(value, _Html) else escape(str(value))


def _table(headers, rows):
    head = "".join(
        f'<th scope="col"{_NUM if index else ""}>{escape(label)}</th>'
        for index, label in enumerate(headers)
    )
    body = "".join(
        f'<tr><th scope="row">{_cell(row[0])}</th>' +
        "".join(f'<td class="num" data-label="{escape(label)}">{_cell(cell)}</td>'
                for label, cell in zip(headers[1:], row[1:])) + "</tr>"
        for row in rows
    )
    return f'<div class="table-scroll"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


_TONES = {label: key for key, label in _STATUS.items()}
_CSP = ("<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; "
        "img-src data:; style-src 'unsafe-inline'; form-action 'self'\">")


def _status_cell(label):
    from ownmile.operations.operator_ui import STATUS
    tone = STATUS.get(_TONES.get(label, ""), ("", "neutral"))[1]
    return _Html(f'<span class="status-label"><span class="dot {tone}"></span>{escape(label)}</span>')


def _render(conn, stores, code, query, *, printing=False, today=None):
    from ownmile.operations.operator_ui import icon, layout

    today = today or datetime.now(UTC).date()
    shop, brand = stores[code]
    choices = ("7", "30", "90")
    window = query.get("days", ["30"])[0]
    window = window if window in choices else "30"
    statuses, carriers, transit, lookups, handling_days, door_to_door = _report(conn, shop, int(window), today)
    parcel_count = statuses.total()
    delivered = statuses.get("Delivered", 0)
    exceptions = sum(statuses.get(label, 0) for label in _EXCEPTION_LABELS)
    pickup = statuses.get("Available for pickup", 0)
    delivery_rate = f"{delivered / parcel_count:.1%} delivered" if parcel_count else "No shipments yet"
    durations = [duration for samples in transit.values() for duration in samples]
    total_lookups = sum(row[1] for row in lookups)
    matched_lookups = sum(row[2] for row in lookups)
    matched_rate = f"{matched_lookups / total_lookups:.1%}" if total_lookups else "—"
    from ownmile.storefront import feedback
    csat = feedback.summary(conn, shop)
    slices = (
        ("Delivered", delivered, "green", "status=delivered"),
        ("In progress", parcel_count - delivered - pickup - exceptions, "blue", ""),
        ("Awaiting pickup", pickup, "purple", "queue=pickup"),
        ("Exceptions", exceptions, "red", "queue=exceptions"),
    )
    bar = "".join(f'<span class="{tone}" style="flex:{count}"></span>'
                  for _, count, tone, _ in slices if count)
    legend = []
    for label, count, tone, target in slices:
        share = f"{count / parcel_count:.1%}" if parcel_count else "—"
        row = (f'<span class="dot {tone}"></span><span>{label}</span>'
               f'<strong>{count:,}</strong><span class="muted">{share}</span>')
        legend.append(f'<a href="/shipments/{escape(code)}?{target}">{row}</a>' if target else f'<div>{row}</div>')

    timings = []
    for label, samples, detail in (
        ("Handling", handling_days, "Order to first scan"),
        ("Carrier transit", durations, "First scan to delivery"),
        ("Door to door", door_to_door, "Order to delivery"),
    ):
        value = median(samples) if samples else None
        text = f"{value:g} day" + ("" if value == 1 else "s") if samples else "—"
        timings.append(f'<div><dt>{label}<small>{detail} · {len(samples):,} samples</small></dt><dd>{text}</dd></div>')
    if csat["total"]:
        timings.append(f'<div><dt>Delivery CSAT<small>{csat["total"]:,} responses</small></dt>'
                       f'<dd>{csat["rate"]:.0%}</dd></div>')

    status_table = _table(
        ("Status", "Parcels", "Share"),
        ((_status_cell(state), f"{count:,}", f"{count / parcel_count:.1%}") for state, count in statuses.most_common()),
    ) if parcel_count else '<p class="panel-empty">No tracked parcels for this shop.</p>'
    carrier_rows = []
    for name, counts in sorted(carriers.items(), key=lambda item: (-item[1].total(), item[0].casefold())):
        samples = transit.get(name, [])
        total_c = counts.total()
        deliv_c = counts.get("Delivered", 0)
        exc_c = sum(counts.get(lbl, 0) for lbl in _EXCEPTION_LABELS)
        carrier_rows.append((
            name, f"{total_c:,}",
            _Html(f'{deliv_c:,}<span class="share">{deliv_c / total_c:.0%}</span>') if total_c else "0",
            f"{exc_c / total_c:.1%}" if total_c else "—",
            f"{len(samples):,}",
            f"{median(samples):g} days" if samples else "—",
            f"{_percentile(samples, 0.90)} days" if samples else "—",
        ))
    carrier_table = _table(
        ("Carrier", "Tracked", "Delivered", "Exceptions", "Timed deliveries", "Median transit", "90th percentile"),
        carrier_rows,
    ) if carrier_rows else '<p class="panel-empty">Carrier statistics will appear when tracked parcels are available.</p>'
    lookup_table = _table(
        ("UTC date", "Lookups", "Matched", "Match rate"),
        ((day, f"{total:,}", f"{matched:,}", f"{matched / total:.1%}" if total else "—")
         for day, total, matched in reversed(lookups)),
    ) if lookups else '<p class="panel-empty">No customer lookup activity recorded in this period.</p>'
    safe_code, safe_brand = escape(code, quote=True), escape(brand)
    first_day = today - timedelta(days=int(window) - 1)
    periods = []
    for choice in choices:
        selected = ' aria-current="true"' if choice == window else ""
        periods.append(f'<a href="?days={choice}#lookups" aria-label="{choice} days"{selected}>{choice}d</a>')
    export = "" if printing or not shutil.which("chromium") else (
        f'<a class="button secondary screen-only" aria-label="Download PDF" '
        f'href="/analytics/{safe_code}.pdf?days={window}">{icon("download")} PDF</a>')
    content = f"""<p class="print-only muted">{safe_brand} · Parcel Operations</p>
<div class="heading report-heading"><div><h1>Analytics</h1>
<p>Shipment snapshot · {today:%d %b %Y} UTC</p></div>{export}</div>
<div class="analytics-grid summary-grid">
<section class="panel snapshot"><h2>Tracked parcels</h2>
<div class="snapshot-total">{parcel_count:,}<span>{delivery_rate}</span></div>
<div class="split-bar" aria-hidden="true">{bar}</div>
<div class="snapshot-legend">{''.join(legend)}</div></section>
<section class="panel timing"><h2>Median delivery times</h2><dl>{''.join(timings)}</dl></section>
</div>
<section class="panel carrier-list"><div class="panel-heading"><h2>Carrier performance</h2></div>{carrier_table}
<p class="panel-note">Transit covers {len(durations):,} delivered parcels with both a first scan and delivery date. Times use calendar days.</p></section>
<div class="analytics-grid">
<section class="panel"><div class="panel-heading"><h2>Shipment status</h2></div>{status_table}</section>
<section class="panel" id="lookups"><div class="panel-heading"><div><h2>Customer lookups</h2>
<p>{first_day:%d %b %Y} – {today:%d %b %Y} UTC</p></div>
<nav class="periods screen-only" aria-label="Lookup period">{''.join(periods)}</nav></div>
<p class="lookup-total"><strong>{total_lookups:,}</strong> searches · {matched_rate} matched</p>{lookup_table}</section>
</div>"""
    return layout(stores, f"Shipment analytics · {brand}", content, code, "analytics", head=_CSP)


def render(conn, stores, code, query):
    return _render(conn, stores, code, query)


class PDFUnavailable(RuntimeError):
    """The optional local PDF renderer could not produce a report."""


def render_pdf(conn, stores, code, query):
    browser = shutil.which("chromium")
    if not browser or not _PDF_SLOT.acquire(blocking=False):
        raise PDFUnavailable
    try:
        with TemporaryDirectory(prefix="tracking-analytics-") as directory:
            root = Path(directory)
            source, output = root / "report.html", root / "report.pdf"
            source.write_text(_render(conn, stores, code, query, printing=True), encoding="utf-8")
            subprocess.run([
                browser, "--headless", "--disable-background-networking", "--disable-component-update",
                "--disable-sync", "--disable-extensions", "--disable-domain-reliability", "--no-first-run",
                "--host-resolver-rules=MAP * ~NOTFOUND", "--no-pdf-header-footer",
                f"--user-data-dir={root / 'profile'}", f"--print-to-pdf={output}", source.as_uri(),
            ], check=True, timeout=15, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
               stderr=subprocess.DEVNULL)
            pdf = output.read_bytes()
            if not pdf.startswith(b"%PDF-"):
                raise PDFUnavailable
            return pdf
    except (OSError, subprocess.SubprocessError) as error:
        raise PDFUnavailable from error
    finally:
        _PDF_SLOT.release()
