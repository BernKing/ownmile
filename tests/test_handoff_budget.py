"""Last-mile billing and parcel ownership on a shared database."""
import unittest
from unittest.mock import Mock

from ownmile.providers import last_mile_17track as final
from ownmile.tracking import db


class HandoffBudget(unittest.TestCase):
    def test_skip_numbers_that_cannot_receive_a_handoff(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        shops = ["sample-a.myshopify.com", "sample-b.myshopify.com"]
        with conn:
            for shop, number in zip(shops, ("DEMO-1", "demo-1")):
                db.replace_order(conn, shop, "1", "#1", None, [
                    dict(number=number, status="delivery_failed")], created_at="2026-01-03")
        provider = Mock()
        provider.post.return_value = {"accepted": []}
        counts = final.run(conn, provider, shops[:1], max_register=10, per_period=40,
                           period_day=1, orders_since="2026-01-01", now=1800000000)
        self.assertEqual(counts["candidates"], 0)
        provider.post.assert_not_called()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM carrier_tracking").fetchone()[0], 0)
