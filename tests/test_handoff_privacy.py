"""Public tracking numbers do not unlock a second tracking number."""
from contextlib import closing
import unittest

from ownmile.storefront.customer_ui import render
from ownmile.tracking import db


class HandoffPrivacy(unittest.TestCase):
    def test_external_tracking_link_requires_order_access(self):
        for carrier, country in (("CTT", "PT"), ("Landmark Global", "XX")):
            with self.subTest(carrier=carrier), closing(db.connect(":memory:")) as conn:
                number = "ZZ" + "0" * 9 + country
                shop = "sample.myshopify.com"
                with conn:
                    db.replace_order(conn, shop, "1", "#1", "test@example.test", [dict(number="DEMO-1")])
                    conn.execute("INSERT INTO shipment_last_mile VALUES(?,?,?,?)", (shop, "DEMO-1", carrier, number))
                public = render(conn, shop, "Example", "demo", "en", tracking_ref="DEMO-1")
                self.assertIn(carrier, public)
                self.assertNotIn(number, public)
                verified = render(conn, shop, "Example", "demo", "en", "#1", "test@example.test")
                self.assertIn(number, verified)
