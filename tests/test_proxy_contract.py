"""App proxy protocol checks with a fixed clock and fictional shop."""
import hmac
import os
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from ownmile import app
from ownmile.storefront import proxy_auth
from tests.test_production_contracts import _signed_proxy_env, _wsgi

SHOP = "sample.myshopify.com"
STORES = {"demo": (SHOP, "Example")}
PATH = "/apps/tracking"
PARAMS = dict(logged_in_customer_id="", path_prefix=PATH, shop=SHOP, timestamp="1000")


class ProxyContract(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"SHOPIFY_PROXY_SECRET_DEMO": "sample"}, clear=True))
        self.enterContext(patch.object(app, "STORES", STORES))
        self.enterContext(patch.object(proxy_auth.time, "time", return_value=1090.9))

    def test_signed_parameters_are_decoded_once_and_full_entries_are_sorted(self):
        # Independent expected string, including a bare key, UTF-8 and ordered repetitions.
        raw = "extra=2&flag&a=1&a-b=2&extra=1&Signature=%C3%A9+%252B&" + urlencode(PARAMS)
        signed = ("Signature=é %2Ba-b=2a=1extra=2,1flag=logged_in_customer_id="
                  "path_prefix=/apps/trackingshop=sample.myshopify.comtimestamp=1000")
        digest = hmac.digest(b"sample", signed.encode(), "sha256").hex()
        query = raw + "&signature=" + digest
        self.assertEqual(proxy_auth.verify(query, STORES), ("demo", PATH))
        self.assertIsNone(proxy_auth.verify(query.replace("extra=2", "extra=3"), STORES))
        for reserved in (*PARAMS, "signature"):
            with self.subTest(reserved=reserved):
                self.assertIsNone(proxy_auth.verify(query + "&" + reserved, STORES))

    def test_clock_and_reserved_parameters(self):
        for extra in (dict(timestamp="999"), dict(timestamp="1181"), dict(logged_in_customer_id="non-numeric"),
                      dict(r="shop=Shop--B.myshopify.com"), dict(start_timestamp="1")):
            with self.subTest(extra=extra):
                query = _signed_proxy_env(SHOP, "sample", extra=extra)["QUERY_STRING"]
                self.assertIsNone(proxy_auth.verify(query, STORES))

    def test_all_proxy_routes_reject_invalid_auth_before_accessing_storage(self):
        with patch.object(app, "connect") as connect:
            for path in ("/proxy", "/proxy/account", "/proxy/estimate"):
                for domain, key in ((SHOP, "different"), ("another.myshopify.com", "sample")):
                    env = _signed_proxy_env(domain, key, path=path)
                    status, headers, _ = _wsgi(app.customer_application, env)
                    self.assertEqual(status, "401 Unauthorized")
                    self.assertEqual(headers["Cache-Control"], "no-store")
            connect.assert_not_called()

    def test_a_missing_store_key_does_not_inherit_the_shared_key(self):
        with patch.dict(os.environ, SHOPIFY_PROXY_SECRET="sample", SHOPIFY_PROXY_SECRET_DEMO=""), \
                patch.object(app, "connect") as connect:
            env = _signed_proxy_env(SHOP, "sample")
            self.assertEqual(_wsgi(app.customer_application, env)[0], "500 Internal Server Error")
            connect.assert_not_called()
