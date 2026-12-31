"""Customer lookup, including missing and ambiguous form fields."""
from io import BytesIO
import json
import os
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from ownmile import app
from ownmile.storefront import customer_ui, feedback
from ownmile.tracking import db
from tests.test_production_contracts import _wsgi

SHOP = "sample.myshopify.com"
HOST = "tracking.example.test"
MAIL = "buyer@example.test"


class LookupContract(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.enterContext(patch.multiple(app, DATABASE=":memory:", _DB_LOCAL=threading.local(),
                                         STORES={"demo": (SHOP, "Example")}, HOSTS={HOST: "demo"},
                                         STORE_LANGUAGES={}, LOCALES={"demo": "en"}))
        with app._pooled_conn(app.DATABASE) as conn, conn:
            self.conn = conn
            self.addCleanup(conn.close)
            db.replace_order(conn, SHOP, "1", "#1", MAIL, [
                dict(number="DEMO-12345", status="delivered", products=[dict(title="Example mug", quantity=1)],
                     events=[dict(status="delivered", time="2026-01-03T10:00:00Z")])])
            db.replace_order(conn, SHOP, "2", "#2", MAIL, [])
            conn.execute("INSERT INTO shop_settings VALUES(?,?)", (
                SHOP, json.dumps(dict(show_feedback_prompt=True, show_tracking_lookup=False, results_first=False))))

    def request(self, **fields):
        raw = urlencode(fields, doseq=True).encode()
        env = dict(PATH_INFO="/demo", HTTP_HOST=HOST, REQUEST_METHOD="POST", CONTENT_LENGTH=str(len(raw)),
                   REMOTE_ADDR="127.0.0.1", CONTENT_TYPE="application/x-www-form-urlencoded")
        env["wsgi.input"] = BytesIO(raw)
        return _wsgi(app.customer_application, env)

    def test_incomplete_and_unknown_orders_have_the_same_response(self):
        missing = self.request(ref="#3", email=MAIL)
        self.assertEqual(missing[0], "200 OK")
        self.assertNotIn(MAIL, missing[2])
        for fields in (dict(ref="#1"), dict(email=MAIL), dict(ref="#1", email="other@example.test"),
                       dict(ref="DEMO-12345", email="other@example.test"), dict(ref="#1", email=" ")):
            self.assertEqual(self.request(**fields), missing)
        self.assertIn("Example mug", self.request(ref="#1", email=MAIL)[2])

    def test_tracking_fallback_requires_one_matching_parcel(self):
        with self.conn:
            db.replace_order(self.conn, SHOP, "3", "#3", "other@example.test", [dict(number="demo-12345")])
        self.assertEqual(customer_ui._lookup_tracking(self.conn, SHOP, "Demo- 12345"), [])
        for exact in ("DEMO-12345", "demo-12345"):
            self.assertEqual([r["number"] for r in customer_ui._lookup_tracking(self.conn, SHOP, exact)], [exact])
        self.assertEqual([r["number"] for r in customer_ui._lookup(self.conn, SHOP, "Demo- 12345", MAIL)],
                         ["DEMO-12345"])

    def test_tracking_link_in_an_input_field_requires_one_value(self):
        for suffix in ("nums=DEMO-12345&nums=", "nums=DEMO-12345&tracking=other"):
            self.assertEqual(customer_ui._lookup_tracking(self.conn, SHOP, "https://shop.example/?" + suffix), [])

    def test_form_controls_are_single_valued(self):
        for key in ("ref", "email", "mode", "view", "parcel", "rating"):
            fields = dict(ref="#1", email=MAIL)
            fields[key] = [fields.get(key, ""), ""]
            with self.subTest(key=key):
                status, _, page = self.request(**fields)
                self.assertEqual(status, "400 Bad Request")
                self.assertNotIn("Example mug", page)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM lookup_rate").fetchone()[0], 0)

    def test_tracking_link_does_not_drop_blank_duplicates(self):
        env = dict(PATH_INFO="/demo", HTTP_HOST=HOST, REQUEST_METHOD="GET",
                   REMOTE_ADDR="127.0.0.1", QUERY_STRING="nums=DEMO-12345&nums")
        self.assertEqual(_wsgi(app.customer_application, env)[0], "400 Bad Request")

    def test_unfulfilled_order_has_no_parcel_to_rate(self):
        normal = self.request(ref="#2", email=MAIL)
        self.assertEqual(self.request(mode="feedback", rating="5", parcel=feedback.parcel_hash(SHOP, "DEMO-12345"),
                                      ref="#2", email=MAIL), normal)
        self.assertIsNone(feedback.existing_rating(self.conn, SHOP, "DEMO-12345"))

    def test_feedback_requires_the_same_authorized_parcel_and_is_write_once(self):
        parcel = "DEMO-12345"
        page = self.request(ref="#1", email=MAIL)[2]
        self.assertNotIn(parcel, page)
        key = feedback.parcel_hash(SHOP, parcel)
        self.assertIn(f'name="parcel" value="{key}"', page)
        for ref, email in (("#1", "other@example.test"), ("#3", MAIL)):
            self.request(mode="feedback", rating="1", parcel=key, ref=ref, email=email)
            self.assertIsNone(feedback.existing_rating(self.conn, SHOP, parcel))
        for rating in ("5", "1"):
            self.request(mode="feedback", rating=rating, parcel=key, ref="#1", email=MAIL)
        self.assertEqual(feedback.existing_rating(self.conn, SHOP, parcel), 5)
