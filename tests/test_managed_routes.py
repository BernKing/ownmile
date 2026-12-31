"""Managed ingress with a simulated connection and no network or credentials file."""
import json
import os
import unittest
from unittest.mock import patch

from ownmile import app
from ownmile.operations import managed, onboarding
from tests.test_production_contracts import _signed_proxy_env, _wsgi

HOST = "tracking.example.test"
SHOP = "sample.myshopify.com"


class ManagedRoutes(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"TRACKER_ORIGIN": "https://" + HOST,
                                                 "TRACKER_OPERATOR_PASSWORD": "x" * 40}, clear=True))
        self.active = self.enterContext(patch.object(managed, "ACTIVE"))
        self.active.exists.return_value = True
        self.load = self.enterContext(patch.object(managed, "load_app", return_value=app))
        self.enterContext(patch.object(app, "STORES", {"store": (SHOP, "Example")}))
        self.active.__truediv__.return_value.read_text.return_value = json.dumps(
            dict(secret="current", previous_secret="previous", previous_until=2000))

    def request(self, path, status, *, host=HOST, method="GET"):
        env = dict(PATH_INFO=path, REQUEST_METHOD=method, HTTP_HOST=host)
        actual, headers, body = _wsgi(managed.application, env)
        self.assertEqual(actual[:3], status)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertNotIn("Location", headers)
        return headers, body

    def test_only_readiness_and_signed_routes_are_public(self):
        self.assertEqual(self.request("/healthz", "200")[1], "ready")
        self.request("/proxy", "403", host="other.example.test")
        for path in ("/proxy", "/proxy/estimate", "/proxy/account"):
            self.request(path, "401")
        for path in ("/", onboarding.RECONNECT, "/settings/store", "/api/store/shipments", "/hooks/store"):
            headers, _ = self.request(path, "401")
            self.assertIn("Basic", headers["WWW-Authenticate"])
        self.active.exists.return_value = False
        self.request("/proxy", "404")
        self.request("/", "401")

    def test_readiness_only_allows_get_and_head(self):
        headers, _ = self.request("/healthz", "405", method="POST")
        self.assertEqual(headers["Allow"], "GET, HEAD")
        self.load.assert_not_called()
        self.assertEqual(self.request("/healthz", "200", method="HEAD")[1], "")
        self.load.assert_called_once()

    def test_previous_proxy_key_expires_at_the_configured_instant(self):
        for now, expected in ((1999, "200"), (2000, "401")):
            with patch.object(managed.time, "time", return_value=now), \
                    patch.object(app, "_customer_page", return_value=("200 OK", "application/liquid", "ok", [])):
                for key, status in (("current", "200"), ("previous", expected)):
                    env = _signed_proxy_env(SHOP, key)
                    self.assertEqual(_wsgi(managed.application, env)[0][:3], status)
