"""Defensive checks from the published Shopify proxy and webhook contracts."""
import base64
import hmac
from io import BytesIO
import os
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from ownmile.shopify_integration import integrations
from ownmile.storefront import proxy_auth

SHOP = "sample.myshopify.com"


class Ingress(unittest.TestCase):
    def verify(self, **fields):
        query = dict(shop=SHOP, timestamp="1000", path_prefix="/apps/tracking", logged_in_customer_id="") | fields
        message = "".join(sorted(f"{key}={value}" for key, value in query.items()))
        query["signature"] = hmac.new(b"sample", message.encode(), "sha256").hexdigest()
        with patch.dict(os.environ, {"SHOPIFY_PROXY_SECRET": "sample"}, clear=True):
            return proxy_auth.verify(urlencode(query), {"demo": (SHOP, "Example")}, now=1000)

    def test_proxy_clock_and_identity(self):
        for fields in ({"timestamp": "909"}, {"timestamp": "1091"}, {"logged_in_customer_id": "invalid"}):
            with self.subTest(fields=fields):
                self.assertIsNone(self.verify(**fields))
        self.assertEqual(self.verify(timestamp="910", lang="fr"), ("demo", "/apps/tracking"))

    def test_reserved_names_must_be_unambiguous(self):
        self.assertIsNone(self.verify(start_timestamp="1"))
        self.assertIsNone(self.verify(r="shop=another.myshopify.com"))
        self.assertEqual(self.verify(myshop="blue"), ("demo", "/apps/tracking"))

    def test_signed_webhooks_require_complete_json_at_byte_zero(self):
        for raw in (b' {"order_id":123}', b'{"order_id":'):
            with self.subTest(raw=raw):
                self.check_invalid_body(raw)

    def check_invalid_body(self, raw):
        env = dict(HTTP_X_SHOPIFY_HMAC_SHA256=base64.b64encode(hmac.digest(b"sample", raw, "sha256")).decode(),
                   HTTP_X_SHOPIFY_TOPIC="fulfillments/create", HTTP_X_SHOPIFY_SHOP_DOMAIN=SHOP,
                   HTTP_X_SHOPIFY_WEBHOOK_ID="example", CONTENT_TYPE="application/json", CONTENT_LENGTH=str(len(raw)))
        env["wsgi.input"] = BytesIO(raw)
        with patch.dict(os.environ, SHOPIFY_WEBHOOK_SECRET_DEMO="sample"), \
                patch.object(integrations, "connect") as connect, self.assertRaises(integrations.RequestError) as caught:
            integrations._webhook(env, "demo", SHOP)
        self.assertEqual(caught.exception.status, "401 Unauthorized")
        connect.assert_not_called()

    def test_reserved_markers_outside_the_signed_sequence_are_unambiguous(self):
        # The extra timestamp precedes the path and shop and cannot take the reserved position.
        self.assertEqual(self.verify(a="timestamp=1"), ("demo", "/apps/tracking"))
        self.assertIsNone(self.verify(logged_in_customer_id="١٢"))
