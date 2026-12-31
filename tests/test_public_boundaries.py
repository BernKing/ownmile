"""Public and operator boundaries with synthetic requests and private temporary SQLite."""
from base64 import b64encode
from contextlib import closing, redirect_stderr
import hmac
from io import BytesIO, StringIO
import json
import os
import sqlite3
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from ownmile import app
from ownmile.providers import lastscanned, lastscanned_webhook as callback
from ownmile.shopify_integration import integrations
from ownmile.storefront import customer_accounts, customer_ui, feedback
from ownmile.tracking import db

SHOP = "sample.myshopify.com"
HOST = "tracking.example.test"
MAIL = "buyer@example.test"


class PublicBoundaries(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.sqlite3"
        self.conn = db.connect(self.path)
        self.addCleanup(self.conn.close)
        configured = {"demo": (SHOP, "Example")}
        for context in (
            patch.multiple(app, STORES=configured, HOSTS={HOST: "demo"}, DATABASE=self.path,
                           LOCALES={"demo": "en"}, STORE_LANGUAGES={}),
            patch.multiple(integrations, STORES=configured, DATABASE=self.path),
            patch.dict(os.environ, {"LASTSCANNED_WEBHOOK_SECRET": "example",
                                    "SHOPIFY_WEBHOOK_SECRET_DEMO": "example"}, clear=True),
        ):
            context.start()
            self.addCleanup(context.stop)
        self.addCleanup(self.close_pool)
        with self.conn:
            for n in range(1, 4):
                db.replace_order(self.conn, SHOP, str(n), f"#{n}", MAIL, [
                    dict(number=f"DEMO-{n}", status="in_transit" if n == 3 else "delivered",
                         events=[dict(status="delivered", time="2026-01-03T10:00:00Z")],
                         products=[dict(title="Example {{ product }}", quantity=1)])], customer_id="42")
            self.conn.execute("INSERT INTO shop_settings VALUES(?,?)", (
                SHOP, json.dumps(dict(show_feedback_prompt=True, show_tracking_lookup=False))))

    @staticmethod
    def close_pool():
        entry = getattr(app._DB_LOCAL, "conn_entry", None)
        if entry:
            entry[3].close()
            app._DB_LOCAL.conn_entry = None

    def request(self, **fields):
        data = urlencode(fields).encode()
        env = dict(PATH_INFO="/", HTTP_HOST=HOST, REQUEST_METHOD="POST", CONTENT_LENGTH=str(len(data)),
                   REMOTE_ADDR="127.0.0.1", CONTENT_TYPE="application/x-www-form-urlencoded")
        env["wsgi.input"] = BytesIO(data)
        result = []
        raw = b"".join(app.customer_application(env, lambda s, h, result=result: result.append((s, dict(h)))))
        status, headers = result[0]
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        return int(status[:3]), raw.decode()

    def test_only_standalone_forms_need_a_same_origin_referrer(self):
        from tests.test_production_contracts import _signed_proxy_env, _wsgi

        env = dict(PATH_INFO="/", HTTP_HOST=HOST, REQUEST_METHOD="GET", REMOTE_ADDR="127.0.0.1")
        status, headers, _ = _wsgi(app.customer_application, env)
        self.assertEqual((status[:3], headers["Referrer-Policy"]), ("200", "same-origin"))
        with patch.dict(os.environ, SHOPIFY_PROXY_SECRET_DEMO="sample"):
            env = _signed_proxy_env(SHOP, "sample")
            status, headers, _ = _wsgi(app.customer_application, env)
            self.assertEqual((status[:3], headers["Referrer-Policy"]), ("200", "no-referrer"))

    def test_database_errors_do_not_log_free_form_details(self):
        from tests.test_production_contracts import _wsgi

        with patch.object(app, "dispatch", side_effect=sqlite3.OperationalError("private detail")), \
                redirect_stderr(StringIO()) as errors:
            status, headers, body = _wsgi(app.customer_application, {})
        self.assertEqual((status[:3], headers["Retry-After"]), ("503", "5"))
        self.assertIn("OperationalError", errors.getvalue())
        self.assertNotIn("private detail", body + errors.getvalue())

    def test_alert_failures_do_not_log_the_destination_or_response(self):
        from ownmile.operations import alerts

        argv = ["alerts", "--db", str(self.path), "--shop", SHOP, "--send"]
        with patch("sys.argv", argv), patch.dict(os.environ, TRACKER_ALERT_WEBHOOK_URL="https://alerts.example.test/event"), \
                patch.object(alerts, "send_alerts", side_effect=OSError("private detail")), \
                redirect_stderr(StringIO()) as errors:
            self.assertEqual(alerts.main(), 1)
        self.assertIn("OSError", errors.getvalue())
        self.assertNotIn("private detail", errors.getvalue())
        self.assertNotIn("alerts.example.test", errors.getvalue())

    def test_alerts_validate_the_address_used_for_each_connection(self):
        import socket
        from ownmile.operations import alerts
        from ownmile.providers import http_pool

        def address(ip):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))]

        public = address("93.184.216.34")
        with patch("socket.getaddrinfo", side_effect=[public, address("127.0.0.1")]), \
                patch("socket.socket") as sock, patch("socket.create_connection", side_effect=OSError) as unsafe:
            url = alerts._safe_webhook_url("https://alerts.example.test/event")
            with self.assertRaises((ValueError, OSError)):
                alerts._POOL.request("POST", url, body=b"{}")
            unsafe.assert_not_called()
            sock.assert_not_called()

        with patch("socket.getaddrinfo", return_value=public) as resolve, patch("socket.socket") as sock, \
                patch.object(http_pool._SSL_CTX, "wrap_socket") as tls:
            conn, _ = alerts._POOL._checkout("alerts.example.test", 443, 5)
            conn.connect()
            self.addCleanup(conn.close)
            resolve.assert_called_once()
            sock.return_value.connect.assert_called_once_with(("93.184.216.34", 443))
            self.assertEqual(tls.call_args.kwargs["server_hostname"], "alerts.example.test")

    def test_lastscanned_native_update_and_receipt(self):
        lastscanned.state_schema(self.conn)
        with self.conn:
            lastscanned.save_state(self.conn, dict(number="DEMO-3", source_carrier=""), "wat_demo", 2000)
        data = json.dumps(dict(id="evt_update", type="tracking.updated",
                               data=dict(watch=dict(id="wat_demo", trackingNumber="DEMO-3")))).encode()
        signature = hmac.new(b"example", b"1000." + data, "sha256").hexdigest()
        env = dict(PATH_INFO=callback.PATH, REQUEST_METHOD="POST", CONTENT_LENGTH=str(len(data)),
                   HTTP_HOST="localhost", REMOTE_ADDR="127.0.0.1", CONTENT_TYPE="application/json")
        with patch.object(callback, "DATABASE", self.path), patch.object(callback.time, "time", return_value=1000):
            for digest, expected in (("0"*64, "401"), (signature, "200"), (signature, "200")):
                env.update(HTTP_LASTSCANNED_SIGNATURE="t=1000,v1=" + digest)
                env["wsgi.input"] = BytesIO(data)
                self.assertEqual(callback.receive(env)[0][:3], expected)
        self.assertEqual(self.conn.execute("SELECT next_check FROM lastscanned_tracking").fetchone()[0], -1)

    def test_shopify_delivery_requires_right_shop_and_signature_and_deduplicates(self):
        data = json.dumps({"order_id": 123}).encode()
        signed = b64encode(hmac.digest(b"example", data, "sha256")).decode()
        env = dict(PATH_INFO="/hooks/demo", REQUEST_METHOD="POST", CONTENT_LENGTH=str(len(data)),
                   HTTP_X_SHOPIFY_TOPIC="fulfillments/update", HTTP_X_SHOPIFY_WEBHOOK_ID="demo",
                   CONTENT_TYPE="application/json")
        for domain, signature, status in (("other.myshopify.com", signed, "401"), (SHOP, "", "401"),
                                          (SHOP, signed, "200"), (SHOP, signed, "200")):
            env.update(HTTP_X_SHOPIFY_HMAC_SHA256=signature, HTTP_X_SHOPIFY_SHOP_DOMAIN=domain)
            env["wsgi.input"] = BytesIO(data)
            result = []
            integrations.integration_application(env, lambda s, h, result=result: result.append(s))
            self.assertEqual(result[0][:3], status)
        self.assertEqual([tuple(r) for r in self.conn.execute("SELECT shop,order_id,generation FROM shopify_order_queue")],
                         [(SHOP, "123", 1)])

    def test_lookup_budgets_are_per_store_and_expire(self):
        with patch.object(app.time, "time", return_value=6000):
            for _ in range(15):
                self.assertEqual(self.request(ref="#1", email="other@example.test")[0], 200)
            self.assertEqual(self.request(ref="#1", email=MAIL)[0], 429)
            with patch.object(app, "PROXY_MISSES_PER_MINUTE", 1):
                self.assertTrue(app.allowed_lookup(self.conn, {}, SHOP, proxied=True))
                self.assertFalse(app.allowed_lookup(self.conn, {}, SHOP, proxied=True))
                self.assertTrue(app.allowed_lookup(self.conn, {}, "another.myshopify.com", proxied=True))
        with patch.object(app.time, "time", return_value=6060):
            self.assertEqual(self.request(ref="#1", email=MAIL)[0], 200)

    def test_order_feedback_form_does_not_expose_the_full_tracking_number(self):
        page = self.request(ref="#1", email=MAIL)[1]
        self.assertNotIn("DEMO-1", page)
        key = feedback.parcel_hash(SHOP, "DEMO-1")
        self.assertIn(f'name="parcel" value="{key}"', page)
        self.request(mode="feedback", rating=5, parcel=key, ref="#1", email=MAIL)
        self.assertEqual(feedback.existing_rating(self.conn, SHOP, "DEMO-1"), 5)

    def test_vote_requires_a_matching_permitted_lookup(self):
        self.request(mode="feedback", rating=5, parcel="DEMO-1")
        self.assertIsNone(feedback.existing_rating(self.conn, SHOP, "DEMO-1"))
        for ref, email, view in (("#2", MAIL, ""), ("#1", "other@example.test", ""), ("DEMO-1", "", "tracking")):
            self.request(mode="feedback", rating=5, parcel=feedback.parcel_hash(SHOP, "DEMO-1"), view=view, ref=ref, email=email)
            self.assertIsNone(feedback.existing_rating(self.conn, SHOP, "DEMO-1"))
        self.request(mode="feedback", rating=5, parcel=feedback.parcel_hash(SHOP, "DEMO-1"), ref="#1", email=MAIL)
        self.assertEqual(feedback.existing_rating(self.conn, SHOP, "DEMO-1"), 5)

    def test_vote_uses_the_delivery_shown_to_the_customer(self):
        self.assertIn('class="feedback-bar"', self.request(ref="#3", email=MAIL)[1])
        self.request(mode="feedback", rating=5, parcel=feedback.parcel_hash(SHOP, "DEMO-3"), ref="#3", email=MAIL)
        self.assertEqual(feedback.existing_rating(self.conn, SHOP, "DEMO-3"), 5)

    def test_outdated_feedback_form_survives_an_order_losing_its_parcel(self):
        key = feedback.parcel_hash(SHOP, "DEMO-1")
        with self.conn:
            db.replace_order(self.conn, SHOP, "1", "#1", MAIL, [])
        status, _ = self.request(mode="feedback", rating=5, parcel=key, ref="#1", email=MAIL)
        self.assertEqual(status, 200)
        self.assertIsNone(feedback.existing_rating(self.conn, SHOP, "DEMO-1"))

    def test_vote_is_write_once(self):
        for rating in (5, 1):
            self.request(mode="feedback", rating=rating, parcel=feedback.parcel_hash(SHOP, "DEMO-1"), ref="#1", email=MAIL)
        self.assertEqual(feedback.existing_rating(self.conn, SHOP, "DEMO-1"), 5)

    def test_disabled_tracking_does_not_spend_the_order_budget(self):
        with patch.object(app, "DIRECT_LOOKUPS_PER_MINUTE", 1):
            self.request(mode="tracking", ref="DEMO-1")
            self.assertEqual(self.request(ref="#1", email=MAIL)[0], 200)

    def test_disabled_tracking_does_not_spend_proxy_budget(self):
        from tests.test_production_contracts import _signed_proxy_env, _wsgi
        with patch.dict(os.environ, SHOPIFY_PROXY_SECRET_DEMO="sample"), \
                patch.object(app, "PROXY_MISSES_PER_MINUTE", 1), patch.object(app, "PROXY_LOOKUPS_PER_MINUTE", 1):
            env = _signed_proxy_env(SHOP, "sample", extra={"nums": "DEMO-1"})
            _wsgi(app.customer_application, env)
            env = _signed_proxy_env(SHOP, "sample", method="POST", body=urlencode(dict(ref="#1", email=MAIL)).encode())
            status, _, page = _wsgi(app.customer_application, env)
            self.assertEqual(status, "200 OK")
            self.assertIn("Example &#123;&#123; product", page)

    def test_tracking_alone_cannot_personalize_recommendations(self):
        settings = {"show_tracking_lookup": True, "show_upsell": True, "show_catalog_on_tracking": False}
        with patch.object(customer_ui, "get_settings", return_value=settings), \
                patch.object(customer_ui.upsell, "block", return_value="PRIVATE PICKS") as block:
            page = customer_ui.render(self.conn, SHOP, "Store", "demo", "en", tracking_ref="DEMO-1")
            self.assertNotIn("PRIVATE PICKS", page)
            block.assert_not_called()
            page = customer_ui.render(self.conn, SHOP, "Store", "demo", "en", "#1", MAIL)
            self.assertIn("PRIVATE PICKS", page)

    def test_primary_number_has_no_provider_specific_exception(self):
        number = "DEMO" + "0" * 10
        with self.conn:
            db.replace_order(self.conn, SHOP, "4", "#4", MAIL, [dict(number=number, status="in_transit")])
        _, html = self.request(ref="#4", email=MAIL)
        self.assertIn("•••• 0000", html)
        self.assertNotIn(number, html)

    def test_email_fallback_is_indexed_and_preserves_ownership(self):
        with self.conn:
            for i in range(1000):
                db.replace_order(self.conn, SHOP, f"extra-{i}", f"#extra-{i}", MAIL,
                                 [dict(number=f"EXAMPLE-{i}")])
        self.assertEqual(len(customer_ui._lookup(self.conn, SHOP, "demo- 1", MAIL)), 1)
        # A miss must not visit every shipment in the store.
        with closing(db.connect_readonly(self.path)) as conn:
            conn.set_progress_handler(lambda: 1, 3000)
            self.assertEqual(customer_ui._lookup(conn, SHOP, "demo- 1", "other@example.test"), [])

    def test_formatted_theme_root_and_embedded_fonts(self):
        from ownmile.storefront import styles
        self.assertIn(":scope{--t-bg:#111}", styles._scoped("html, body {--t-bg:#111}"))
        self.assertEqual(styles.theme_css("editorial").count("@font-face"), 2)
        self.assertNotIn("@font-face", styles.theme_css("minimal"))

    def test_single_language_account_also_escapes_liquid(self):
        html = customer_accounts.render(self.conn, SHOP, "Example", "demo", "en", "42", "/apps/tracking",
                                        {"order": [customer_accounts._token("1")]})
        self.assertIn("Example &#123;&#123; product", html)
        self.assertNotIn("{{ product }}", html)

    def test_account_is_a_fragment_with_only_configured_languages(self):
        html = customer_accounts.render(self.conn, SHOP, "Example", "demo", "en", "42", "/apps/tracking", {})
        self.assertNotIn("<!doctype", html)
        self.assertNotIn("?lang=pl", html)
        self.assertIn('id="tracking-portal"', html)
        self.assertEqual(app._editor_languages("demo"), ("en",))

    def test_theme_cannot_hide_a_remote_address(self):
        from ownmile.storefront.themes import check_css
        hidden = "}body{background:url(https://carrier.example/x)}"
        for rule in (f".a{{background:url(data:image/png,/*)}}{hidden}.b{{background:url(data:image/png,*/)}}",
                     '.a{background:image-set("\\68 ttps://carrier.example/x" 1x)}',
                     '.a{background:image-set("/cart/clear" 1x)}'):
            self.assertFalse(check_css("html,body{color:red}" + rule).ok, rule)
        for rule in ("/* note */.a{color:blue}", ".a{background:url(data:image/gif;base64,AAAA)}",
                     """.a{background:url("data:image/svg+xml,<svg viewBox='0 0 1 1'/>")}"""):
            self.assertEqual(check_css("html,body{color:red}" + rule).errors, [], rule)

    def test_feedback_repeats_only_the_number_the_visitor_typed(self):
        with self.conn:
            db.replace_order(self.conn, SHOP, "5", "#5", MAIL, [dict(
                number="FIRST-1,SECOND-2", status="delivered", events=[dict(status="delivered", time="2026-01-03T10:00:00Z")])])
            self.conn.execute("UPDATE shop_settings SET settings=?", (json.dumps(dict(show_feedback_prompt=True)),))
        _, html = self.request(mode="tracking", ref="FIRST-1")
        self.assertIn('name="rating"', html)
        self.assertNotIn("SECOND-2", html)
        self.request(mode="feedback", view="tracking", rating="5", ref="FIRST-1",
                     parcel=feedback.parcel_hash(SHOP, "FIRST-1,SECOND-2"))
        self.assertEqual(feedback.existing_rating(self.conn, SHOP, "FIRST-1,SECOND-2"), 5)

    def test_managed_default_https_port_and_proxy_slash(self):
        from ownmile.operations import managed
        with patch.dict(os.environ, TRACKER_ORIGIN="https://" + HOST), patch.object(managed, "ACTIVE", self.path.parent / "empty"):
            for authority, code in ((HOST, 404), (HOST + ":443", 404), (HOST + ":444", 403)):
                result = []
                managed.application(dict(PATH_INFO="/proxy/", REQUEST_METHOD="GET", HTTP_HOST=authority),
                                    lambda s, h, result=result: result.append(int(s[:3])))
                self.assertEqual(result, [code])
