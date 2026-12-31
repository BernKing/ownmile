"""Exercise the optional JSON endpoints with private, temporary fixtures."""
from contextlib import closing
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from ownmile.providers import lastscanned_webhook as callback
from ownmile.shopify_integration import integrations
from ownmile.tracking import db
from tests.test_production_contracts import _wsgi

SHOP = "sample.myshopify.com"
OTHER = "other.myshopify.com"
API = "/api/one/shipments"


class IntegrationRoutes(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "fixture.db"
        self.enterContext(patch.multiple(integrations, DATABASE=path,
                                         STORES={"one": (SHOP, "Example"), "two": (OTHER, "Other")}))
        self.enterContext(patch.dict(os.environ, {"TRACKER_API_TOKEN_ONE": "one-test", "TRACKER_API_TOKEN_TWO": "two-test",
                                                 "LASTSCANNED_WEBHOOK_SECRET": "test"}, clear=True))
        self.conn = self.enterContext(closing(db.connect(path)))
        with self.conn:
            for shop, refs in ((SHOP, ("DEMO-1", "DEMO-2")), (OTHER, ("OTHER",))):
                db.replace_order(self.conn, shop, "1", "#1", "buyer@example.test", [
                    dict(number=ref, status="in_transit", carrier="Example",
                         events=[dict(time="2026-03-01", text="Internal note")]) for ref in refs], customer_id="42")

    def request(self, status, *, path=API, method="GET", token="one-test", query="", receiver=None, **extra):  # noqa: S107
        env = dict(PATH_INFO=path, REQUEST_METHOD=method, QUERY_STRING=query,
                   HTTP_AUTHORIZATION="Bearer " + token, HTTP_HOST="127.0.0.1", REMOTE_ADDR="127.0.0.1")
        env["wsgi.input"] = BytesIO()
        actual, headers, body = _wsgi(receiver or integrations.integration_application, env | extra)
        self.assertEqual(actual[:3], status)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertNotIn("Location", headers)
        self.assertNotIn("Internal note", body)
        self.assertNotIn("buyer@example.test", body)
        return headers, json.loads(body)

    def test_api_authentication_page_size_and_store_scoped_cursor(self):
        for token in ("", "two-test"):
            headers, _ = self.request("401", token=token)
            self.assertEqual(headers["WWW-Authenticate"], "Bearer")
        for query in ("limit=0", "limit=101", "limit=1&limit=1", "other=1", "cursor=", "a" * 1201):
            self.request("400", query=query)
        first = self.request("200", query="limit=1")[1]
        self.assertEqual(len(first["shipments"]), 1)
        self.assertEqual(set(first["shipments"][0]), {"tracking_number", "carrier", "status",
                                                     "latest_scan_at", "estimated_delivery_date"})
        self.assertEqual(first["shipments"][0]["tracking_number"], "DEMO-1")
        cursor = first["next_cursor"]
        last = self.request("200", query="cursor=" + cursor)[1]
        self.assertEqual([s["tracking_number"] for s in last["shipments"]], ["DEMO-2"])
        self.assertIsNone(last["next_cursor"])
        with patch.dict(os.environ, TRACKER_API_TOKEN_TWO="one-test"):
            self.request("400", path="/api/two/shipments", query="cursor=" + cursor)

    def test_json_route_and_method_boundaries(self):
        self.request("404", path="/api/unknown/shipments")
        self.request("404", path="/proxy")
        self.assertEqual(self.request("405", method="POST")[0]["Allow"], "GET")
        self.assertEqual(self.request("405", path="/hooks/one")[0]["Allow"], "POST")
        with patch.object(integrations, "connect", side_effect=sqlite3.OperationalError("locked")) as connect:
            headers, body = self.request("503")
            connect.assert_called_once_with(integrations.DATABASE, timeout=1)
            self.assertEqual(headers["Retry-After"], "5")
            self.assertNotIn("locked", body["error"])

    def test_lastscanned_checks_loopback_route_size_and_method(self):
        opts = dict(path=callback.PATH, method="POST", receiver=callback.application, CONTENT_TYPE="application/json")
        self.request("403", **opts, REMOTE_ADDR="192.0.2.1")
        self.request("403", **opts, HTTP_HOST="tracking.example.test")
        self.request("404", **(opts | {"path": "/hooks/one"}))
        self.request("405", **(opts | {"method": "GET"}))
        self.request("411", **opts)
        self.request("413", **opts, CONTENT_LENGTH=str(callback.MAX_BODY + 1))
        self.request("400", **opts, CONTENT_LENGTH="1")

    def test_loopback_receiver_sets_a_socket_timeout_before_handling_a_request(self):
        peer = Mock()
        with patch.object(callback.QuietHandler, "handle"):
            callback.QuietHandler(peer, ("127.0.0.1", 1234), Mock())
        peer.settimeout.assert_called_once_with(5)

    def test_webhook_timeouts_do_not_retry_the_body_read(self):
        for error in (TimeoutError, BlockingIOError):
            with self.subTest(error=error):
                stream = Mock()
                stream.read.side_effect = error
                opts = {"wsgi.input": stream, "CONTENT_LENGTH": "1", "CONTENT_TYPE": "application/json"}
                self.request("408", method="POST", path=callback.PATH, receiver=callback.application, **opts)
                stream.read.assert_called_once_with(1)
                stream.reset_mock()
                with patch.dict(os.environ, SHOPIFY_WEBHOOK_SECRET_ONE="sample"):
                    self.request("408", method="POST", path="/hooks/one", HTTP_X_SHOPIFY_HMAC_SHA256="x" * 44,
                                 HTTP_X_SHOPIFY_TOPIC="fulfillments/create", HTTP_X_SHOPIFY_SHOP_DOMAIN=SHOP, **opts)
                stream.read.assert_called_once_with(1)

    def test_full_queue_preserves_updates_and_allows_retry_per_shop(self):
        def receive(shop, order, delivery):
            integrations._record_delivery(self.conn, shop, order, delivery, 100)

        with patch.object(integrations, "MAX_PENDING_ORDERS", 1):
            receive(SHOP, "1", "first")
            receive(SHOP, "1", "updated")
            receive(SHOP, "1", "updated")
            receive(OTHER, "1", "first")
            with self.assertRaises(integrations.RequestError) as caught:
                receive(SHOP, "2", "retry")
            self.assertEqual(caught.exception.status, "503 Service Unavailable")
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM shopify_webhook_receipts").fetchone()[0], 3)
            row = self.conn.execute("SELECT order_id, generation FROM shopify_order_queue WHERE shop=?", (SHOP,))
            self.assertEqual([tuple(r) for r in row], [("1", 2)])
            with self.conn:
                self.conn.execute("DELETE FROM shopify_order_queue WHERE shop=?", (SHOP,))
            receive(SHOP, "2", "retry")
            queued = self.conn.execute("SELECT order_id FROM shopify_order_queue WHERE shop=?", (SHOP,))
            self.assertEqual(queued.fetchone()[0], "2")

    def test_shopify_receipts_expire_and_the_queue_coalesces_per_order(self):
        def counts():
            return tuple(self.conn.execute("SELECT COUNT(*) FROM shopify_webhook_receipts").fetchone()) + tuple(
                self.conn.execute("SELECT COUNT(*), MAX(generation) FROM shopify_order_queue").fetchone())

        for _ in range(2):
            integrations._record_delivery(self.conn, SHOP, "1", "delivery-1", 1)
        self.assertEqual(counts(), (1, 1, 1))
        integrations._record_delivery(self.conn, SHOP, "1", "delivery-2", 1)
        integrations._record_delivery(self.conn, OTHER, "1", "delivery-1", 1)
        self.assertEqual(counts(), (3, 2, 2))
        integrations._record_delivery(self.conn, SHOP, "1", "delivery-3", 1 + integrations.RECEIPT_TTL)
        self.assertEqual(counts(), (1, 2, 3))
