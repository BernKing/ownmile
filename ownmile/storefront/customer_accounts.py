"""Render order tracking for a customer authenticated by Shopify's storefront proxy."""

from base64 import urlsafe_b64decode, urlsafe_b64encode
from binascii import Error
from html import escape
import re
from urllib.parse import urlencode

from ownmile.storefront import customer_ui
from ownmile.storefront.styles import accent_style, theme_css
from ownmile.operations.tracking_settings import get as get_settings
from ownmile.tracking.i18n import LANGUAGES, editor_languages, section


COPY = section("account")

CSS = """
.order-list{margin:1.5rem 0 0;padding:0;list-style:none}
.order-list li+li{border-top:1px solid #deddd5}
.order-list a,.order-back{color:var(--ink-accent);font-weight:650;text-underline-offset:.2em;overflow-wrap:anywhere}
.order-list a{display:block;padding:.9rem 1.35rem}
.order-list a:hover{background:#fcfbf8;border-radius:inherit}
.order-back{display:inline-block;margin:0 0 1rem}
.account-notice{margin-top:1.5rem}
"""

ORDER_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,800}")
_CUSTOMER_ID = re.compile(r"[1-9][0-9]{0,19}")


def _token(name):
    return urlsafe_b64encode(name.encode()).decode("ascii").rstrip("=")


def _name(token):
    if not ORDER_TOKEN.fullmatch(token):
        return None
    try:
        return urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("utf-8")
    except (Error, UnicodeDecodeError):
        return None


def _href(route, lang, order=None):
    fields = {"lang": lang}
    if order:
        fields["order"] = order
    return escape(f"{route}?{urlencode(fields)}", quote=True)


def _recent_orders(conn, shop, customer_id):
    return conn.execute("""
        SELECT o.name FROM order_customer AS customer
        JOIN orders AS o USING(shop,order_id)
        WHERE customer.shop=? AND customer.customer_id=?
        ORDER BY o.rowid DESC LIMIT 20
    """, (shop, customer_id)).fetchall()


def _order_detail(conn, shop, customer_id, name):
    return conn.execute("""
        SELECT s.* FROM (
            SELECT o.shop, o.order_id FROM orders AS o
            JOIN order_customer AS customer USING(shop,order_id)
            WHERE o.shop=? AND customer.customer_id=? AND o.name=?
            ORDER BY o.rowid DESC LIMIT 1
        ) AS authorized
        LEFT JOIN parcels AS p USING(shop,order_id)
        LEFT JOIN shipments AS s USING(shop,number)
        ORDER BY p.number
    """, (shop, customer_id, name)).fetchall()


def render(conn, shop, brand, code, lang, customer_id, base_path, query, *, languages=None):
    """Render only orders mapped to the storefront-verified customer and shop."""
    customer_id = str(customer_id)
    lang = lang if lang in COPY else code if code in COPY else "en"
    title, label, back, empty, unavailable = COPY[lang]
    route = base_path + "/account"
    settings = get_settings(conn, shop)
    brand = escape(settings.get("brand") or brand)
    order = query.get("order", [""])[0]
    permitted_order = None
    if order:
        name = _name(order)
        rows = (_order_detail(conn, shop, customer_id, name)
                if name and _CUSTOMER_ID.fullmatch(customer_id) else [])
        body = f'<a class="order-back" rel="noreferrer" href="{_href(route, lang)}">{back}</a>'
        if rows:
            title = f"{label} #{escape(name)}"
            permitted_order = _token(name)
            body += f'<h1>{title}</h1><div class="results">{customer_ui.render_parcels(conn, shop, rows, lang, settings)}</div>'
        else:
            body += f'<h1>{title}</h1><p class="panel notice account-notice" role="status">{unavailable}</p>'
    else:
        rows = _recent_orders(conn, shop, customer_id) if _CUSTOMER_ID.fullmatch(customer_id) else []
        links = [
            f'<li><a rel="noreferrer" href="{_href(route, lang, _token(row["name"]))}">{label} #{escape(row["name"])}</a></li>'
            for row in rows
        ]
        body = f"<h1>{title}</h1>"
        if links:
            body += f'<ul class="panel order-list" role="list">{"".join(links)}</ul>'
        else:
            body += f'<p class="panel notice account-notice" role="status">{empty}</p>'
    nav = " ".join(
        f'<a rel="noreferrer" href="{_href(route, language, permitted_order)}" lang="{language}"'
        + (' aria-current="page"' if lang == language else "")
        + f'>{LANGUAGES[language]}</a>' for language in editor_languages(lang, languages)
    )
    # Shopify renders this fragment as Liquid even for a single-language store.
    content = (f'<header class="site-header"><div class="wrap"><strong class="brand">{brand}</strong>'
               f'<nav>{nav}</nav></div></header><div class="wrap tracking-page">{body}</div>').replace("{", "&#123;")
    css = theme_css(settings.get("theme") or settings.get("typography"))
    colors = accent_style(settings.get("accent"), settings.get("progress_color"), settings.get("border_radius"))
    return (f'<style>{css}@scope (#tracking-portal){{{CSS}}}</style>'
            f'<div id="tracking-portal" lang="{lang}" style="{colors}">{content}</div>')
