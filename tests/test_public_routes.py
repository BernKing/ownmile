"""WSGI contracts for the standalone and Shopify storefronts."""
from io import BytesIO
import os
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from ownmile import app
from ownmile.storefront import customer_accounts, customer_ui, store_header
from ownmile.tracking import db
from tests.test_production_contracts import _signed_proxy_env, _wsgi

HOST = "tracking.example.test"
SHOP = "sample.myshopify.com"
OTHER = "other.myshopify.com"
MAIL = "buyer@example.test"
STORES = {"one": (SHOP, "A & B {{ shop }}"), "two": (OTHER, "Other")}


class PublicRoutes(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.multiple(app, DATABASE=":memory:", _DB_LOCAL=threading.local(),
                                         STORES=STORES, LOCALES={"one": "en", "two": "en"},
                                         HOSTS={HOST: "one"}, STORE_LANGUAGES={}))
        self.enterContext(patch.dict(os.environ, {"SHOPIFY_PROXY_SECRET_ONE": "sample"}, clear=True))
        with app._pooled_conn(app.DATABASE) as conn, conn:
            self.addCleanup(conn.close)
            for shop, identity, order, title in ((SHOP, "42", "1", "Cup & <tea> {{ item }} {% note %}"),
                                                 (SHOP, "44", "2", "Other buyer"),
                                                 (OTHER, "42", "1", "Other shop")):
                products = [dict(title=title, quantity=1, image_url="https://cdn.shopify.com/a.png",
                                 product_url="https://shop.example.test/products/cup")]
                db.replace_order(conn, shop, order, "#" + order, MAIL, [dict(number="DEMO-" + order, products=products)],
                                 customer_id=identity)

    def page(self, env, status="200", *, liquid=False):
        actual, headers, body = _wsgi(app.customer_application, env)
        self.assertEqual(actual[:3], status)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        for rule in ("default-src 'none'", "form-action 'self'", "frame-ancestors 'none'", "base-uri 'none'"):
            self.assertIn(rule, headers["Content-Security-Policy"])
        self.assertNotIn("Location", headers)
        self.assertEqual(headers["Referrer-Policy"], "no-referrer" if liquid or status != "200" else "same-origin")
        if liquid:
            self.assertIn("application/liquid", headers["Content-Type"])
            self.assertNotIn("{{", body)
            self.assertNotIn("{%", body)
        self.assertNotIn("Other shop", body)
        self.assertNotIn("Other buyer", body)
        return headers, body

    @staticmethod
    def direct(path, method="GET", **overrides):
        return dict(PATH_INFO=path, HTTP_HOST=HOST, REQUEST_METHOD=method, REMOTE_ADDR="127.0.0.1") | overrides

    def test_direct_routes_and_private_boundary(self):
        for path in ("/", "/one", "/estimate", "/one/estimate"):
            with self.subTest(path=path):
                self.page(self.direct(path))
                self.page(self.direct(path, HTTP_HOST="unknown.example.test"), "403")
                self.page(self.direct(path, HTTP_ORIGIN="https://other.example.test"), "403")
                allowed = "GET" if "estimate" in path else "GET, POST"
                self.assertEqual(self.page(self.direct(path, "PUT"), "405")[0]["Allow"], allowed)
        for path in ("/two", "/two/estimate", "/account", "/settings/one", "/api/one/shipments",
                     "/hooks/one", "/themes/sample.css", "/healthz"):
            self.page(self.direct(path), "404")

    def test_proxy_methods_and_liquid_fragments(self):
        for path in ("/proxy", "/proxy/estimate", "/proxy/account"):
            with self.subTest(path=path):
                env = _signed_proxy_env(SHOP, "sample", path=path, extra=dict(logged_in_customer_id="42"))
                self.page(env, liquid=True)
                self.page(env | {"QUERY_STRING": ""}, "401")
                allowed = "GET, POST" if path == "/proxy" else "GET"
                self.assertEqual(self.page(env | {"REQUEST_METHOD": "PUT"}, "405")[0]["Allow"], allowed)
                if allowed == "GET":
                    self.page(env | {"REQUEST_METHOD": "POST"}, "405")
        raw = urlencode(dict(ref="#1", email=MAIL)).encode()
        env = _signed_proxy_env(SHOP, "sample", method="POST", body=raw)
        self.check_mug(self.page(env, liquid=True)[1])

    def check_mug(self, body):
        self.assertIn("Cup &amp; &lt;tea&gt; &#123;&#123; item", body)
        self.assertIn('referrerpolicy="no-referrer"', body)
        self.assertIn('rel="noreferrer"', body)
        self.assertNotIn(MAIL, body)

    def test_account_list_and_detail_are_bound_to_signed_customer_and_shop(self):
        def account(identity, order=None):
            extra = dict(logged_in_customer_id=identity)
            if order:
                extra["order"] = customer_accounts._token(order)
            return _signed_proxy_env(SHOP, "sample", path="/proxy/account", extra=extra)

        self.page(account(""), "401")
        links = self.page(account("42"), liquid=True)[1]
        self.assertIn('class="panel order-list"', links)
        self.assertIn('rel="noreferrer"', links)
        self.assertIn("A &amp; B &#123;&#123; shop", links)
        self.check_mug(self.page(account("42", "1"), liquid=True)[1])
        self.assertEqual(self.page(account("42", "2"), liquid=True), self.page(account("42", "3"), liquid=True))
        self.assertNotIn("Cup", self.page(account("44", "1"), liquid=True)[1])

    def test_only_valid_https_links_and_logos_reach_the_page(self):
        for value in ("http://example.test/a", "https://@example.test/a", "https://example.test:bad/a",
                      "https://example.test:65536/a", "https://example.test:/a", "https://["):
            with self.subTest(value=value):
                self.assertEqual(customer_ui._url(value), "")
                self.assertNotIn("<img", store_header.render({"logo_url": value}, "Example"))
        self.assertEqual(customer_ui._url("https://example.test/contact?a=1&b=2"),
                         "https://example.test/contact?a=1&amp;b=2")

    def test_request_body_timeout_is_a_private_client_error(self):
        for env in (self.direct("/", "POST", CONTENT_LENGTH="1"),
                    _signed_proxy_env(SHOP, "sample", method="POST", body=b"a")):
            for error in (TimeoutError, BlockingIOError):
                with self.subTest(error=error):
                    stream = Mock()
                    stream.read.side_effect = error
                    env["wsgi.input"] = stream
                    self.page(env, "408")
                    stream.read.assert_called_once_with(1)

    def test_size_limits_precede_access_to_orders(self):
        self.page(self.direct("/", QUERY_STRING="q=" + "a" * 8191), "414")
        self.page(self.direct("/", QUERY_STRING="&".join(["a=1"] * 51)), "400")
        for raw, size in ((b"x", "4097"), (b"a", "2"), (b"ref=" + b"a" * 151, "155"),
                          (b"email=" + b"a" * 321, "327"), (b"a=1&" * 80 + b"b=1", "323")):
            stream = BytesIO(raw)
            env = self.direct("/", "POST", CONTENT_LENGTH=size)
            env["wsgi.input"] = stream
            self.page(env, "400")
            if int(size) > 4096:
                self.assertEqual(stream.tell(), 0)
