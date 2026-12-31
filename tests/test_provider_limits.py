"""Contract limits with no external requests."""
from datetime import date
from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ownmile.operations import api_usage, operator_ui
from ownmile.providers import carrier, lastscanned, last_mile_17track as final
from ownmile.tracking import db


class ProviderLimits(unittest.TestCase):

    def test_registration_respects_batch_and_account_limits(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        shop = "sample.myshopify.com"
        with conn:
            for i in range(45):
                db.replace_order(conn, shop, str(i), str(i), None, [
                    dict(number=f"DEMO-{i}", status="delivery_failed")], created_at="2026-01-03")
        requests = []

        class Fake:
            def post(self, endpoint, items=()):
                if endpoint == "getquota":
                    return dict(quota_remain=100, max_track_daily=50, today_used=7)
                if endpoint == "gettrackinfo":
                    return {"rejected": [item | {"error": {"code": carrier.NOT_REGISTERED}} for item in items]}
                if endpoint != "register":
                    raise AssertionError(endpoint)
                requests.append(len(items))
                return {"accepted": items}

        counts = final.run(conn, Fake(), [shop], max_register=45, per_period=50, period_day=1,
                           orders_since="2026-01-01", now=1800000000)
        self.assertEqual(requests, [40, 3])
        self.assertEqual(counts["registered"], 43)
        self.assertEqual(counts["quota_deferred"], 2)
        self.assertEqual(conn.execute("SELECT attempts FROM carrier_registrations").fetchone()[0], 43)

    def test_incomplete_listing_cannot_produce_a_spending_forecast(self):
        day = date(2026, 1, 1)
        for data in ({}, {"watches": [None]}, {"watches": [], "nextCursor": "again"}):
            with self.subTest(data=data), patch.object(api_usage, "api", return_value=data) as api:
                with self.assertRaises(ValueError):
                    api_usage.watched_numbers("sample", day, day)
                self.assertLessEqual(api.call_count, 2)

    def test_monthly_example_and_zero_overage_override(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "usage.db"
        with closing(db.connect(path)) as conn, conn:
            lastscanned.state_schema(conn)
        with patch.object(api_usage, "api", side_effect=[{"createdAt": "2026-01-01"}, {}]*2), \
                patch.object(api_usage, "watched_numbers", return_value=1002):
            first = api_usage.build("sample", path, date(2026, 1, 2), {})["providers"][0]
            self.assertEqual(first["projected_cost_usd"], 20.02)
            self.assertEqual(first["plan"]["growth_price_usd"], 99.99)
            custom = api_usage.build("sample", path, date(2026, 1, 2), {
                "LASTSCANNED_PLAN_PRICE_USD": "10", "LASTSCANNED_EXTRA_USD": "0"
            })["providers"][0]
            self.assertEqual(custom["projected_cost_usd"], 10)
            self.assertIn("estimate", operator_ui._quota_card(custom, False).lower())
