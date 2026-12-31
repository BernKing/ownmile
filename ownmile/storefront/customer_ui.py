"""Render the branded customer lookup using public tracking milestones."""
import re
from datetime import date, datetime, timedelta, UTC
from html import escape
import unicodedata
from urllib.parse import parse_qs, urlsplit

from ownmile.tracking import db
from ownmile.tracking import last_mile
from ownmile.tracking.scan_details import LABELS as SCAN_DETAILS
from ownmile.storefront import feedback, route_visual, store_header, upsell
from ownmile.tracking.filters import public_eta, public_status, safe_status_label
from ownmile.tracking.public_timeline import DETAIL_STATES, event_day, shipment_milestones
from ownmile.storefront.styles import accent_style, page_css, theme_css
from ownmile.storefront.translations import COPY, ESTIMATE_COPY, MONTHS, PAGE_COPY
from ownmile.operations.tracking_analytics import estimate
from ownmile.operations.tracking_settings import get as get_settings, safe_url


_ICON_PATHS = {
    "cart": "M2 4h3l3 11h11l3-8H6 M10 20h.01 M18 20h.01 M10 19a1 1 0 1 0 .01 0 M18 19a1 1 0 1 0 .01 0",
    "document": "M6 3h8l4 4v14H6z M14 3v5h4 M9 12h6 M9 16h6",
    "handoff": "M2 5h12v3h4l4 5v5h-2a3 3 0 0 1-6 0h-4a3 3 0 0 1-6 0H3v-3h4v-2H1v-2h8V9H2z M6 18a1 1 0 1 0 2 0 1 1 0 1 0-2 0 M16 18a1 1 0 1 0 2 0 1 1 0 1 0-2 0",
    "truck": "M2 5h12v12H2z M14 9h4l4 4v4h-8 M18 9v4h4 M9 18a2 2 0 1 1-4 0 2 2 0 0 1 4 0 M20 18a2 2 0 1 1-4 0 2 2 0 0 1 4 0",
    "door": "M3 21h18 M6 21V3h12v18 M14 12h1",
    "check-circle": "M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0 M7.5 12l3 3 6-6",
    "check": "M5 12l4 4L19 6",
    "box": "M3 7l9-4 9 4v10l-9 4-9-4z M3 7l9 4 9-4 M12 11v10",
    "pin": "M20 10c0 6-8 11-8 11S4 16 4 10a8 8 0 1 1 16 0z M14.5 10a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0",
    "clock": "M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0 M12 6v6l4 2",
    "alert": "M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0 M12 7v6 M12 17h.01",
    "info": "M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0 M12 11v6 M12 7h.01",
    "return": "M8 4l-5 5 5 5 M3 9h11a6 6 0 0 1 0 12h-3",
}
_STEP_ICONS = ("cart", "box", "truck", "pin", "check-circle")
_STATUS_ICONS = {
    "pending": "clock", "info_received": "document", "picked_up": "box", "in_transit": "truck",
    "customs_processing": "document", "customs_cleared": "document", "out_for_delivery": "door",
    "available_for_pickup": "pin",
    "delivered": "check-circle", "delivery_attempted": "alert", "delivery_failed": "alert",
    "exception": "alert", "delayed": "clock", "return_scheduled": "return", "return_in_progress": "return", "returned": "return",
    "expired": "clock",
}

_STAGES = {
    "info_received": 1,
    "picked_up": 2,
    "in_transit": 2,
    "customs_processing": 2,
    "customs_cleared": 2,
    "out_for_delivery": 3,
    "available_for_pickup": 3,
    "delivered": 4,
}
_ETA_STATES = {"info_received", "picked_up", "in_transit", "customs_processing", "customs_cleared", "out_for_delivery", "delayed"}
_ATTENTION_STATES = DETAIL_STATES - {"available_for_pickup"}


_NON_DIGITS = re.compile(r"[^0-9]")
_WS = re.compile(r"\s+")


def _strip_invisible(value):
    if not isinstance(value, str):
        return ""
    if value.isascii():
        return "".join(ch for ch in value if ch >= " ").strip()
    return "".join(ch for ch in value if unicodedata.category(ch) not in {"Cf", "Cc"}).strip()


def _clean_ref(value):
    cleaned = _strip_invisible(value)
    if cleaned.startswith("#"):
        cleaned = cleaned.lstrip("#").strip()
    return cleaned


def _clean_tracking(value):
    cleaned = _strip_invisible(value)
    if cleaned.lower().startswith(("http://", "https://")):
        qs = parse_qs(urlsplit(cleaned).query, keep_blank_values=True)
        values = [value for key in ("nums", "tracking", "tracking_number") for value in qs.get(key, ())]
        if values:
            return _strip_invisible(values[0]) if len(values) == 1 else ""
    return cleaned


def _lookup(conn, shop, ref, email):
    ref = _clean_ref(ref)
    email = _strip_invisible(email)
    if not ref or not email or len(ref) > 150 or len(email) > 320:
        return []
    buyer = db.email_hash(email)
    # +o.order_id prevents SQLite from choosing the PK scan (shop, order_id) over the
    # selective lookup(shop, name, email_hash) index when ordering results.
    rows = conn.execute("""
        SELECT o.name AS order_name, od.created_date AS order_date, s.* FROM orders AS o
        LEFT JOIN order_dates AS od USING(shop, order_id)
        LEFT JOIN parcels AS p USING(shop, order_id) LEFT JOIN shipments AS s USING(shop, number)
        WHERE o.shop=? AND o.email_hash=? AND o.name=?
        ORDER BY +o.order_id, p.number
    """, (shop, buyer, ref.casefold())).fetchall()
    if rows:
        return rows
    compact = _WS.sub("", ref)
    # Resolve each spelling with its own collation. A mixed-collation OR may use
    # a binary index for both and miss a case-insensitive match.
    return conn.execute("""
        SELECT NULL AS order_name, NULL AS order_date, s.* FROM shipments AS s
        WHERE s.shop=:shop AND s.number IN (
            SELECT number FROM parcels WHERE shop=:shop AND number=:ref
            UNION
            SELECT number FROM parcels INDEXED BY parcel_number_nocase
            WHERE shop=:shop AND number=:compact COLLATE NOCASE
        ) AND EXISTS (
            SELECT 1 FROM parcels AS p JOIN orders AS o USING(shop, order_id)
            WHERE p.shop=s.shop AND p.number=s.number AND o.email_hash=:buyer
        )
    """, dict(shop=shop, ref=ref, compact=compact, buyer=buyer)).fetchall()


def _lookup_tracking(conn, shop, ref):
    ref = _clean_tracking(ref)
    if not ref or len(ref) > 150:
        return []
    rows = conn.execute("""
        SELECT s.* FROM shipments AS s WHERE s.shop=? AND s.number=? AND EXISTS (
            SELECT 1 FROM parcels AS p WHERE p.shop=s.shop AND p.number=s.number
        )
    """, (shop, ref)).fetchall()
    if rows:
        return rows
    compact = _WS.sub("", ref)
    if compact and "," not in compact:
        # Rescue case/space typos (e.g. "demo 1234 5678") via parcel_number_nocase index.
        rows = conn.execute("""
            SELECT s.* FROM shipments AS s WHERE s.shop=? AND s.number IN (
                SELECT DISTINCT p.number FROM parcels AS p INDEXED BY parcel_number_nocase
                WHERE p.shop=? AND p.number=? COLLATE NOCASE LIMIT 2
            )
        """, (shop, shop, compact)).fetchall()
        if rows:
            return rows if len(rows) == 1 else []
    if "," in ref:
        return []
    # A fulfillment can hold several numbers in one field ("A,B"); older links name only one of them.
    combined = conn.execute("""
        SELECT s.* FROM shipments AS s WHERE s.shop=? AND instr(s.number, ',') > 0
          AND instr(',' || lower(replace(s.number, ' ', '')) || ',', ',' || ? || ',') > 0 AND EXISTS (
            SELECT 1 FROM parcels AS p WHERE p.shop=s.shop AND p.number=s.number
        ) LIMIT 2
    """, (shop, compact.lower())).fetchall()
    return combined if len(combined) == 1 else []


def _record_lookup(conn, shop, matched):
    try:
        with conn:
            conn.execute("""
                INSERT INTO lookup_daily(shop, day, lookups, matched)
                VALUES (?, date('now'), 1, ?)
                ON CONFLICT(shop, day) DO UPDATE
                SET lookups=lookups+1, matched=matched+excluded.matched
            """, (shop, int(matched)))
    except Exception:
        # Analytics counter must never fail a customer's read-only tracking lookup.
        pass


def _url(value):
    try:
        return escape(safe_url(value), quote=True)
    except ValueError:
        return ""


def _icon(name, extra_class=""):
    return (
        f'<svg class="icon icon-{name}{extra_class}" width="24" height="24" viewBox="0 0 24 24"'
        ' fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"'
        f' aria-hidden="true" focusable="false"><path d="{_ICON_PATHS[name]}"></path></svg>'
    )


def _label(state, lang, settings):
    custom = settings.get("status_labels", {}).get(state, {}).get(lang)
    if safe_status_label(custom, settings.get("hide_keywords", ())):
        return escape(custom.strip())
    return escape(public_status(state, lang))


def _date_text(value, lang):
    try:
        day = date.fromisoformat(value)
    except (TypeError, ValueError):
        return escape(str(value or ""))
    if lang in {"cs", "de", "fi"}:
        return f"{day.day}. {MONTHS[lang][day.month - 1]} {day.year}"
    return f"{day.day} {MONTHS[lang][day.month - 1]} {day.year}"


def _short_date(value, lang):
    try:
        day = date.fromisoformat(value)
    except (TypeError, ValueError):
        return escape(str(value or ""))
    if lang in {"cs", "fi"}:
        return f"{day.day}. {day.month}."
    if lang == "de":
        return f"{day.day}. {MONTHS[lang][day.month - 1]}"
    return f"{day.day} {MONTHS[lang][day.month - 1]}"


def _time(value, lang):
    return f'<time datetime="{value}">{_date_text(value, lang)}</time>'


def _date_range(first, last, lang):
    return _time(first, lang) if first == last else f'{_time(first, lang)} – {_time(last, lang)}'


def _progress(state, observed, lang, copy, order_date):
    # Pickup and home delivery share a position, but each has its own date.
    # Events are newest first. After delivery keep the last local handoff.
    local = _STAGES["out_for_delivery"]
    handoff = state if _STAGES.get(state) == local else None
    stage_dates = {}
    for event in observed:
        stage = _STAGES.get(event["status"])
        if stage is None:
            continue
        if stage == local:
            handoff = handoff or event["status"]
            if event["status"] != handoff or stage in stage_dates:
                continue
        stage_dates[stage] = event_day(event)
    if order_date:
        stage_dates[0] = order_date
    achieved = set(stage_dates) | {0}
    if state in _STAGES:
        current = _STAGES[state]
        # Every stage up to the current one is complete, even when the carrier never reported it (a
        # delivered parcel with no "out for delivery" scan). A conflicting later history never shows
        # completion ahead of the current snapshot.
        achieved = set(range(current + 1))
    else:
        current = None
        achieved.discard(_STAGES["delivered"])
    steps = []
    for index, (label, glyph) in enumerate(zip(copy["steps"], _STEP_ICONS)):
        if index == local and handoff == "available_for_pickup":
            label = copy["pickup_step"]
        attrs = ' class="done"' if index in achieved else ""
        if index == current:
            attrs += ' aria-current="step"'
        complete = index in achieved and (index != current or current == _STAGES["delivered"])
        completed = f'<span class="sr-only"> ({copy["completed"]})</span>' if complete else ""
        check = _icon("check", " step-check") if index in achieved else ""
        day = f'<span class="step-date">{_short_date(stage_dates[index], lang)}</span>' if index in achieved and index in stage_dates else ""
        steps.append(f'<li{attrs}>{label}{completed}<span class="step-icon">{_icon(glyph)}{check}</span>{day}</li>')
    return (
        f'<div class="progress" role="group" aria-label="{copy["delivery_progress"]}">'
        f'<ol class="steps" role="list">{"".join(steps)}</ol></div>'
    )


def _timeline(events, lang, copy, settings):
    items = []
    seen = set()
    for event in events:
        day = event_day(event)
        moment = datetime.fromisoformat(event["time"])
        # Only an explicit offset lets us publish a clock time without exposing
        # origin-local time or guessing which time zone the carrier meant.
        stamp = _time(day, lang)
        instant = day
        if moment.tzinfo is not None:
            try:
                utc = moment.astimezone(UTC)
            except OverflowError:
                pass
            else:
                instant = utc.isoformat().replace("+00:00", "Z")
                clock = utc.strftime("%H:%M")
                stamp = f'<time datetime="{instant}">{_date_text(day, lang)} · {clock} UTC</time>'
        milestone = (instant, event["status"], event.get("detail"))
        if milestone in seen:
            continue
        seen.add(milestone)
        custom = settings.get("status_labels", {}).get(event["status"], {}).get(lang)
        has_custom = safe_status_label(custom, settings.get("hide_keywords", ()))
        if has_custom:
            label = escape(custom.strip())
        elif event.get("detail"):
            label = SCAN_DETAILS[lang][event["detail"]]
        else:
            label = escape(public_status(event["status"], lang))
        if not items:
            tone = (" attention" if event["status"] in _ATTENTION_STATES
                    else " done" if event["status"] == "delivered" else "")
            items.append(f'<li class="current{tone}"><div class="event-card">{stamp}'
                         f'<span class="latest">{copy["latest"]}</span><strong>{label}</strong></div></li>')
        else:
            items.append(f'<li><div class="event-card">{stamp}<span>{label}</span></div></li>')
    body = (
        '<ol class="events" role="list">' + "".join(items) + "</ol>"
        if items else f'<p class="empty">{copy["empty_history"]}</p>'
    )
    return f'<section class="timeline" aria-label="{copy["updates"]}">{body}</section>'


def timeline_preview(raw_events, status, lang, settings):
    """Render the same public timeline and headline used for a customer parcel."""
    lang = lang if lang in COPY else "en"
    state, visible = shipment_milestones(raw_events, status, settings)
    return _label(state, lang, settings), _timeline(visible, lang, COPY[lang], settings)


def _delivery_window(conn, shop, row, state, lang, copy):
    if state not in _ETA_STATES:
        return ""
    eta = public_eta(row["eta"])
    if eta:
        return f'<p class="eta">{copy["eta_carrier"]} <strong>{_time(eta, lang)}</strong></p>'
    fallback = estimate(conn, shop, row)
    if not fallback:
        return ""
    first, last = fallback
    dates = _date_range(first, last, lang)
    return f'<p class="eta">{copy["eta_history"]} <strong>{dates}</strong><small>{copy["eta_history_note"]}</small></p>'


def _shipment_items(products, heading):
    if not products:
        return ""
    items = []
    for product in products:
        title = escape(product["title"])
        link = _url(product["product_url"])
        if link:
            title = f'<a href="{link}" rel="noreferrer">{title}</a>'
        src = product["image_url"] or ""
        image = ""
        if _url(src) and urlsplit(src).netloc == "cdn.shopify.com":
            image = f'<img class="item-image" src="{escape(src, quote=True)}" alt="" loading="lazy" referrerpolicy="no-referrer">'
        variant = f'<span class="item-variant">{escape(product["variant"])}</span>' if product["variant"] else ""
        quantity = escape(str(product["quantity"]))
        items.append(f'<li><div class="item-thumb">{image}<span class="item-quantity">'
                     f'<span class="sr-only">× </span>{quantity}</span></div><div>{title}{variant}</div></li>')
    return f'<section class="parcel-details"><h3>{heading}</h3><ul class="shipment-items" role="list">{"".join(items)}</ul></section>'


def _hidden(text, settings):
    text = text.casefold()
    return any(keyword.strip().casefold() in text for keyword in settings.get("hide_keywords", ()) if keyword.strip())


def _parcel_details(conn, shop, row, lang, settings, include_items, handoff, products_cache=None):
    page = PAGE_COPY[lang]
    number = row["number"]
    digits = _NON_DIGITS.sub("", number)
    masked_primary = ("•••• " + digits[-4:] if len(digits) >= 4 and number != digits[-4:]
                      and not _hidden(number, settings) else "")
    primary = f'<p>{page["tracking_number"]} <strong>{masked_primary}</strong></p>' if masked_primary else ""
    local = ""
    if handoff:
        carrier = handoff["carrier"]
        masked = handoff["masked_number"] or ""
        postal = handoff.get("postal_number")
        if not _hidden(f"{carrier} {masked} {postal or ''}", settings):
            tracking = (f'<span class="handoff-number">{escape(masked)}</span>'
                        if masked and masked != masked_primary else "")
            if postal and include_items:
                tracking = (f'<a class="handoff-number" rel="noreferrer" '
                            f'href="https://appserver.ctt.pt/CustomerArea/PublicArea_Detail?ObjectCodeInput={postal}">{postal}</a>')
            elif handoff.get("tracking_url") and include_items:
                tracking = (f'<a class="handoff-number" rel="noreferrer" href="{escape(handoff["tracking_url"], quote=True)}">'
                            f'{escape(handoff["tracking_number"])}</a>')
            local = (f'<section class="parcel-details"><h3>{page["carrier"]}</h3>'
                     f'<div class="final-carrier">{_icon("handoff")}<div>{escape(carrier)}{tracking}</div></div></section>')
    summary = f'<section class="parcel-details">{primary}</section>' if primary else ""
    summary += local
    products = []
    if include_items or settings.get("show_catalog_on_tracking"):
        raw_products = db.shipment_products(conn, shop, row["number"])
        if products_cache is not None:
            products_cache[number] = raw_products
        products = raw_products if include_items else [product for product in raw_products if _url(product["product_url"])]
    items = _shipment_items(products, page["items"])
    return f'<aside class="parcel-aside">{summary}{items}</aside>' if summary or items else ""


def _freshness(visible, lang):
    if not visible:
        return ""
    try:
        latest_day = date.fromisoformat(event_day(visible[0]))
    except (TypeError, ValueError):
        return ""
    delta = (datetime.now(UTC).date() - latest_day).days
    if delta < 0 or delta > 365:
        return ""
    page = PAGE_COPY[lang]
    if delta == 0:
        label = page["updated_today"]
    elif delta == 1:
        label = page["updated_yesterday"]
    else:
        label = page["updated_days_ago"].format(n=delta)
    return f'<span class="freshness">{escape(label)}</span>'


def _parcel(conn, shop, row, index, lang, copy, settings, include_items, state_cache=None, products_cache=None,
            *, route="", ref=None, email=None, tracking_only=False):
    state, visible = shipment_milestones(row["events"], row["status"], settings)
    if state_cache is not None:
        state_cache[row["number"]] = state
    label = _label(state, lang, settings)
    action = copy["actions"].get(state)
    highlight = " highlight" if state in _ATTENTION_STATES else ""
    is_problem = state in (_ATTENTION_STATES | {"available_for_pickup"})
    support_cta = ""
    if is_problem and settings.get("show_exception_help_cta"):
        support_href = _url(settings.get("support_url"))
        if support_href:
            support_cta = f'<a class="action-cta" href="{support_href}" rel="noreferrer">{copy["support"]} →</a>'
    show_advice = bool(action and (settings.get("show_next_step", True) or (is_problem and settings.get("show_exception_help_cta"))))
    instructions = (
        f'<p class="action{highlight}">{_icon("alert" if highlight else "info")}'
        f'<span class="action-copy"><strong>{copy["next_step"]}</strong>{action}{support_cta}</span></p>'
        if show_advice else ""
    )
    progress = ""
    if settings.get("show_progress", True):
        order_date = (row["order_date"] if "order_date" in row.keys() and row["order_date"]
                      else db.parcel_order_date(conn, shop, row["number"]))
        progress = _progress(state, visible, lang, copy, order_date)
    handoff_carrier = None
    aside = ""
    show_details = settings.get("show_details", True)
    show_route = settings.get("show_route_visual")
    # Reuse the same handoff only within this authorized parcel render.
    handoff = last_mile.details(conn, shop, row["number"]) if show_details or show_route else None
    if show_details:
        aside = _parcel_details(conn, shop, row, lang, settings, include_items, handoff, products_cache=products_cache)
    if show_route and handoff and not _hidden(handoff["carrier"], settings):
        handoff_carrier = handoff["carrier"]
    route_map = route_visual.render(state, lang, local_carrier=handoff_carrier) if show_route else ""
    history = _timeline(visible, lang, copy, settings) if settings.get("show_history", True) else ""
    eta = (_delivery_window(conn, shop, row, state, lang, copy)
           if settings.get("show_details", True) and settings.get("show_delivery_estimate", True) else "")
    freshness = _freshness(visible, lang) if settings.get("show_freshness_badge") else ""
    csat = (
        feedback.render_prompt(conn, shop, row["number"], route, lang, ref=ref, email=email, tracking_only=tracking_only)
        if state == "delivered" and settings.get("show_feedback_prompt") and route else ""
    )
    columns = "parcel-columns" if aside else "parcel-columns single"
    return (
        f'<article class="parcel">{progress}{route_map}<div class="{columns}"><div><div class="parcel-head">'
        + (f'<p class="parcel-name">{copy["parcel"]} {index}</p>' if index else "") +
        f'<div class="status-heading{highlight}">'
        f'<h2 class="status-copy"><span>{PAGE_COPY[lang]["status"]}</span> {label}</h2>{freshness}</div>'
        f'{instructions}{eta}</div>{history}{csat}</div>{aside}</div></article>'
    )


def render_parcels(conn, shop, rows, lang, settings, *, include_items=True, _state_cache=None, _products_cache=None,
                   route="", ref=None, email=None, tracking_only=False):
    """Render shipments already authorized by a customer lookup or account."""
    copy = COPY[lang]
    parcels = [row for row in rows if row["number"]]
    if not parcels:
        if settings.get("show_pre_fulfillment_progress") and settings.get("show_progress", True):
            order_date = rows[0]["order_date"] if rows and "order_date" in rows[0].keys() else None
            progress = _progress("pending", (), lang, copy, order_date)
            return f'<article class="parcel">{progress}<p class="panel notice" role="status">{copy["waiting"]}</p></article>'
        return f'<p class="panel notice" role="status">{copy["waiting"]}</p>'
    # Number parcels only when there is more than one to tell apart.
    numbered = len(parcels) > 1
    return "".join(
        _parcel(conn, shop, row, index if numbered else None, lang, copy, settings, include_items,
                state_cache=_state_cache, products_cache=_products_cache,
                route=route, ref=ref, email=email, tracking_only=tracking_only)
        for index, row in enumerate(parcels, 1)
    )


def _products(products, copy):
    links = []
    for product in products[:3]:
        href = _url(product.get("url"))
        title = product.get("title")
        if href and isinstance(title, str) and title.strip():
            links.append(f'<li><a href="{href}" rel="noreferrer">{escape(title.strip())}</a></li>')
    if not links:
        return ""
    return (
        f'<aside class="panel products"><h2>{copy["recommendations"]}</h2>'
        f'<ul role="list">{"".join(links)}</ul></aside>'
    )


def _order_window(days, now):
    if not isinstance(days, (list, tuple)) or len(days) != 2 or any(type(day) is not int for day in days):
        return None
    first, last = days
    if not 0 <= first <= last:
        return None
    today = now if now is not None else datetime.now(UTC)
    if isinstance(today, datetime):
        today = today.date()
    try:
        return ((today + timedelta(days=first)).isoformat(), (today + timedelta(days=last)).isoformat())
    except OverflowError:
        return None


def render_estimate(shop_settings, brand, lang, now=None, *, fallback_days=None, themed=False, localized=False):
    """Show a store's configured calendar-day estimate (or historical fallback) without customer data."""
    lang = lang if lang in COPY else "en"
    title, unavailable, note = ESTIMATE_COPY[lang]
    brand = escape(shop_settings.get("brand") or brand)
    days = shop_settings.get("order_eta_days") or fallback_days
    window = _order_window(days, now)
    content = f'<p class="empty">{unavailable}</p>'
    if window:
        first, last = window
        dates = _date_range(first, last, lang)
        content = f'<p class="estimate-dates"><strong>{dates}</strong></p><p class="empty">{note}</p>'
    colors = accent_style(shop_settings.get("accent"), shop_settings.get("progress_color"), shop_settings.get("border_radius"))
    if themed:
        language = f' lang="{lang}"' if localized else ""
        inner = f'<section class="panel"><p class="brand">{brand}</p><h1>{title}</h1>{content}</section>'.replace("{", "&#123;")
        return (f'<style>{theme_css(shop_settings.get("theme") or shop_settings.get("typography"))}</style>'
                f'<div id="tracking-portal"{language} style="{colors}"><div class="estimate">{inner}</div></div>')
    return f"""<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} · {brand}</title><style>{page_css(shop_settings)}</style></head>
<body style="{colors}">
<main class="estimate"><section class="panel"><p class="brand">{brand}</p><h1>{title}</h1>{content}</section></main>
</body></html>"""


def _forms(route, copy, page, show_tracking, *, ref="", tracking_ref=""):
    def ref_input(typed):
        value = f' value="{escape(typed, quote=True)}"' if typed else ""
        return f'<input name="ref"{value} required maxlength="150" autocomplete="off" spellcheck="false">'

    order_label = page["order_number"] if show_tracking else copy["reference"]
    order = (
        f'<form class="lookup-card" method="post" action="{route}"><h2>{page["order_lookup"]}</h2>'
        f'<label>{order_label}{ref_input(ref)}</label>'
        f'<label>{copy["email"]}<input name="email" required type="email" maxlength="320" autocomplete="email"></label>'
        f'<button>{copy["submit"]}</button></form>'
    )
    if not show_tracking:
        return f'<div class="lookup-forms single">{order}</div>'
    tracking = (
        f'<form class="lookup-card" method="post" action="{route}"><h2>{page["tracking_lookup"]}</h2>'
        f'<input type="hidden" name="mode" value="tracking"><label>{page["tracking_number"]}{ref_input(tracking_ref)}</label>'
        f'<button>{page["track_parcel"]}</button></form>'
    )
    return f'<div class="lookup-forms">{order}<span class="lookup-separator">{page["or"]}</span>{tracking}</div>'


def _help(settings, lang, copy, page):
    if not settings.get("show_help", True):
        return "", ""
    text = settings.get("help_text", {}).get(lang, page["help_text"])
    support = _url(settings.get("support_url"))
    contact = ""
    if settings.get("show_support_contact", True) and (text or support):
        detail = f'<p>{escape(text)}</p>' if text else ""
        link = f'<a href="{support}" rel="noreferrer">{copy["support"]}</a>' if support else ""
        contact = f'<section class="customer-support" aria-label="{page["help"]}">{detail}{link}</section>'
    questions = "".join(
        f'<details><summary>{escape(entry["question"])}</summary><p>{escape(entry["answer"])}</p></details>'
        for entry in settings.get("faq", {}).get(lang, ()) if entry["question"] and entry["answer"]
    )
    faqs = f'<section class="customer-help"><h2 class="faq-heading">{page["faq"]}</h2>{questions}</section>' if questions else ""
    return contact, faqs


def render(conn, shop, brand, code, lang, ref=None, email=None, *, base_path=None, tracking_ref=None, themed=False,
           localized=False, on_match=None, settings=None, vote=None, focus_results=False):
    route = escape(base_path if base_path is not None else "/" + code, quote=True)
    if settings is None:
        settings = get_settings(conn, shop)
    brand = escape(settings.get("brand") or brand)
    lang = lang if lang in COPY else code if code in COPY else "en"
    copy = COPY[lang]
    page = PAGE_COPY[lang]
    title = escape(settings.get("page_title", {}).get(lang) or copy["title"])
    intro = settings.get("intro", {}).get(lang, copy["intro"])
    subtitle = f'<p class="intro">{escape(intro)}</p>' if intro else ""
    show_tracking = settings.get("show_tracking_lookup", True)
    # On a phone the forms fill the screen, so a store can show the answer above them and keep what was typed.
    results_first = bool(settings.get("results_first"))
    typed = {"ref": ref or "", "tracking_ref": tracking_ref or ""} if results_first else {}
    form = _forms(route, copy, page, show_tracking, **typed)
    results = []
    extra_css = ""
    tracking_only = tracking_ref is not None
    result_focus = ""
    if tracking_only or ref is not None or email is not None:
        if tracking_only:
            rows = _lookup_tracking(conn, shop, tracking_ref) if show_tracking else []
        else:
            rows = _lookup(conn, shop, ref, email)
        if rows and on_match:
            on_match()
        _record_lookup(conn, shop, bool(rows))
        if tracking_only or focus_results:
            # Focusing a tall region can scroll to the second parcel. Target its label at the top.
            result_focus = ' id="tracking-results" role="region" aria-labelledby="tracking-results-label"'
            results.append(f'<span id="tracking-results-label" class="sr-only" tabindex="-1" autofocus>{page["results"]}</span>')
        if rows:
            if vote and settings.get("show_feedback_prompt"):
                for row in rows:
                    if row["number"] and feedback.parcel_hash(shop, row["number"]) == vote[0]:
                        feedback.record(conn, shop, row["number"], vote[1], settings=settings)
                        break
            order_name = None if tracking_only else rows[0]["order_name"]
            if settings.get("show_order_heading"):
                if tracking_only and settings.get("show_catalog_on_tracking"):
                    order_name = db.parcel_order_name(conn, shop, rows[0]["number"])
                if order_name:
                    reference = escape(order_name.lstrip("#"))
                    results.append(f'<h2 class="order-result">{page["order"]} #{reference}</h2>')
            state_cache = {}
            products_cache = {}
            results.append(render_parcels(conn, shop, rows, lang, settings, include_items=not tracking_only,
                                          _state_cache=state_cache, _products_cache=products_cache,
                                          route=route, ref=tracking_ref if tracking_only else ref, email=email,
                                          tracking_only=tracking_only))
            # After the shipment history: post-purchase suggestions, off unless the store enables them.
            suggestions = ""
            if not tracking_only or settings.get("show_catalog_on_tracking"):
                suggestions = upsell.block(conn, shop, rows, settings, lang, order_name=order_name,
                                           parcel_states=state_cache, parcel_products=products_cache)
            if suggestions:
                results.append(suggestions)
                extra_css = upsell.css()
        else:
            miss = page["tracking_miss"] if tracking_only else copy["no_result"]
            results.append(f'<p class="panel notice" role="status">{miss}</p>')
        if rows and not tracking_only:
            results.append(_products(settings.get("products", []), copy))
    content = f'<div class="results"{result_focus}>{"".join(results)}</div>' if any(results) else ""
    support, faq = _help(settings, lang, copy, page)
    inner = f'<div class="tracking-hero"><h1>{title}</h1>{subtitle}</div>'
    if results_first and content:
        inner += content + form + support
        extra_css += ".results{margin-top:0}.results+.lookup-forms{margin-top:2.5rem}"
    else:
        inner += form + support + content
    colors = accent_style(settings.get("accent"), settings.get("progress_color"), settings.get("border_radius"))
    if themed:
        language = f' lang="{lang}"' if localized else ""
        theme_faq = bool(settings.get("hide_default_faq_on_theme"))
        fragment = (inner + ("" if theme_faq else faq)).replace("{", "&#123;")
        return (f'<style>{theme_css(settings.get("theme") or settings.get("typography"))}{extra_css}</style>'
                f'<div id="tracking-portal"{language} style="{colors}">'
                f'<div class="wrap tracking-page">{fragment}</div></div>')
    return f"""<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} · {brand}</title><style>{page_css(settings)}{extra_css}</style></head>
<body style="{colors}">
{store_header.render(settings, brand)}
<main class="wrap tracking-page">{inner}{faq}</main>
</body></html>"""


def render_preview(settings, shop, brand, code, lang, *args, **kwargs):
    """Use one fictional order for the private editor and offline theme previews."""
    from contextlib import closing
    import json
    from ownmile.storefront.page_defaults import DEFAULT_PREVIEW_PRODUCTS

    today = datetime.now(UTC).date()
    with closing(db.connect(":memory:")) as demo, demo:
        demo.execute("INSERT INTO shop_settings VALUES(?,?)", (shop, json.dumps(settings)))
        number = "DEMO10010001"
        db.replace_order(demo, shop, "example-order", "#1001", "demo@example.test", [{
            "number": number, "status": "in_transit",
            "events": [{"time": (today - timedelta(days=age)).isoformat(), "status": status} for age, status in (
                (6, "info_received"), (5, "picked_up"), (3, "customs_processing"), (1, "in_transit"))],
            "products": settings.get("preview_products") or DEFAULT_PREVIEW_PRODUCTS,
        }], created_at=(today - timedelta(days=8)).isoformat())
        demo.execute("INSERT INTO shipment_last_mile VALUES(?,?,?,?)", (shop, number, "DHL", "0001"))
        return render(demo, shop, brand, code, lang, *args, **kwargs)
