"""Synthetic signed requests, including a change of signing key."""
from base64 import b64encode
import hmac
from io import BytesIO
import os
import unittest
from unittest.mock import patch

from ownmile.providers import lastscanned_webhook as callback
from ownmile.shopify_integration import integrations
from ownmile.storefront import proxy_auth
from tests.test_production_contracts import _signed_proxy_env, _wsgi

SHOP = "sample.myshopify.com"
STORES = {"demo": (SHOP, "Example")}


class WebhookContract(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, dict(SHOPIFY_WEBHOOK_SECRET_DEMO="new, old",
                                                     SHOPIFY_PROXY_SECRET_DEMO="new, old",
                                                     LASTSCANNED_WEBHOOK_SECRET="new, old"), clear=True))
        self.enterContext(patch.object(integrations, "STORES", STORES))
        self.connect = self.enterContext(patch.object(integrations, "connect"))
        self.record = self.enterContext(patch.object(integrations, "_record_delivery"))

    @staticmethod
    def delivery(key, raw=b'{"order_id":123}', **overrides):
        env = dict(PATH_INFO="/hooks/demo", REQUEST_METHOD="POST", CONTENT_LENGTH=str(len(raw)),
                   HTTP_X_SHOPIFY_HMAC_SHA256=b64encode(hmac.digest(key, raw, "sha256")).decode(),
                   HTTP_X_SHOPIFY_TOPIC="fulfillments/update", HTTP_X_SHOPIFY_WEBHOOK_ID="example",
                   HTTP_X_SHOPIFY_SHOP_DOMAIN=SHOP, CONTENT_TYPE="application/json")
        env["wsgi.input"] = BytesIO(raw)
        return _wsgi(integrations.integration_application, env | overrides)[0][:3]

    def test_shopify_uses_only_this_stores_current_and_previous_keys(self):
        for key in (b"new", b"old"):
            self.assertEqual(self.delivery(key), "200")
            self.assertEqual(self.record.call_args.args[1:4], (SHOP, "123", "example"))
        self.record.reset_mock()
        with patch.dict(os.environ, SHOPIFY_WEBHOOK_SECRET_DEMO="new", SHOPIFY_WEBHOOK_SECRET_OTHER="old"):
            self.assertEqual(self.delivery(b"old"), "401")
        with patch.dict(os.environ, SHOPIFY_WEBHOOK_SECRET_DEMO=" ,old"):
            self.assertEqual(self.delivery(b"old"), "500")
        self.record.assert_not_called()

    def test_invalid_or_incomplete_delivery_never_reaches_storage(self):
        for raw in (b' {"order_id":123}', b'{"order_id":'):
            self.assertEqual(self.delivery(b"new", raw), "401")
        for change, expected in ((dict(HTTP_X_SHOPIFY_SHOP_DOMAIN="other.myshopify.com"), "401"),
                                 (dict(HTTP_X_SHOPIFY_TOPIC="other"), "400"),
                                 (dict(HTTP_X_SHOPIFY_WEBHOOK_ID=""), "400"),
                                 (dict(CONTENT_TYPE="text/plain"), "415"),
                                 (dict(CONTENT_LENGTH=""), "411"), (dict(CONTENT_LENGTH="100"), "400"),
                                 (dict(CONTENT_LENGTH=str(integrations.MAX_WEBHOOK_BODY + 1)), "413")):
            with self.subTest(change=change):
                self.assertEqual(self.delivery(b"old", **change), expected)
        self.connect.assert_not_called()

    def test_signed_json_must_have_unambiguous_fields(self):
        for raw in (b'{"order_id":123,"order_id":456}', b'{"order_id":123,"weight":NaN}'):
            with self.subTest(raw=raw):
                self.assertEqual(self.delivery(b"new", raw), "401")
        self.connect.assert_not_called()
        raw = b'{"type":"webhook.test","type":"webhook.test"}'
        digest = hmac.digest(b"old", b"1000." + raw, "sha256").hex()
        env = dict(PATH_INFO=callback.PATH, REQUEST_METHOD="POST", CONTENT_LENGTH=str(len(raw)),
                   HTTP_LASTSCANNED_SIGNATURE="t=1000,v1=" + digest, HTTP_HOST="127.0.0.1",
                   REMOTE_ADDR="127.0.0.1", CONTENT_TYPE="application/json")
        env["wsgi.input"] = BytesIO(raw)
        with patch.object(callback.time, "time", return_value=1000):
            self.assertEqual(_wsgi(callback.application, env)[0][:3], "400")

    def test_rotation_checks_both_keys_and_logs_only_the_slot(self):
        for key, slot in (("new", "current"), ("old", "previous")):
            query = _signed_proxy_env(SHOP, key)["QUERY_STRING"]
            with self.assertLogs(level="INFO") as logs, \
                    patch.object(hmac, "compare_digest", wraps=hmac.compare_digest) as compare:
                self.assertEqual(proxy_auth.verify(query, STORES), ("demo", "/apps/tracking"))
                self.assertEqual(self.delivery(key.encode()), "200")
            self.assertEqual(compare.call_count, 4)
            self.assertEqual([r.getMessage() for r in logs.records],
                             [f"Shopify proxy verified with {slot} key", f"Shopify webhook verified with {slot} key"])

    def test_lastscanned_rotation_preserves_the_signed_clock_and_raw_bytes(self):
        raw = b'{"type":"webhook.test"}'
        env = dict(PATH_INFO=callback.PATH, REQUEST_METHOD="POST", CONTENT_LENGTH=str(len(raw)),
                   HTTP_HOST="127.0.0.1", REMOTE_ADDR="127.0.0.1", CONTENT_TYPE="application/json")
        for key, instant, status in ((b"new", 1000, "200"), (b"old", 1000, "200"),
                                     (b"other", 1000, "401"), (b"old", 1299, "200"),
                                     (b"old", 1300, "401"), (b"new", 700, "401")):
            digest = hmac.digest(key, b"1000." + raw, "sha256").hex()
            env.update(HTTP_LASTSCANNED_SIGNATURE="t=1000,v1=" + digest)
            env["wsgi.input"] = BytesIO(raw)
            with self.subTest(instant=instant, expected=status), patch.object(callback.time, "time", return_value=instant):
                self.assertEqual(_wsgi(callback.application, env)[0][:3], status)
