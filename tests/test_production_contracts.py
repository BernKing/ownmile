"""Offline integration checks for the storefront and its workers."""
from __future__ import annotations

from contextlib import closing
from base64 import b64encode
from datetime import datetime, UTC
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from ownmile import app as tracker_app
from ownmile.demo import seed
from ownmile.operations import alerts, notifications, operator_ui, retention, tracking_settings
from ownmile.providers import http_pool, last_mile_17track as lm17
from ownmile.providers import lastscanned as ls_worker
from ownmile.shopify_integration import payment_sync, shop_registry, upsell_catalog
from ownmile.shopify_integration import shopify_sync as ssync
from ownmile.shopify_integration import shopify_writeback as wb
from ownmile.storefront import customer_ui, feedback, themes as theme_mod, upsell
from ownmile.storefront.styles import theme_css
from ownmile.operations import support_view
from ownmile.tracking import db as tdb
from ownmile.tracking.filters import public_milestones, public_status, safe_status_label
from ownmile.tracking.i18n import LANGUAGES
from ownmile.tracking.last_mile import confirmed_handoff
from ownmile.tracking.shipment_history import reconcile_snapshot


SHOP_A = "shop-a.myshopify.com"
SHOP_B = "shop-b.myshopify.com"
SECRET_A = "contract-secret-a"
STORES_FIXTURE = {"pt": (SHOP_A, "Shop A"), "es": (SHOP_B, "Shop B")}
LOCALES_FIXTURE = {"pt": "pt", "es": "es"}
TRACKING_URL_A = "https://shop-a.example/apps/tracking"


def _signed_proxy_env(shop, secret, *, path="/proxy", extra=None, method="GET", body=b""):
    q = {
        "shop": shop,
        "path_prefix": "/apps/tracking",
        "timestamp": str(int(time.time())),
        "logged_in_customer_id": "",
    }
    if extra:
        q.update(extra)
    msg = "".join(sorted(f"{k}={v}" for k, v in q.items()))
    q["signature"] = hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()
    env = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": urlencode(q),
        "HTTP_HOST": "tracking.example.test",
        "REMOTE_ADDR": "127.0.0.1",
        "wsgi.input": io.BytesIO(body),
        "CONTENT_LENGTH": str(len(body)),
    }
    if body:
        env["CONTENT_TYPE"] = "application/x-www-form-urlencoded"
    return env


def _wsgi(application, env):
    box = []
    chunks = list(application(env, lambda status, headers: box.append((status, dict(headers)))))
    return box[0][0], box[0][1], b"".join(chunks).decode("utf-8", errors="replace")


class ProductionContracts(unittest.TestCase):
    def test_security_and_proxy_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "tracker.sqlite3"
            stores_file = Path(tmp) / "stores.json"
            stores_file.write_text(json.dumps([
                {"code": "pt", "shop": SHOP_A, "brand": "Shop A", "lang": "pt",
                 "tracking_url": TRACKING_URL_A, "defaults": {"support_url": "https://shop-a.example/pages/contact"}},
                {"code": "es", "shop": SHOP_B, "brand": "Shop B", "lang": "es",
                 "tracking_url": "https://shop-b.example/apps/tracking"},
            ]))
            with closing(tdb.connect(db_path)) as conn, conn:
                tdb.replace_order(conn, SHOP_A, "o1", "#1001", "buyer@example.test", [
                    {"number": "TRK-A,TRK-B", "carrier": "4PX", "status": "in_transit",
                     "events": [{"time": "2026-12-10T10:00:00Z", "status": "in_transit", "text": "In transit"}],
                     "products": [{"title": "Necklace {{ 1+1 }}", "quantity": 1,
                                   "product_url": "https://shop-a.example/products/necklace"}]},
                ], created_at="2026-12-09")
                tdb.replace_order(conn, SHOP_B, "o2", "#2002", "other@example.test", [
                    {"number": "TRK-ES", "carrier": "CTT", "status": "in_transit", "events": []},
                ])
            with patch.object(tracker_app, "DATABASE", db_path), \
                 patch.object(tracker_app, "STORES", STORES_FIXTURE), \
                 patch.object(tracker_app, "LOCALES", LOCALES_FIXTURE), \
                 patch.object(tracker_app, "PROXY_LOOKUPS_PER_MINUTE", 2), \
                 patch.dict(os.environ, {"SHOPIFY_PROXY_SECRET_PT": SECRET_A, "TRACKER_STORES_FILE": str(stores_file)}):
                # Valid signed proxy renders liquid & escapes Liquid {{ in catalog text
                st, hdrs, body = _wsgi(tracker_app.customer_application,
                                       _signed_proxy_env(SHOP_A, SECRET_A, extra={"nums": "TRK-B"}))
                self.assertTrue(st.startswith("200"), st)
                self.assertIn("application/liquid", hdrs["Content-Type"])
                self.assertNotIn("{{", body)
                self.assertNotIn("TRK-ES", body)
                # Smart input rescue + opt-in feature isolation
                with closing(tdb.connect(db_path)) as c2:
                    self.assertEqual(len(customer_ui._lookup_tracking(c2, SHOP_A,
                                         f"{TRACKING_URL_A}?nums=trk-b")), 1)
                    with c2:
                        tdb.replace_order(c2, SHOP_A, "o3", "#3003", "prep@example.test", [], created_at="2026-12-15")
                    self.assertEqual(len(customer_ui._lookup(c2, SHOP_A, "# 1001 ", " buyer@example.test ")), 1)
                    # ALL new Pro storefront features MUST be OFF by default!
                    for st_shop, _ in STORES_FIXTURE.values():
                        st_cfg = tracking_settings.get(c2, st_shop)
                        for flag in tracking_settings.OPT_IN_FEATURES:
                            self.assertFalse(st_cfg.get(flag), f"{flag} must default OFF for {st_shop}")
                    default_prep = customer_ui.render(c2, SHOP_A, "Shop A", "pt", "pt", "#3003", "prep@example.test", themed=True)
                    self.assertNotIn('class="steps"', default_prep)
                    self.assertNotIn('class="route-visual"', default_prep)
                    self.assertNotIn('class="freshness"', default_prep)
                    # When opted-in per store, Pro features work cleanly with zero JS and zero origin leaks
                    with c2:
                        c2.execute("INSERT OR REPLACE INTO shop_settings VALUES (?, ?)",
                                   (SHOP_A, json.dumps(dict.fromkeys(tracking_settings.OPT_IN_FEATURES, True))))
                    prep_html = customer_ui.render(c2, SHOP_A, "Shop A", "pt", "pt", "#3003", "prep@example.test", themed=True)
                    self.assertIn('class="steps"', prep_html)
                    self.assertIn("15 dez.", prep_html)
                    with c2:
                        tdb.replace_order(c2, SHOP_A, "o4", "#4004", "p@example.test",
                                          [{"number": "PKP001", "carrier": "CTT", "status": "available_for_pickup",
                                            "events": [{"time": "2026-12-15T10:00:00Z", "status": "available_for_pickup"}]}],
                                          created_at="2026-12-10")
                        tdb.replace_order(c2, SHOP_A, "o5", "#5005", "d@example.test",
                                          [{"number": "DLV001", "carrier": "4PX", "status": "delivered",
                                            "events": [{"time": "2026-12-15T10:00:00Z", "status": "delivered"}]}],
                                          created_at=datetime.now(UTC).date().isoformat())
                        c2.execute("INSERT INTO notification_tracking_evidence VALUES (?,?,?,?,?,?)",
                                   (SHOP_A, "o5", "DLV001", "lastscanned", "delivered", int(time.time())))
                    pkp_html = customer_ui.render(c2, SHOP_A, "Shop A", "pt", "pt", "#4004", "p@example.test", themed=True)
                    self.assertIn('class="route-visual"', pkp_html)
                    self.assertIn('<figcaption>4 / 5 · Para levantar</figcaption>', pkp_html)
                    self.assertIn('aria-label="Mapa visual do percurso da encomenda · 4 / 5 · Para levantar"', pkp_html)
                    self.assertIn('class="action-cta"', pkp_html)
                    dlv_html = customer_ui.render(c2, SHOP_A, "Shop A", "pt", "pt", "#5005", "d@example.test", themed=True)
                    self.assertIn('class="feedback-bar"', dlv_html)
                    self.assertFalse(feedback.record(c2, SHOP_A, "PKP001", 5))
                    self.assertTrue(feedback.record(c2, SHOP_A, "DLV001", 5))
                    self.assertEqual(feedback.summary(c2, SHOP_A)["rate"], 1.0)
                    # Proactive alerts + SSRF protection + PayPal/Stripe carrier sync
                    found_alerts = alerts.detect_anomalies(c2, SHOP_A, now=int(datetime(2026, 12, 16, tzinfo=UTC).timestamp()))
                    self.assertTrue(any(a["alert_type"] == "pickup_pending" and a["number"] == "PKP001" for a in found_alerts))
                    for bad_hook in ("http://example.com/hook", "https://127.0.0.1/hook", "https://localhost/hook", "https://169.254.169.254/latest"):
                        with self.assertRaises(ValueError):
                            alerts._safe_webhook_url(bad_hook)
                    pay_recs = payment_sync.pending_records(c2, SHOP_A, gateway="paypal")
                    self.assertTrue(any(r["tracking_number"] == "DLV001" and r["carrier_code"] == "FOUR_PX_EXPRESS" and r["status"] == "DELIVERED" for r in pay_recs))
                    self.assertEqual(payment_sync.mark_synced(c2, pay_recs), len(pay_recs))
                    self.assertEqual(payment_sync.pending_records(c2, SHOP_A, gateway="paypal"), [])
                    # Operator pickup queue + customer link
                    pkp_page = operator_ui.render(c2, STORES_FIXTURE, "shipments/pt", {"queue": ["pickup"]})[1]
                    self.assertIn("PKP001", pkp_page)
                    detail_page = operator_ui.render(c2, STORES_FIXTURE, "detail/pt", {"number": ["PKP001"]})[1]
                    self.assertIn(f"{TRACKING_URL_A}?nums=PKP001", detail_page)
                    with c2:
                        c2.execute("DELETE FROM shop_settings WHERE shop=?", (SHOP_A,))
                # /proxy/estimate returns application/liquid when proxied
                st_est, hdrs_est, _ = _wsgi(tracker_app.customer_application,
                                            _signed_proxy_env(SHOP_A, SECRET_A, path="/proxy/estimate"))
                self.assertTrue(st_est.startswith("200") and "application/liquid" in hdrs_est["Content-Type"])
                # Tampered signature rejected
                bad = _signed_proxy_env(SHOP_A, "wrong-secret")
                self.assertTrue(_wsgi(tracker_app.customer_application, bad)[0].startswith("401"))
                # Public app never exposes private operator routes
                for priv in ("/", "/shipments/pt", "/settings/pt", "/export/pt", "/analytics/pt"):
                    env = {"REQUEST_METHOD": "GET", "PATH_INFO": priv, "QUERY_STRING": "",
                           "HTTP_HOST": "unknown.example.test", "REMOTE_ADDR": "127.0.0.1",
                           "wsgi.input": io.BytesIO(), "CONTENT_LENGTH": "0"}
                    self.assertIn(_wsgi(tracker_app.customer_application, env)[0][:3], ("403", "404"))
                # Rate limit triggers 429 on 3rd proxied lookup in same minute
                self.assertTrue(_wsgi(tracker_app.customer_application,
                                      _signed_proxy_env(SHOP_A, SECRET_A, extra={"nums": "TRK-A"}))[0].startswith("200"))
                st429, hdr429, _ = _wsgi(tracker_app.customer_application,
                                         _signed_proxy_env(SHOP_A, SECRET_A, extra={"nums": "TRK-A"}))
                self.assertTrue(st429.startswith("429"))
                self.assertEqual(hdr429.get("Retry-After"), "60")
                # Operator POST requires CSRF and blocks javascript: URLs
                post_bad = urlencode({"section": "brand", "accent": "#225346",
                                      "support_url": "javascript:alert(1)"}).encode()
                op_env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/settings/pt", "QUERY_STRING": "",
                          "HTTP_HOST": "127.0.0.1:18371", "REMOTE_ADDR": "127.0.0.1",
                          "wsgi.input": io.BytesIO(post_bad), "CONTENT_LENGTH": str(len(post_bad))}
                password = "x" * 40
                with patch.dict(os.environ, TRACKER_OPERATOR_PASSWORD=""):
                    self.assertTrue(_wsgi(tracker_app.application, op_env)[0].startswith("503"))
                os.environ["TRACKER_OPERATOR_PASSWORD"] = password  # restored by the outer patch
                self.assertTrue(_wsgi(tracker_app.application, op_env)[0].startswith("401"))
                op_env["HTTP_AUTHORIZATION"] = "Basic " + b64encode(("admin:" + password).encode()).decode()
                self.assertTrue(_wsgi(tracker_app.application, op_env)[0].startswith("403"))
                post_js = urlencode({"csrf": tracker_app.FORM_TOKEN, "section": "brand",
                                     "accent": "#225346", "support_url": "javascript:alert(1)"}).encode()
                op_env["wsgi.input"], op_env["CONTENT_LENGTH"] = io.BytesIO(post_js), str(len(post_js))
                self.assertTrue(_wsgi(tracker_app.application, op_env)[0].startswith("400"))

    def test_signed_store_languages(self):
        languages = ["en", "fr", "it", "de", "es", "fi", "nl"]
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / "stores.json"
            registry.write_text(json.dumps([
                dict(shop=SHOP_A, code="a", brand="A", lang="en", languages=languages),
                dict(shop=SHOP_B, code="b", brand="B", lang="es"),
            ]))
            stores, defaults, _, allowed = shop_registry.load(registry, include_languages=True)
            path = Path(tmp) / "demo.sqlite3"
            with closing(tdb.connect(path)) as conn, conn:
                tdb.replace_order(conn, SHOP_A, "1", "#1", "demo@example.test",
                                  [dict(number="TRACK-A", status="delivered", events=[], carrier="")])
            with patch.multiple(tracker_app, DATABASE=path, STORES=stores, LOCALES=defaults, STORE_LANGUAGES=allowed), \
                 patch.dict(os.environ, TRACKER_STORES_FILE=str(registry), SHOPIFY_PROXY_SECRET_A=SECRET_A,
                            SHOPIFY_PROXY_SECRET_B="second"):
                for lang in languages:
                    extra = {"path_prefix": f"/{lang}/apps/tracking", "lang": lang}
                    env = _signed_proxy_env(SHOP_A, SECRET_A, extra=extra, method="POST",
                                            body=urlencode(dict(ref="#1", email="demo@example.test")).encode())
                    status, _, page = _wsgi(tracker_app.customer_application, env)
                    self.assertTrue(status.startswith("200"))
                    self.assertIn(f'action="?lang={lang}"', page)
                    self.assertIn(public_status("delivered", lang), page)
                    env = _signed_proxy_env(SHOP_A, SECRET_A)  # Shopify drops the locale from the signed mount.
                    env["HTTP_ACCEPT_LANGUAGE"] = f"{lang}-XX, {lang};q=0.67, pt;q=0.33"
                    body = _wsgi(tracker_app.customer_application, env)[2]
                    self.assertIn(f'<div id="tracking-portal" lang="{lang}"', body)
                    self.assertIn('action="?"', body)  # Follows the store's language menu after a lookup.
                for shop, secret, lang in ((SHOP_A, SECRET_A, "en"), (SHOP_B, "second", "es")):
                    env = _signed_proxy_env(shop, secret, extra={"lang": "pt", "nums": "TRACK-A"})
                    _, _, body = _wsgi(tracker_app.customer_application, env)
                    self.assertIn(customer_ui.COPY[lang]["title"], body)
                    if shop == SHOP_B:
                        self.assertIn(customer_ui.PAGE_COPY["es"]["tracking_miss"], body)

    def test_keyboard_lookup_focuses_the_answer_without_scripts(self):
        with closing(tdb.connect(":memory:")) as conn:
            seed(conn, SHOP_A)
            args = (conn, SHOP_A, "Shop A", "a", "en")
            self.assertNotIn("autofocus", customer_ui.render(*args, "#1001", "demo@example.test"))
            for email in ("wrong@example.test", "demo@example.test"):
                with self.subTest(email=email):
                    html = customer_ui.render(*args, "#1001", email, focus_results=True)
                    self.assertIn('id="tracking-results" role="region"', html)
                    self.assertIn('tabindex="-1" autofocus', html)
                    self.assertNotIn("<script", html)

    def test_new_store_lookup_across_themes_and_languages(self):
        with closing(tdb.connect(":memory:")) as conn, patch.dict(os.environ, {}, clear=True):
            seed(conn, SHOP_A)
            for theme in theme_mod.BUILTIN_META:
                settings = json.dumps(dict(typography=theme, show_tracking_lookup=False, results_first=True))
                conn.execute("INSERT OR REPLACE INTO shop_settings VALUES(?,?)", (SHOP_A, settings))
                for lang in LANGUAGES:
                    with self.subTest(theme=theme, lang=lang):
                        args = (conn, SHOP_A, "Shop A", "a", lang, "#1001")
                        page = customer_ui.render(*args, "demo@example.test", themed=True, localized=True)
                        self.assertIn(f'lang="{lang}"', page)
                        self.assertIn(theme_css(theme), page)
                        self.assertIn('value="#1001"', page)
                        self.assertIn("Stoneware mug", page)
                        self.assertIn("Linen tea towel", page)
                        self.assertIn(public_status("delivery_failed", lang), page)
                        self.assertLess(page.index('class="results"'), page.index('class="lookup-forms'))
                        miss = customer_ui.render(*args, "other@example.test", themed=True, localized=True)
                        self.assertIn(customer_ui.COPY[lang]["no_result"], miss)
                        self.assertNotIn("Stoneware mug", miss)
                        self.assertNotIn("Linen tea towel", miss)

    def test_pickup_stage_uses_its_own_label_and_date(self):
        events = [dict(status="available_for_pickup", time="2026-03-26T14:00:00Z"),
                  dict(status="out_for_delivery", time="2026-03-24T11:00:00Z")]
        for lang, copy in customer_ui.COPY.items():
            with self.subTest(lang=lang):
                def steps(state, history, lang=lang, copy=copy):
                    progress = customer_ui._progress(state, history, lang, copy, None)
                    self.assertEqual(progress.count('aria-current="step"'), 1)
                    return progress.split("</li>")[3]

                pickup = steps("available_for_pickup", events)
                self.assertIn('aria-current="step">' + copy["pickup_step"], pickup)
                self.assertNotIn(copy["completed"], pickup)
                self.assertIn(customer_ui._short_date("2026-03-26", lang), pickup)
                self.assertNotIn("step-date", steps("available_for_pickup", events[1:]))
                self.assertIn(copy["pickup_step"], steps("delivered", events))
                self.assertIn(copy["steps"][3], steps("out_for_delivery", events))
                self.assertIn(copy["steps"][3], steps("delivered", events[1:]))

    def test_origin_privacy_and_filters(self):
        events = [
            {"time": "2026-12-01T08:00:00+08:00", "status": "picked_up",
             "text": "Picked up in Shenzhen, China by 4PX YunExpress Cainiao"},
            {"time": "2026-12-02T09:00:00Z", "status": "in_transit", "text": "Necessita tradução."},
            {"time": "2026-12-03T10:00:00Z", "status": "delivery_attempted",
             "text": "Delivery attempted - recipient absent at Guangzhou hub https://evil.cn"},
            {"time": "not-a-date", "status": "delivered", "text": "Delivered"},
        ]
        with closing(tdb.connect(":memory:")) as conn:
            with conn:
                tdb.replace_order(conn, SHOP_A, "o1", "#101", "a@example.test",
                                  [{"number": "4PX999999", "carrier": "4PX", "status": "delivery_attempted",
                                    "events": events, "products": [
                                        {"title": "Gift mug", "quantity": 1, "product_url": "https://shop-a.example/products/mug"}]}])
            with patch.object(customer_ui, "get_settings", return_value={"results_first": True}):
                page = customer_ui.render(conn, SHOP_A, "Shop A", "en", "en", tracking_ref='"><i>{{x}}', themed=True)
            self.assertLess(page.index('role="status"'), page.index("<form"))
            self.assertIn('value="&quot;&gt;&lt;i&gt;&#123;&#123;x}}"', page)
            for lang in ("pt", "es", "pl", "cs", "en"):
                html = customer_ui.render(conn, SHOP_A, "Shop A", "pt", lang, "#101", "a@example.test", themed=True)
                body_only = html.split("</style>", 1)[-1].lower()
                for forbidden in ("shenzhen", "guangzhou", "china", "4px", "yunexpress", "cainiao",
                                  "+08:00", "necessita trad", "evil.cn"):
                    self.assertNotIn(forbidden, body_only)
            # A tracking number alone shows progress, not what was bought or in which order.
            html = customer_ui.render(conn, SHOP_A, "Shop A", "pt", "en", tracking_ref="4PX999999", themed=True)
            self.assertIn("tracking-results", html)
            for private in ("Gift mug", "#101", "a@example.test"):
                self.assertNotIn(private, html)
            self.assertIn("Gift mug", customer_ui.render(conn, SHOP_A, "Shop A", "pt", "en", "#101", "a@example.test"))
        self.assertEqual(len(public_milestones(events)), 2)
        self.assertFalse(safe_status_label("Sh\u200benzhen dispatch"))
        self.assertFalse(safe_status_label("4PX hub"))
        self.assertTrue(safe_status_label("Em trânsito para entrega"))

    def test_untranslated_ctt_placeholders_do_not_count_as_movement(self):
        label = [{"time": "2026-01-03", "status": "info_received", "text": "Label created"}]
        for text, expected in (("Necessita tradução.", "info_received"), ("necessita traducao", "info_received"),
                               ("Sorted at facility", "in_transit")):
            with self.subTest(text=text):
                stored = [{"time": "2026-01-01", "status": "in_transit"},
                          {"time": "2026-01-02", "status": "in_transit", "text": text}]
                status, _, _ = reconcile_snapshot("in_transit", stored, None, "info_received", label, None)
                self.assertEqual(status, expected)

    def test_writeback_keeps_distinct_instants_within_a_second(self):
        raw = json.dumps([
            {"time": "2026-01-01T10:00:00.500+01:00", "status": "delivered"},
            {"time": "2026-01-01T09:00:00.250Z", "status": "in_transit"},
        ])
        events = wb.event_changes({"id": "F1", "events": {"nodes": []}}, ("delivered", raw))
        self.assertEqual([(e["status"], ssync.parse_timestamp(e["happenedAt"]).microsecond) for e in events],
                         [("IN_TRANSIT", 250000), ("DELIVERED", 500000)])
        self.assertTrue(all(e["happenedAt"].startswith("2026-01-01T09:00:00.") for e in events))

    def test_shopify_writeback_safety(self):
        class FakeClient:
            def __init__(self, domain):
                self.domain = domain
            def request(self, query, variables):
                return {"shop": {"myshopifyDomain": self.domain}}
        with self.assertRaises(wb.SyncError):
            wb.check_shop(FakeClient(SHOP_B), SHOP_A)
        wb.check_shop(FakeClient(SHOP_A), SHOP_A)

        ful = {"id": "gid://shopify/Fulfillment/1", "status": "SUCCESS",
               "trackingInfo": [{"number": "AB123", "company": "CTT", "url": "https://carrier.example/AB123"}],
               "events": {"nodes": []}}
        change = wb.tracking_change(ful, TRACKING_URL_A)
        self.assertEqual(change["urls"], [f"{TRACKING_URL_A}?nums=AB123"])
        ful_done = dict(ful, trackingInfo=[{"number": "AB123", "company": "CTT", "url": f"{TRACKING_URL_A}?nums=AB123"}])
        self.assertIsNone(wb.tracking_change(ful_done, TRACKING_URL_A))

        class Orders:
            def request(self, query, variables):
                self.query = query
                return {"orders": {"pageInfo": {"hasNextPage": False}, "nodes": [
                    {"id": str(i), "updatedAt": "2026-01-01T00:00:00Z", "name": f"#{i}", "customerLocale": locale, "fulfillments": [dict(ful, id=str(i), service=None)]}
                    for i, locale in enumerate(("fr-BE", "en", "fi", None))]}}
        client, french = Orders(), "https://shop-a.example/fr/apps/tracking"
        with closing(tdb.connect(":memory:")) as conn:
            for localized, first in (({"fr": french}, french), (None, TRACKING_URL_A)):
                steps = list(wb.plan(conn, client, SHOP_A, 45, tracking_url=TRACKING_URL_A, localized=localized))
                self.assertEqual([info["urls"] for _, _, info in steps],
                                 [[f"{base}?nums=AB123"] for base in (first, *[TRACKING_URL_A] * 3)])
                self.assertEqual("customerLocale" in client.query, bool(localized))

        raw = json.dumps([
            {"time": "2026-12-01T10:00:00Z", "status": "in_transit"},
            {"time": "2026-12-03T12:00:00Z", "status": "delivered"},
        ])
        evs = wb.event_changes(ful, ("delivered", raw))
        self.assertEqual([(e["status"], e["happenedAt"]) for e in evs],
                         [("IN_TRANSIT", "2026-12-01T10:00:00Z"), ("DELIVERED", "2026-12-03T12:00:00Z")])
        self.assertEqual(wb.event_changes(ful, ("delivered", "[]")), [])
        # Shopify needs an instant: an offset is converted and the scan order follows real time.
        local = json.dumps([{"time": "2026-12-03T01:00:00+08:00", "status": "in_transit"},
                            {"time": "2026-12-03T00:30:00Z", "status": "delivered"}])
        self.assertEqual([e["happenedAt"] for e in wb.event_changes(ful, ("delivered", local))],
                         ["2026-12-02T17:00:00Z", "2026-12-03T00:30:00Z"])
        self.assertEqual(wb.event_changes(ful, ("delivery_failed", json.dumps(
            [{"time": "2026-12-04T10:00:00Z", "status": "delivery_failed"}]))), [])
        ful_deliv = dict(ful, events={"nodes": [{"status": "DELIVERED", "happenedAt": "2026-12-03T12:00:00Z"}]})
        self.assertEqual(wb.event_changes(ful_deliv, ("delivered", raw)), [])

        # An order that changes during paging is listed twice. Its events must be planned once.
        def orders(more):
            return {"orders": {"nodes": [{"id": "1", "updatedAt": "2026-01-01T00:00:00Z", "name": "#1", "fulfillments": [ful]}],
                               "pageInfo": {"hasNextPage": more, "endCursor": "next"}}}
        client = Mock()
        client.request.side_effect = [orders(True), orders(False)]
        self.assertEqual(len(list(wb.fulfillments(client, 45))), 1)

    def test_shopify_sync_and_db_integrity(self):
        older = [{"time": "2026-12-01T10:00:00Z", "status": "info_received", "text": "Received"}]
        newer = [{"time": "2026-12-02T10:00:00Z", "status": "delivered", "text": "Delivered"}]
        status, merged, eta = reconcile_snapshot("delivered", newer, "2026-12-05", "in_transit", older, "2026-12-04")
        self.assertEqual((status, eta, len(merged)), ("delivered", "2026-12-05", 2))

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "t.sqlite3"
            with closing(tdb.connect(db_path)) as conn:
                with conn:
                    tdb.replace_order(conn, SHOP_A, "o1", "#1", "x@example.test",
                                      [{"number": "NUM1", "carrier": "4PX", "status": "in_transit",
                                        "events": newer, "products": [{"title": "Ring", "quantity": 1}]}],
                                      created_at="2026-12-01")
                    conn.execute("UPDATE shipments SET provider_updated=100 WHERE shop=? AND number=?", (SHOP_A, "NUM1"))
                    tdb.replace_order(conn, SHOP_A, "o1", "#1", "x@example.test",
                                      [{"number": "NUM1", "carrier": "4PX", "status": "info_received", "events": older}])
                self.assertEqual(conn.execute("SELECT status FROM shipments WHERE number='NUM1'").fetchone()[0], "in_transit")
                self.assertEqual(len(tdb.shipment_products(conn, SHOP_A, "num1")), 1)
            with closing(tdb.connect_readonly(db_path)) as ro:
                self.assertEqual(ro.execute("SELECT COUNT(*) FROM shipments").fetchone()[0], 1)
            with closing(sqlite3.connect(db_path)) as raw_conn:
                raw_conn.execute("PRAGMA user_version=8")
            with self.assertRaises(sqlite3.DatabaseError):
                tdb.connect(db_path)

        self.assertIsNone(ssync._https_url("https://evil.example/a.jpg", {"cdn.shopify.com"}))
        self.assertIsNotNone(ssync._https_url("https://cdn.shopify.com/s/files/a.jpg", {"cdn.shopify.com"}))

    def test_writes_are_not_replayed_and_interrupted_imports_resume(self):
        pool, connection = http_pool.HTTPSPool(), Mock()
        connection.getresponse.side_effect = ConnectionResetError
        with patch.object(pool, "_checkout", return_value=(connection, True)):
            for arguments, attempts in ((("POST",), 1), (("GET",), 2)):
                connection.request.reset_mock()
                with self.assertRaises(ConnectionResetError):
                    pool.request(*arguments, "https://api.example.test/")
                self.assertEqual(connection.request.call_count, attempts)

        with tempfile.TemporaryDirectory() as tmp, closing(tdb.connect(Path(tmp) / "t.sqlite3")) as conn:
            page = {"nodes": [{"id": "gid://shopify/Order/1", "updatedAt": "2026-12-01T10:00:00Z"}],
                    "pageInfo": {"hasNextPage": True, "endCursor": "next"}}
            client = Mock(shop=SHOP_A)
            identity = {"myshopifyDomain": SHOP_A}
            client.request.side_effect = [{"shop": identity, "orders": page}, ssync.SyncError("connection lost")]
            with patch.multiple(ssync, fulfillment_events=Mock(), normalize_shipments=Mock(return_value=[]),
                                fulfillment_products=Mock(return_value={"gid://shopify/Order/1": []}),
                                _replace_imported_order=Mock()):
                with self.assertRaises(ssync.SyncError):
                    ssync.sync_shop(conn, client)
                client.request.side_effect = [{"shop": identity, "orders": {"nodes": [], "pageInfo": {"hasNextPage": False}}}]
                ssync.sync_shop(conn, client)
            self.assertIn("updated_at:>='2026-12-01T09:50:00", client.request.call_args.args[1]["query"])

    def test_two_orders_can_share_a_parcel(self):
        parcel = {"carrier": "CTT", "status": "in_transit", "events": []}
        with tempfile.TemporaryDirectory() as tmp, closing(tdb.connect(Path(tmp) / "t.sqlite3")) as conn:
            with conn:
                tdb.replace_order(conn, SHOP_A, "o1", "#1", "a@example.test",
                                  [parcel | {"number": "ONLY1"}, parcel | {"number": "SHARED"}], created_at="2020-01-01")
                tdb.replace_order(conn, SHOP_A, "o2", "#2", "b@example.test",
                                  [parcel | {"number": "SHARED"}], created_at="2020-01-01")
                tdb.replace_order(conn, SHOP_B, "o1", "#1", "c@example.test", [parcel | {"number": "ONLY1"}])
            with conn:
                conn.execute("INSERT INTO notification_tracking_evidence VALUES(?,?,?,?,?,?)",
                             (SHOP_A, "o1", "SHARED", "17track", "in_transit", int(time.time())))
            for limit in (0, -1):
                self.assertEqual(payment_sync.pending_records(conn, SHOP_A, days=99999, limit=limit), [])
            exported = payment_sync.pending_records(conn, SHOP_A, days=99999)
            self.assertEqual([(r["order_id"], r["order_name"]) for r in exported], [("o1", "1"), ("o2", "2")])
            payment_sync.mark_synced(conn, exported[:1])
            self.assertEqual(payment_sync.pending_records(conn, SHOP_A, days=99999), exported[1:])
            orders = retention.matching(conn, shop=SHOP_A, order="#1")
            self.assertEqual((orders, retention.delete(conn, orders)), ([(SHOP_A, "o1")], 1))
            self.assertEqual(sorted(tuple(row) for row in conn.execute("SELECT shop, number FROM shipments")),
                             [(SHOP_A, "SHARED"), (SHOP_B, "ONLY1")])

    def test_providers_quotas_identity_and_handoffs(self):
        self.assertEqual(ls_worker.normalized_snapshot(
            {"carrier": "4px", "status": "exception", "statusDescription": "No Channel Available", "events": []})[0], None)
        self.assertIsNone(confirmed_handoff(["Prepared for last mile handover to CTT"]))
        self.assertEqual(confirmed_handoff(["Handed over to CTT"]), "CTT")

        with closing(tdb.connect(":memory:")) as conn:
            ls_worker.state_schema(conn)
            with conn:
                tdb.replace_order(conn, SHOP_A, "p1", "#1", "a@e.test", [{"number": "PT001", "carrier": "4PX", "status": "info_received", "events": []}])
                tdb.replace_order(conn, SHOP_B, "e1", "#2", "b@e.test", [{"number": "ES001", "carrier": "4PX", "status": "info_received", "events": []}])
                today = datetime.now(UTC).date().isoformat()
                conn.execute("INSERT INTO lastscanned_creations VALUES (?, 30)", (today,))
                conn.execute("INSERT INTO lastscanned_shop_creations VALUES (?, ?, 30)", (today, SHOP_A))
            class FakeLS:
                def request(self, path, body=None):
                    if path == "/account":
                        return {"dailyLimit": 500, "usedToday": 30}
                    if path == "/watches":
                        return {"id": "wat_wrong", "trackingNumber": "OTHER", "carrier": "4px"}
                    raise AssertionError(path)
            with self.assertRaisesRegex(ls_worker.LastscannedError, "watch_identity_mismatch"):
                ls_worker.run(conn, FakeLS(), 10, 30, 5000, 300, ls_worker.CARRIERS, gaps_only=False, shops=[SHOP_B])

            class ZeroQuota17:
                def post(self, endpoint, items=()):
                    if endpoint == "gettrackinfo":
                        return {"accepted": [], "rejected": [{"number": items[0]["number"], "error": {"code": -18019902}}]}
                    if endpoint == "getquota":
                        return {"quota_remain": 0}
                    raise AssertionError(f"must not call {endpoint} when quota=0")
            with conn:
                tdb.replace_order(conn, SHOP_A, "p2", "#3", "c@e.test",
                                  [{"number": "LM001", "carrier": "4PX", "status": "available_for_pickup", "events": []}],
                                  created_at="2026-12-01")
            lm_counts = lm17.run(conn, ZeroQuota17(), [SHOP_A], max_register=5, per_period=10, period_day=27,
                                 orders_since="2026-11-01")
            self.assertEqual(lm_counts.get("quota_deferred"), 1)
            self.assertEqual(conn.execute("SELECT status FROM shipments WHERE number='LM001'").fetchone()[0],
                             "available_for_pickup")

    def test_support_portal_shows_only_fresh_carrier_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "support.sqlite3"
            now = int(time.time())
            oid = "gid://shopify/Order/900001"
            with closing(tdb.connect(db_path)) as conn, conn:
                tdb.replace_order(conn, SHOP_A, oid, "#7001", "s@e.test",
                                  [{"number": "SUP001", "carrier": "4PX", "status": "in_transit",
                                    "events": [{"time": "2026-12-10T10:00:00Z", "status": "in_transit", "text": "Shenzhen 4PX"}]}])
                conn.execute("INSERT INTO notification_tracking_evidence VALUES (?,?,?,?,?,?)",
                             (SHOP_A, oid, "SUP001", "lastscanned", "in_transit", now))
            res = support_view.support_parcels(db_path, SHOP_A, oid, ["SUP001"], now=now)
            p = res["parcels"][0]
            self.assertTrue(p["available"] and p["confirmation"] == "carrier_confirmed" and p["status"] == "in_transit")
            self.assertNotIn("shenzhen", json.dumps(p).lower())
            stale = support_view.support_parcels(db_path, SHOP_A, oid, ["SUP001"], now=now + 10 * 86400)
            self.assertFalse(stale["parcels"][0]["available"])
            missing = support_view.support_parcels(db_path, SHOP_A, "gid://shopify/Order/900002", ["SUP001"], now=now)
            self.assertFalse(missing["parcels"][0]["available"])

    def test_notification_routing_and_retries(self):
        client = Mock(shop=SHOP_A)
        order = dict(id="gid://shopify/Order/1", name="#1", email="buyer@example.test", cancelledAt=None,
                     fulfillments=[dict(status="SUCCESS", trackingInfo=[dict(number="N1")])])
        client.request.return_value = {"shop": {"myshopifyDomain": SHOP_A}, "nodes": [order]}
        with closing(tdb.connect(":memory:")) as conn:
            notifications.enable(conn, SHOP_A, "klaviyo", ["in_transit", "delivered"])
            for shop in (SHOP_A, SHOP_B):
                with conn:
                    tdb.replace_order(conn, shop, order["id"], "#1", order["email"],
                                      [dict(number="N1", carrier="", status="pending", events=[])],
                                      created_at=datetime.now(UTC).date().isoformat())
            with conn:
                conn.execute("UPDATE shipments SET status='in_transit'")
                conn.execute("UPDATE shipments SET status='delivered'")
            self.assertFalse(notifications.ready(conn, SHOP_B, "klaviyo"))
            batch = notifications.ready(conn, SHOP_A, "klaviyo")
            self.assertEqual([r["status"] for r in batch], ["delivered"])
            pool = Mock()
            pool.request.return_value = (503, {}, b"")
            send = notifications.klaviyo_sender(pool, "test")
            self.assertEqual(notifications.deliver(conn, client, batch, TRACKING_URL_A, send), (0, 0, 1))
            payload = json.loads(pool.request.call_args.kwargs["body"])["data"]["attributes"]
            self.assertEqual(payload["unique_id"], batch[0]["event_id"])
            self.assertEqual(payload["properties"]["tracking_url"], TRACKING_URL_A + "?nums=N1")
            with conn:
                conn.execute("UPDATE notification_outbox SET ready_at=0")
            order["email"] = "different@example.test"
            retry = notifications.ready(conn, SHOP_A, "klaviyo")
            self.assertEqual(notifications.deliver(conn, client, retry, TRACKING_URL_A, send), (0, 1, 0))
            pool.request.assert_called_once()
            order["email"] = "buyer@example.test"
            for expected in (1, 0):
                with conn:
                    conn.execute("UPDATE shipments SET status='delayed'")
                    conn.execute("UPDATE shipments SET status='in_transit'")
                pending = notifications.ready(conn, SHOP_A, "klaviyo")
                self.assertEqual(len(pending), expected)
                notifications.deliver(conn, client, pending, TRACKING_URL_A, lambda event: True)

    def test_curated_upsell_excludes_purchases_and_unavailable_items(self):
        config = dict(handles=["cup", "tea", "sold"], recommendations={"cup": ["spoon", "tea"]},
                      store_url="https://shop.example", limit=3)
        client = Mock(shop=SHOP_A)
        page = {"shop": {"myshopifyDomain": SHOP_A, "currencyCode": "USD"}}
        for i, handle in enumerate(["cup", "tea", "sold", "spoon"]):
            page[f"p{i}"] = dict(handle=handle, title=handle, status="ACTIVE", onlineStoreUrl="https://shop.example",
                featuredMedia={"preview": {"image": {"url": "https://cdn.shopify.com/a.jpg"}}},
                variants={"pageInfo": {"hasNextPage": False}, "nodes": [
                    {"id": "gid://shopify/ProductVariant/1", "availableForSale": False, "price": "5.00"},
                    {"id": "gid://shopify/ProductVariant/2", "availableForSale": handle != "sold", "price": "12.95"}]})
        client.request.return_value = page
        with tempfile.TemporaryDirectory() as tmp:
            upsell_catalog.write(tmp, SHOP_A, upsell_catalog.curated_catalog(client, config))
            html = upsell.render_block(upsell.load_catalog(SHOP_A, directory=tmp), ["cup"], 0, config, "en")
            self.assertLess(html.index("/products/spoon?variant=2"), html.index("/products/tea"))
            self.assertEqual(html.count("12.95 USD"), 2)
            self.assertEqual(html.count('rel="noreferrer"'), 2)
            self.assertEqual(html.count('referrerpolicy="no-referrer"'), 2)
            self.assertNotRegex(html, r"/products/(cup|sold)|/discount/")

    def test_metafield_upsell_renders_localized_page_and_survives_bad_snapshots(self):
        def product(number, handle, price="34.99", available=True):
            return dict(id=f"gid://shopify/Product/{number}", handle=handle, title=handle, status="ACTIVE",
                productType="Tea", onlineStoreUrl="https://shop.example",
                featuredMedia={"preview": {"image": {"url": "https://cdn.shopify.com/a.jpg"}}},
                variants={"pageInfo": {"hasNextPage": False}, "nodes": [
                    {"id": "gid://shopify/ProductVariant/1", "availableForSale": available, "price": price}]})

        nodes = [product(1, "cup"), product(2, "tea"), product(3, "sold", available=False)]
        ids = json.dumps([node["id"] for node in nodes])
        config = dict(store_url="https://shop.example", code="SAVE10", percent=10)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"TRACKER_UPSELL_DIR": tmp}), \
             closing(tdb.connect(":memory:")) as conn:
            with conn:
                tdb.replace_order(conn, SHOP_A, "o1", "#1001", "buyer@example.test", [
                    {"number": "TRK-A", "carrier": "", "status": "in_transit", "events": [],
                     "products": [{"title": "cup", "quantity": 1, "product_url": "https://shop.example/products/cup"}]}])
                conn.execute("INSERT INTO shop_settings VALUES (?, ?)",
                             (SHOP_A, json.dumps({"show_upsell": True, "upsell": config})))

            def page(currency):
                client = Mock(shop=SHOP_A)
                client.request.side_effect = [
                    {"shop": {"currencyCode": currency, "metafield": {"value": ids}}},
                    {"products": {"pageInfo": {"hasNextPage": False}, "nodes": [
                        {"id": nodes[0]["id"], "handle": "cup", "metafield": {"value": ids}}]}},
                    {"nodes": nodes}]
                upsell_catalog.write(tmp, SHOP_A, upsell_catalog.build(client))
                return customer_ui.render(conn, SHOP_A, "Shop A", "pt", "fr", "#1001", "buyer@example.test")

            html = page("USD")
            self.assertIn("Vous aimerez aussi", html)
            self.assertIn("/discount/SAVE10?redirect=/products/tea", html)
            self.assertNotRegex(html, r"redirect=/products/(cup|sold)")
            # Checkout rounds the discount down: 10% of 34.99 is 3.49.
            self.assertRegex(html, r"31\.50 USD.*34\.99 USD")
            nodes[1] = product(2, "tea", "1055")
            self.assertRegex(page("JPY"), r">950 JPY<.*>1055 JPY<")

            snapshot = Path(tmp) / f"{SHOP_A}.json"
            outdated = json.loads(snapshot.read_text())
            del outdated["source"]
            for bad in ("{broken json", "[]", json.dumps(outdated)):
                snapshot.write_text(bad)
                html = customer_ui.render(conn, SHOP_A, "Shop A", "pt", "fr", "#1001", "buyer@example.test")
                self.assertIn('class="parcel', html)
                self.assertNotIn("portal-upsell", html)

    def test_shared_theme_isolation(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"TRACKER_THEMES_DIR": tmp}):
            css = Path(tmp) / "sample.css"
            css.write_text("body{color:navy}")
            self.assertIn("color:navy", theme_mod.theme_rules("sample"))
            for unsafe in ("</style><script>", "/* {{ customer.email }} */", "{% render 'snippet' %}",
                           "@import 'remote.css'", "} body{color:red}"):
                replacement = css.with_suffix(".tmp")
                replacement.write_text(unsafe)
                replacement.replace(css)
                self.assertEqual(theme_mod.theme_rules("sample"), "")
                self.assertNotIn("sample", theme_mod.list_themes())


if __name__ == "__main__":
    unittest.main()
