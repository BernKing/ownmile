"""The lookup budget follows a verified customer or an authenticated gateway, never an HTTP header."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from ownmile import app
from ownmile.tracking import db
from tests.test_production_contracts import _signed_proxy_env, _wsgi

SHOP = "sample.myshopify.com"
KEY = "test-key"


class ProxyIsolation(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(tmp) / "fixture.db"
        self.conn = db.connect(path)
        self.addCleanup(self.conn.close)
        self.addCleanup(self.close_pool)
        self.enterContext(patch.dict(os.environ, {"SHOPIFY_PROXY_SECRET_DEMO": KEY}, clear=True))
        self.enterContext(patch.multiple(app, DATABASE=path, STORES={"demo": (SHOP, "Example")},
                                        LOCALES={"demo": "en"}, STORE_LANGUAGES={}, HOSTS={"shop.example": "demo"}))
        self.clock = self.enterContext(patch.object(app.time, "time", return_value=1800000001))
        with self.conn:
            db.replace_order(self.conn, SHOP, "1", "#1", "buyer@example.test",
                             [dict(number="DEMO-1", products=[dict(title="Example mug", quantity=1)])])

    @staticmethod
    def close_pool():
        entry = getattr(app._DB_LOCAL, "conn_entry", None)
        if entry:
            entry[3].close()
            app._DB_LOCAL.conn_entry = None

    def test_spaces_around_rotated_secrets_are_ignored(self):
        def status(key):
            return _wsgi(app.customer_application, _signed_proxy_env(SHOP, key))[0][:3]
        for configured in (f"new-key, {KEY}", f"{KEY}, "):
            with patch.dict(os.environ, SHOPIFY_PROXY_SECRET_DEMO=configured):
                self.assertEqual((status(KEY), status(" ")), ("200", "401"), configured)

    def lookup(self, identity="", *, peer=None, forged="192.0.2.42", correct=False, index=0, extra=None):
        body = urlencode(dict(ref="#1" if correct else f"#{9990 + index}",
                              email="buyer@example.test" if correct else "wrong@example.test",
                              logged_in_customer_id=str(101 + index))).encode()
        query = {"logged_in_customer_id": identity} | (extra or {})
        env = _signed_proxy_env(SHOP, KEY, method="POST", body=body, extra=query)
        env.update(HTTP_X_FORWARDED_FOR=forged, HTTP_FORWARDED=f"for={forged}",
                   HTTP_X_REAL_IP=forged, HTTP_CF_CONNECTING_IP=forged,
                   HTTP_TRACKER_PROXY_CLIENT_IP=forged, HTTP_LOGGED_IN_CUSTOMER_ID=str(index))
        if peer is not None:
            env["tracker.proxy_client_ip"] = peer
        return _wsgi(app.customer_application, env)

    def good(self, identity="", **kwargs):
        status, _, page = self.lookup(identity, correct=True, **kwargs)
        self.assertEqual(status, "200 OK")
        self.assertIn("Example mug", page)

    def limited(self, identity="", **kwargs):
        status, headers, page = self.lookup(identity, correct=True, **kwargs)
        self.assertEqual(status, "429 Too Many Requests")
        self.assertEqual(headers["Retry-After"], "60")
        self.assertNotIn("Example mug", page)

    def test_proxy_reads_only_bounded_server_terminated_forms_without_length(self):
        body = urlencode(dict(ref="#1", email="buyer@example.test")).encode()

        def request(data, length=None, terminated=True):
            env = _signed_proxy_env(SHOP, KEY, method="POST", body=data)
            env["wsgi.input_terminated"] = terminated
            if length is None:
                del env["CONTENT_LENGTH"]
            else:
                env["CONTENT_LENGTH"] = length
            result = _wsgi(app.customer_application, env)
            self.assertLessEqual(env["wsgi.input"].tell(), 4097)
            return result

        for length in (None, ""):
            status, _, page = request(body, length)
            self.assertEqual(status, "200 OK")
            self.assertIn("Example mug", page)
        padded = body + b"&x=" + b"x" * (4096 - len(body) - 3)
        self.assertIn("Example mug", request(padded)[2])
        for data, length, terminated in ((b"", None, True), (body, None, False), (body, "", "True"),
                                         (body, "-1", True),
                                         (body, str(len(body) + 1), True), (padded + b"x", None, True),
                                         (body + b"&x=" + b"x" * 8000, None, True)):
            with self.subTest(length=length, length_in_bytes=len(data)):
                self.assertEqual(request(data, length, terminated)[0], "400 Bad Request")


    def test_terminated_stream_does_not_change_other_forms(self):
        from io import BytesIO
        stream = BytesIO(b"a=b")
        with self.assertRaises(ValueError):
            app.form({"wsgi.input": stream, "wsgi.input_terminated": True}, 65536)
        self.assertEqual(stream.tell(), 0)

    def test_success_only_consumes_the_attempt_budget(self):
        with patch.object(app, "PROXY_MISSES_PER_MINUTE", 1):
            self.good("123")
            self.good("123")
            self.assertEqual(self.lookup("123")[0], "200 OK")
            self.limited("123")
            self.good("456")

    def test_sixty_guest_misses_do_not_lock_signed_customers(self):
        for i in range(60):
            self.assertEqual(self.lookup(index=i, forged=f"192.0.2.{i+1}")[0], "200 OK")
        self.limited(forged="198.51.100.1", index=77)
        self.good("123")
        self.clock.return_value += 60
        self.good()

    def test_sixty_signed_misses_do_not_lock_other_customers_or_guests(self):
        for i in range(60):
            self.assertEqual(self.lookup("123", index=i)[0], "200 OK")
        self.limited("123", peer="192.0.2.4", forged="192.0.2.5")
        self.good("456")
        self.good()

    def test_authenticated_guest_metadata_separates_addresses_and_groups_ipv6(self):
        for i in range(60):
            self.assertEqual(self.lookup(peer=f"2001:db8:1::{i+1}", index=i)[0], "200 OK")
        self.limited(peer="2001:db8:1::ffff")
        self.good(peer="2001:db8:2::1")
        self.good()
        for (client,) in self.conn.execute("SELECT client FROM lookup_rate"):
            self.assertRegex(client, r"^[0-9a-f]{64}$")

    def test_attempt_cap_is_isolated_and_spoofed_headers_are_ignored(self):
        with patch.object(app, "PROXY_LOOKUPS_PER_MINUTE", 1):
            self.good("123")
            self.limited("123", forged="192.0.2.99", index=45)
            self.good("456")
            self.good()
            self.limited(index=55, forged="198.51.100.5")
            self.good(peer="192.0.2.1")
            self.limited(peer="::ffff:192.0.2.1")
            self.good(peer="192.0.2.2")

    def test_unverified_or_ambiguous_identity_never_spends_budget(self):
        for value in ("invalid", "١٢"):
            self.assertEqual(self.lookup(value)[0], "401 Unauthorized")
        self.assertEqual(self.lookup("123", extra={"lang": "logged_in_customer_id=2"})[0], "401 Unauthorized")
        for change in ("duplicate", "tampered"):
            env = _signed_proxy_env(SHOP, KEY, extra={"logged_in_customer_id": "123", "nums": "DEMO-1"})
            if change == "duplicate":
                env["QUERY_STRING"] += "&logged_in_customer_id=456"
            else:
                env["QUERY_STRING"] = env["QUERY_STRING"].replace("id=123", "id=456")
            self.assertEqual(_wsgi(app.customer_application, env)[0], "401 Unauthorized")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM lookup_rate").fetchone()[0], 0)

    def test_bad_gateway_assertion_is_not_a_new_guest_bucket(self):
        for peer in ("", "unknown", "192.0.2.1, 192.0.2.2"):
            status, _, body = self.lookup(peer=peer, correct=True)
            self.assertEqual(status, "400 Bad Request")
            self.assertNotIn("Example mug", body)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM lookup_rate").fetchone()[0], 0)
