"""Private operator app and a separately exported, host-bound customer app."""

import argparse
from contextlib import closing, contextmanager
from hashlib import sha256
import hmac
import ipaddress
import os
from pathlib import Path
import secrets
import re
import sqlite3
import sys
import threading
import time
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit
from wsgiref.simple_server import make_server, WSGIRequestHandler

from ownmile.tracking.db import DEFAULT_DB, connect, set_busy_timeout
from ownmile.shopify_integration.shop_registry import load
from ownmile.tracking.i18n import editor_languages, select_language
from ownmile.storefront.translations import ERRORS
from ownmile.storefront.proxy_auth import MissingProxySecret, verify
from ownmile.storefront import customer_ui
from ownmile.operations import operator_ui, operator_auth
from ownmile.operations import tracking_analytics
from ownmile.operations import tracking_settings

DATABASE = Path(os.environ.get("TRACKING_DB", DEFAULT_DB))
# Extra exact Host values allowed for the operator UI, e.g. a VPN-only name.
# Keep the listener on loopback; only a trusted private proxy may forward to it.
OPERATOR_HOSTS = frozenset(h.strip().lower() for h in os.environ.get("TRACKER_OPERATOR_HOSTS", "").split(",") if h.strip())
STORES, LOCALES, HOSTS, STORE_LANGUAGES = load(include_languages=True)
FORM_TOKEN = os.environ.get("TRACKER_OPERATOR_CSRF_SECRET") or secrets.token_urlsafe(32)
HTML = "text/html; charset=utf-8"


_DB_LOCAL = threading.local()


def _db_file_sig(path):
    try:
        st = os.stat(path)
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


@contextmanager
def _pooled_conn(path, *, timeout=5):
    """Reuse one warm SQLite connection per worker thread.

    It is reopened when the file or process changes, and every hour so it reads fresh query statistics.
    """
    resolved = os.fspath(path)
    pid = os.getpid()
    sig = _db_file_sig(resolved)
    cached = getattr(_DB_LOCAL, "conn_entry", None)
    if cached is not None:
        c_path, c_pid, c_sig, conn, opened, busy_timeout = cached
        if (c_path != resolved or c_pid != pid or (sig is not None and c_sig != sig)
                or time.monotonic() - opened > 3600):
            try:
                conn.close()
            except Exception:
                pass
            _DB_LOCAL.conn_entry = None
            cached = None
    if cached is None:
        conn = connect(resolved, timeout=timeout)
        _DB_LOCAL.conn_entry = (resolved, pid, _db_file_sig(resolved), conn, time.monotonic(), timeout)
    try:
        if cached is not None and busy_timeout != timeout:
            set_busy_timeout(conn, timeout)
            _DB_LOCAL.conn_entry = (resolved, pid, c_sig, conn, opened, timeout)
        try:
            yield conn
        finally:
            if conn.in_transaction:
                conn.rollback()
    except sqlite3.Error:
        _DB_LOCAL.conn_entry = None
        try:
            conn.close()
        except sqlite3.Error:
            pass
        raise


def form(env, limit, *, proxy=False):
    length = env.get("CONTENT_LENGTH", "")
    if proxy and length == "" and env.get("wsgi.input_terminated") is True:
        # Only the WSGI server can attest that it decoded and delimited the body.
        raw = env["wsgi.input"].read(limit + 1)
        if not raw or len(raw) > limit:
            raise ValueError("Invalid request size")
    else:
        if not length.isascii() or not length.isdecimal() or len(length) > 6 or int(length) > limit:
            raise ValueError("Invalid request size")
        expected = int(length)
        raw = env["wsgi.input"].read(expected)
        if len(raw) != expected:
            raise ValueError("Incomplete request body")
    return parse_qs(
        raw.decode("utf-8"),
        keep_blank_values=True,
        max_num_fields=80,
    )


# App proxy limits apply per store and verified identity. Unidentified guests share one bucket.
PROXY_LOOKUPS_PER_MINUTE = int(os.environ.get("PROXY_LOOKUPS_PER_MINUTE", "600"))
PROXY_MISSES_PER_MINUTE = int(os.environ.get("PROXY_MISSES_PER_MINUTE", "60"))
DIRECT_LOOKUPS_PER_MINUTE = 15


def _proxy_budget(query, env):
    """Use only the verified query and private WSGI metadata, never a request header or form field."""
    customer = query.get("logged_in_customer_id", [""])[0]
    if re.fullmatch(r"[1-9][0-9]{0,19}", customer):
        return "proxy:customer:" + customer
    # Optional gateway assertion. Ordinary Shopify requests do not have this WSGI key.
    if "tracker.proxy_client_ip" not in env:
        return "proxy"
    return "proxy:guest:" + str(_address_budget(env["tracker.proxy_client_ip"]))


def _address_budget(peer):
    address = ipaddress.ip_address(peer)
    if address.version == 6:
        return address.ipv4_mapped or ipaddress.ip_network((address, 64), strict=False).network_address
    return address


def _rate_key(bucket, shop, client):
    return sha256(f"{bucket}|{shop}|{client}".encode()).hexdigest()


def _spend(conn, bucket, shop, client, limit):
    """Count one attempt in the caller's short write transaction."""
    if limit <= 0:
        return False
    return conn.execute(
        """INSERT INTO lookup_rate VALUES(?,?,1) ON CONFLICT(bucket,client)
        DO UPDATE SET hits=hits+1 WHERE hits<?""", (bucket, _rate_key(bucket, shop, client), limit)).rowcount == 1


def _release_miss(conn, shop, proxy_client, bucket):
    # A match releases only its own minute's reservation, even across a minute boundary.
    with conn:
        conn.execute("UPDATE lookup_rate SET hits=hits-1 WHERE bucket=? AND client=? AND hits>0",
                     (bucket, _rate_key(bucket, shop, proxy_client + "-miss")))


def allowed_lookup(conn, env, shop, *, proxied=False, proxy_client="proxy", bucket=None):
    if bucket is None:
        bucket = int(time.time() // 60)
    if not proxied:
        # The WSGI server supplies the peer. Never use a customer-supplied forwarding header.
        try:
            address = _address_budget(env["REMOTE_ADDR"])
        except (ValueError, KeyError):
            return False
    with conn:
        # Bound cleanup per write, including the first request after a busy minute.
        conn.execute("""DELETE FROM lookup_rate WHERE rowid IN (
            SELECT rowid FROM lookup_rate WHERE bucket < ? LIMIT 100
        )""", (bucket - 1,))
        if not proxied:
            return _spend(conn, bucket, shop, address, DIRECT_LOOKUPS_PER_MINUTE)
        # Reserve both counters atomically. Never hold the write lock while reading or rendering an order.
        return _spend(conn, bucket, shop, proxy_client, PROXY_LOOKUPS_PER_MINUTE) and _spend(
            conn, bucket, shop, proxy_client + "-miss", PROXY_MISSES_PER_MINUTE)


def csv_download(code, query):
    with closing(connect(DATABASE, timeout=3)) as conn:
        for record in operator_ui.export_chunks(conn, STORES, code, query):
            yield record.encode("utf-8")


def settings_preview(source, shop, brand, code, lang, args, tracking_ref, method, *, preview_all=False, theme_override=None):
    """Render the selected store settings against an isolated, fictional shipment."""
    settings = tracking_settings.get(source, shop)
    if preview_all:
        settings = settings | dict.fromkeys((*tracking_settings.OPT_IN_FEATURES, "show_upsell"), True)
    if method == "GET" and tracking_ref is None:
        args = ["#1001", "demo@example.test"]
    route = f"/settings/{code}/preview?lang={lang}"
    if preview_all:
        route += "&preview_features=all"
    if theme_override:
        from ownmile.storefront import themes
        if theme_override in themes.list_themes():
            settings = settings | {"typography": theme_override, "theme": theme_override}
            route += "&theme=" + theme_override
    return customer_ui.render_preview(settings, shop, brand, code, lang, *args,
                                      base_path=route, tracking_ref=tracking_ref)


def dispatch(env, public):
    path = env["PATH_INFO"].strip("/")
    authority = env.get("HTTP_HOST", "").lower()
    host = authority.split(":", 1)[0]
    proxy_prefix = None
    proxy_views = {"proxy": "lookup", "proxy/estimate": "estimate", "proxy/account": "account"}
    if public and path in proxy_views:
        view = proxy_views[path]
        verified = verify(env.get("QUERY_STRING", ""), STORES, account=view == "account",
                          localized=STORE_LANGUAGES, secrets=env.get("tracker.proxy_secrets"))
        if not verified:
            return "401 Unauthorized", HTML, "Invalid storefront request.", []
        code, proxy_prefix = verified
        path = code
    elif public:
        if authority not in HOSTS and not (
            authority == host + ":443" and host in HOSTS
        ):
            return "403 Forbidden", HTML, "Unknown store.", []
        code = HOSTS[host]
        if path not in ("", code, "estimate", code + "/estimate"):
            return "404 Not Found", HTML, "Page not found.", []
        view = "estimate" if path in ("estimate", code + "/estimate") else "lookup"
        path = code
    elif authority not in ("localhost", "127.0.0.1") and authority not in OPERATOR_HOSTS and not (
        host in ("localhost", "127.0.0.1")
        and authority[len(host) + 1 :].isascii()
        and authority[len(host) + 1 :].isdecimal()
    ):
        return "403 Forbidden", HTML, "Local operator access only.", []
    if not proxy_prefix and env.get("HTTP_ORIGIN"):
        origin = urlsplit(env["HTTP_ORIGIN"])
        if origin.netloc.lower() != authority or origin.scheme not in ("http", "https"):
            return "403 Forbidden", HTML, "Origin mismatch.", []
    raw_query = env.get("QUERY_STRING", "")
    if len(raw_query) > 8192:
        return "414 URI Too Long", HTML, "Query is too long.", []
    query = parse_qs(raw_query, max_num_fields=50, keep_blank_values=public)
    if public:
        return _customer_page(env, path, query, view, public=True, proxy_prefix=proxy_prefix)

    parts = path.split("/")
    if len(parts) == 2 and parts[1] == "estimate" and parts[0] in STORES:
        return _customer_page(env, parts[0], query, "estimate")
    if len(parts) == 3 and parts[0] == "settings" and parts[1] in STORES and parts[2] == "preview":
        return _customer_page(env, parts[1], query, "preview")
    if path in STORES:
        return _customer_page(env, path, query, "lookup")
    if len(parts) == 2 and parts[0] == "themes" and parts[1].endswith(".css"):
        return _theme_download(env, parts[1].removesuffix(".css"))
    return _operator_page(env, path, query)


def _theme_download(env, slug):
    """Operator-only: download any installed theme as a shareable single CSS file."""
    if env["REQUEST_METHOD"] not in ("GET", "HEAD"):
        return _method_not_allowed("GET, HEAD")
    from ownmile.storefront import themes as _themes
    try:
        filename, css = _themes.export_theme(slug)
    except KeyError:
        return "404 Not Found", HTML, "Unknown theme.", []
    return "200 OK", "text/css; charset=utf-8", css, [
        ("Content-Disposition", f'attachment; filename="{filename}"')]


def _editor_languages(code):
    return editor_languages(LOCALES[code], STORE_LANGUAGES.get(code))


def _language(code, fields):
    if code in STORE_LANGUAGES:
        return select_language(LOCALES[code], STORE_LANGUAGES[code], fields)
    lang = fields.get("lang", [LOCALES[code]])[0]
    return lang if lang in _editor_languages(code) else LOCALES[code]


def _method_not_allowed(allow):
    return "405 Method Not Allowed", HTML, "Method not allowed.", [("Allow", allow)]


def _customer_page(env, code, query, view, *, public=False, proxy_prefix=None):
    method = env["REQUEST_METHOD"]
    shop, brand = STORES[code]
    languages = STORE_LANGUAGES.get(code)
    if public:
        # Shopify signs the mount without its locale (/de/apps/x arrives as /apps/x) and sets Accept-Language to
        # the language of the storefront page, whatever the browser asked for.
        page_language = env.get("HTTP_ACCEPT_LANGUAGE", "") if proxy_prefix else ""
        lang = select_language(LOCALES[code], languages, query, proxy_prefix or "", page_language)
        if languages:
            env["tracker.language"] = lang
    else:
        lang = _language(code, query)
    methods = ("GET",) if view in ("account", "estimate") else ("GET", "POST")
    if method not in methods:
        return _method_not_allowed(", ".join(methods))
    if view == "account":
        identities = query.get("logged_in_customer_id", [])
        if len(identities) != 1 or not re.fullmatch(
            r"[1-9][0-9]{0,19}", identities[0]
        ):
            return (
                "401 Unauthorized",
                HTML,
                "Sign in to your store account to see your orders.",
                [],
            )
        from ownmile.storefront.customer_accounts import render as account_page

        with _pooled_conn(DATABASE, timeout=5) as conn:
            mime = "application/liquid; charset=utf-8" if proxy_prefix else HTML
            return (
                "200 OK",
                mime,
                account_page(
                    conn,
                    shop,
                    brand,
                    code,
                    lang,
                    identities[0],
                    proxy_prefix,
                    query,
                    languages=languages,
                ),
                [],
            )
    if view == "estimate":
        with _pooled_conn(DATABASE, timeout=5) as conn:
            settings = tracking_settings.get(conn, shop)
            fallback_days = (tracking_analytics.store_delivery_window(conn, shop)
                             if settings.get("show_dynamic_edd") and not settings.get("order_eta_days")
                             else None)
            mime = "application/liquid; charset=utf-8" if proxy_prefix else HTML
            return (
                "200 OK",
                mime,
                customer_ui.render_estimate(settings, brand, lang, fallback_days=fallback_days, themed=bool(proxy_prefix),
                                            localized=bool(languages)),
                [],
            )
    try:
        fields = form(env, 4096, proxy=bool(proxy_prefix)) if method == "POST" else {}
    except (TimeoutError, BlockingIOError):
        return "408 Request Timeout", HTML, "Request timed out.", []
    if public and any(len(fields.get(key, ())) > 1 for key in ("ref", "email", "mode", "view", "parcel", "rating")):
        return "400 Bad Request", HTML, "Invalid lookup.", []
    args = []
    tracking_ref = None
    feedback_submit = None
    if method == "POST" and fields.get("mode") == ["feedback"]:
        rating_raw = fields.get("rating", [""])[0].strip()
        parcel_key = fields.get("parcel", [""])[0].strip()
        if rating_raw in ("1", "5") and len(parcel_key) == 64:
            feedback_submit = (parcel_key, int(rating_raw))
        if fields.get("view") == ["tracking"]:
            tracking_ref = fields.get("ref", [""])[0].strip()
        else:
            args = [fields.get(key, [""])[0].strip() for key in ("ref", "email")]
    elif method == "POST" and fields.get("mode") == ["tracking"]:
        tracking_ref = fields.get("ref", [""])[0].strip()
    elif method == "POST":
        args = [fields.get(key, [""])[0].strip() for key in ("ref", "email")]
    elif "nums" in query:
        if len(query["nums"]) != 1:
            return "400 Bad Request", HTML, "Invalid tracking link.", []
        tracking_ref = query["nums"][0].strip()
    if (args and (len(args[0]) > 150 or len(args[1]) > 320)
            or tracking_ref is not None and len(tracking_ref) > 150):
        return "400 Bad Request", HTML, "Invalid lookup.", []
    with _pooled_conn(DATABASE, timeout=5) as conn:
        settings = tracking_settings.get(conn, shop) if view != "preview" else None
        if public and tracking_ref is not None and not settings.get("show_tracking_lookup", True):
            # A disabled form cannot query orders or consume a lookup budget.
            tracking_ref = feedback_submit = None
        proxy_client = _proxy_budget(query, env) if proxy_prefix else None
        bucket = int(time.time() // 60)
        if public and (args or tracking_ref is not None) and not allowed_lookup(
            conn, env, shop, proxied=bool(proxy_prefix), proxy_client=proxy_client, bucket=bucket
        ):
            return (
                "429 Too Many Requests",
                HTML,
                "Please try again in a minute.",
                [("Retry-After", "60")],
            )
        if view == "preview":
            preview_all = query.get("preview_features") == ["all"]
            theme_override = query.get("theme", [""])[0].strip() or None
            return "200 OK", HTML, settings_preview(conn, shop, brand, code, lang, args, tracking_ref, method,
                                                    preview_all=preview_all, theme_override=theme_override), []
        route = proxy_prefix
        if languages:
            route = f"/{code}?lang={lang}"
            if proxy_prefix:
                # Relative, so forms stay on the localized address the visitor is on. Only repeat a language the
                # link asked for: otherwise it would outlive a change in the store's own language menu.
                route = f"?lang={lang}" if "lang" in query else "?"
        body = customer_ui.render(
            conn, shop, brand, code, lang, *args, base_path=route, tracking_ref=tracking_ref,
            themed=bool(proxy_prefix), localized=bool(languages), settings=settings, vote=feedback_submit,
            focus_results=method == "POST",
            on_match=(lambda: _release_miss(conn, shop, proxy_client, bucket)) if proxy_prefix else None,
        )
    mime = "application/liquid; charset=utf-8" if proxy_prefix else HTML
    return "200 OK", mime, body, []


def _operator_page(env, path, query):
    method = env["REQUEST_METHOD"]
    parts = path.split("/")
    if method == "GET" and (
        not path
        or len(parts) == 2
        and parts[0] in ("shipments", "detail", "export", "settings", "analytics", "system")
    ):
        code = parts[-1].removesuffix(".pdf")
        if path and (
            code not in STORES or (code != parts[-1] and parts[0] != "analytics")
        ):
            return "404 Not Found", HTML, "Unknown store.", []
        if parts[0] == "export":
            return (
                "200 OK",
                "text/csv; charset=utf-8",
                csv_download(code, query),
                [
                    (
                        "Content-Disposition",
                        f'attachment; filename="shipments-{code}.csv"',
                    )
                ],
            )
        with _pooled_conn(DATABASE, timeout=5) as conn:
            if parts[0] == "system":
                from ownmile.operations.system_status import render
                return "200 OK", HTML, render(conn, STORES, code), []
            if parts[0] == "analytics":
                if parts[-1].endswith(".pdf"):
                    try:
                        report = tracking_analytics.render_pdf(
                            conn, STORES, code, query
                        )
                    except tracking_analytics.PDFUnavailable:
                        return (
                            "503 Service Unavailable",
                            HTML,
                            f'<a href="/analytics/{code}">Open printable report</a>',
                            [],
                        )
                    return (
                        "200 OK",
                        "application/pdf",
                        report,
                        [
                            (
                                "Content-Disposition",
                                f'attachment; filename="analytics-{code}.pdf"',
                            )
                        ],
                    )
                return (
                    "200 OK",
                    HTML,
                    tracking_analytics.render(conn, STORES, code, query),
                    [],
                )
            if parts[0] == "settings":
                lang = _language(code, query)
                return (
                    "200 OK",
                    HTML,
                    tracking_settings.render(conn, STORES, code, lang, FORM_TOKEN, languages=_editor_languages(code)),
                    [],
                )
            mime, body = operator_ui.render(
                conn, STORES, path, query, locale=LOCALES.get(code)
            )
            return "200 OK", mime, body, []
    if (
        len(parts) == 2
        and parts[0] == "settings"
        and parts[1] in STORES
        and method == "POST"
    ):
        fields = form(env, 65536)
        if not hmac.compare_digest(
            fields.get("csrf", [""])[0].encode(), FORM_TOKEN.encode()
        ):
            return "403 Forbidden", HTML, "Reopen the settings form.", []
        code = parts[1]
        lang = _language(code, fields)
        with _pooled_conn(DATABASE, timeout=30) as conn:
            error_msg = None
            try:
                conn.execute("BEGIN IMMEDIATE")
                if fields.get("lang", [lang]) != [lang]:
                    raise ValueError("Choose an enabled language for this store.")
                tracking_settings.save(conn, STORES[code][0], fields)
                conn.commit()
            except ValueError as error:
                conn.rollback()
                error_msg = str(error)
            if error_msg is not None:
                return (
                    "400 Bad Request",
                    HTML,
                    tracking_settings.render(
                        conn, STORES, code, lang, FORM_TOKEN, error_msg, languages=_editor_languages(code)
                    ),
                    [],
                )
        return (
            "303 See Other",
            HTML,
            "Saved.",
            [
                (
                    "Location",
                    f"/settings/{code}?lang={lang}",
                )
            ],
        )
    return "404 Not Found", HTML, "Page not found.", []


def respond(env, start, public):
    try:
        status, mime, body, extra = dispatch(env, public)
    except MissingProxySecret:
        status, mime, body, extra = "500 Internal Server Error", HTML, "Storefront unavailable.", []
    except sqlite3.Error as error:
        reason = getattr(error, "sqlite_errorname", type(error).__name__)
        print(f"database error: {reason}", file=sys.stderr, flush=True)
        status, mime, body, extra = (
            "503 Service Unavailable",
            HTML,
            "Tracking is temporarily unavailable.",
            [("Retry-After", "5")],
        )
    except (ValueError, UnicodeError):
        status, mime, body, extra = "400 Bad Request", HTML, "Invalid request.", []
    # Only use a locale after resolving a trusted host or verifying the app proxy.
    if public and "tracker.language" in env and status.startswith(("4", "5")):
        key = {"401": "signin", "429": "rate", "503": "unavailable"}.get(status[:3], "invalid")
        body = ERRORS[env["tracker.language"]][key]
    standalone = status == "200 OK" and mime == HTML
    streamed = not isinstance(body, (str, bytes))
    payload = body.encode() if isinstance(body, str) else body
    length = [] if streamed else [("Content-Length", str(len(payload)))]
    start(
        status,
        [
            ("Content-Type", mime),
            ("Cache-Control", "no-store"),
            # Keep Origin on standalone forms. Do not send signed proxy URLs as referrers.
            ("Referrer-Policy", "same-origin" if not public or standalone else "no-referrer"),
            ("X-Content-Type-Options", "nosniff"),
            ("X-Frame-Options", "DENY"),
            (
                "Content-Security-Policy",
                "default-src 'none'; img-src data: https://cdn.shopify.com; font-src data:; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
            ),
        ]
        + length
        + extra,
    )
    return payload if streamed else [payload]


def application(env, start):
    denial = operator_auth.guard(env, start)
    if denial is not None:
        return denial
    return respond(env, start, False)


def customer_application(env, start):
    return respond(env, start, True)


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *args):
        pass


def main(argv=None):
    """Loopback development server. Use a WSGI server for customer traffic."""
    global DATABASE
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--db", type=Path, default=DATABASE)
    parser.add_argument("--port", type=int, default=18371)
    parser.add_argument("--demo", action="store_true",
                        help="Use a temporary database with fictional orders and skip the operator login")
    args = parser.parse_args(argv)
    os.umask(0o077)
    with TemporaryDirectory() as scratch:
        DATABASE = Path(scratch) / "demo.sqlite3" if args.demo else args.db
        DATABASE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if args.demo:
            from ownmile.demo import seed
            with closing(connect(DATABASE)) as conn:
                seed(conn, next(iter(STORES.values()))[0])

        def handler(env, start):
            return respond(env, start, False) if args.demo else application(env, start)

        with make_server("127.0.0.1", args.port, handler, handler_class=QuietHandler) as server:
            print(f"Dashboard  http://127.0.0.1:{args.port}/")
            if args.demo:
                print(f"Customer   http://127.0.0.1:{args.port}/{next(iter(STORES))}   order #1001, demo@example.test")
            print("Press Ctrl+C to stop.", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
