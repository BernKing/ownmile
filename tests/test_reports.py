"""Public estimates require recent observations, and carrier checks include unknown statuses."""
from contextlib import closing
from datetime import date, datetime, UTC
import unittest

from ownmile.operations import alerts, operator_ui, tracking_analytics, tracking_health
from ownmile.providers import lastscanned
from ownmile.shopify_integration import payment_sync
from ownmile.tracking import db

SHOP = "sample.myshopify.com"


class Reports(unittest.TestCase):
    def test_shared_parcel_counts_once_in_overdue_alerts(self):
        now = int(datetime(2026, 12, 10, tzinfo=UTC).timestamp())
        with closing(db.connect(":memory:")) as conn:
            for day in (1, 2):
                db.replace_order(conn, SHOP, str(day), f"#{day}", "test@example.test",
                                 [dict(number="SHARED", status="pending")], created_at=f"2026-12-0{day}")
            rows = alerts.detect_anomalies(conn, SHOP, now=now)
            (payload, included), = alerts.messages(SHOP, rows)
            self.assertEqual(len(included), 1)
            self.assertEqual(payload["by_type"], {"handling_overdue": 1})
            self.assertEqual(payload["alerts"][0]["orders"], ["1", "2"])

    def test_casefolded_filters_find_the_same_parcel_in_list_and_csv(self):
        stores = {"a": (SHOP, "Shop A")}
        with closing(db.connect(":memory:")) as conn:
            with conn:
                db.replace_order(conn, SHOP, "1", "#1", "test@example.test", [
                    dict(number="PKG-Straße", carrier="Straße"), dict(number="OTHER", carrier="Post")])
            for field in ("carrier", "ref"):
                for value in ("Straße", "STRASSE"):
                    with self.subTest(field=field, value=value):
                        query = {field: [value]}
                        rows = list(operator_ui.export_chunks(conn, stores, "a", query))
                        self.assertEqual(len(rows), 2)
                        self.assertIn("PKG-Straße", rows[1])
                        page = operator_ui.render(conn, stores, "shipments/a", query)[1]
                        self.assertIn("PKG-Straße", page)
                        self.assertNotIn("OTHER", page)

    def test_empty_payment_budget_exports_nothing(self):
        with closing(db.connect(":memory:")) as conn:
            with conn:
                db.replace_order(conn, SHOP, "1", "#1", None, [dict(number="DEMO-1", status="delivered")],
                                 created_at=date.today().isoformat())
                conn.execute("INSERT INTO notification_tracking_evidence VALUES (?,?,?,?,?,?)",
                             (SHOP, "1", "DEMO-1", "lastscanned", "delivered", 1))
            for limit in (0, -1):
                with self.subTest(limit=limit):
                    records = payment_sync.pending_records(conn, SHOP, limit=limit)
                    self.assertEqual(records, [])
                    self.assertEqual(payment_sync.mark_synced(conn, records), 0)
            self.assertEqual(len(payment_sync.pending_records(conn, SHOP, limit=1)), 1)

    def test_shared_parcel_produces_one_handling_alert(self):
        with closing(db.connect(":memory:")) as conn:
            for day in (1, 2):
                db.replace_order(conn, SHOP, str(day), f"#{day}", None,
                                 [dict(number="SHARED", status="pending")], created_at=f"2026-12-0{day}")
            rows = alerts.detect_anomalies(conn, SHOP, now=1796860800)
            self.assertEqual([(r["alert_type"], r["orders"]) for r in rows], [("handling_overdue", ["1", "2"])])

    def test_hash_reference_limits_shipments_and_csv_to_the_exact_order(self):
        stores = {"demo": (SHOP, "Example")}
        with closing(db.connect(":memory:")) as conn:
            for name, numbers in (("1001", ["SPLIT-A", "SPLIT-B"]), ("1010", ["DEMO101001"]), ("10010", ["OTHER"])):
                db.replace_order(conn, SHOP, name, "#" + name, "test@example.test",
                                 [dict(number=n) for n in numbers])
            for section in ("shipments", "export"):
                with self.subTest(section=section):
                    def search(ref, section=section):
                        return operator_ui.render(conn, stores, section + "/demo", {"ref": [ref]})[1]

                    result = search("#1001")
                    self.assertIn("SPLIT-A", result)
                    self.assertIn("SPLIT-B", result)
                    self.assertNotIn("DEMO101001", result)
                    self.assertNotIn("OTHER", result)
                    self.assertNotIn("SPLIT-A", search("#100"))
                    self.assertIn("DEMO101001", search("1001"))
                    self.assertIn("OTHER", search("1001"))

    def test_missing_status_does_not_hide_overdue_watches(self):
        now = 1800000000
        with closing(db.connect(":memory:")) as conn:
            lastscanned.state_schema(conn)
            with conn:
                db.replace_order(conn, SHOP, "1", "#1", "test@example.test", [
                    dict(number="DEMO-1"), dict(number="DEMO-2", events=[{"time": "2026-01-01"}])])
                conn.execute("UPDATE shipments SET status=NULL")
                lastscanned.save_state(conn, dict(number="DEMO-1", source_carrier=""), "wat_demo", now-3600)
            result = tracking_health.report(conn, now)
            self.assertEqual(result["lastscanned_tracking"]["overdue_jobs"], 1)
            self.assertEqual(result["open_parcels_without_dated_scan"], 1)
            self.assertEqual(result["open_parcels_with_old_last_scan"], 1)
            self.assertEqual(result["open_parcels_without_local_provider_enrollment"], 1)

    def test_delivery_window_requires_distinct_recent_door_to_door_samples(self):
        today = date(2026, 12, 10)
        for year, dated, distinct, expected in ((2020, True, True, None), (2026, False, True, None),
                                                (2026, True, False, None), (2026, True, True, (4, 4))):
            with self.subTest(year=year, dated=dated, distinct=distinct), closing(db.connect(":memory:")) as conn:
                for i in range(20):
                    minute = i if distinct else 0
                    events = [dict(time=f"{year}-12-{day:02}T00:{minute:02}:00Z", status=status)
                              for day, status in ((3, "in_transit"), (5, "delivered"))]
                    db.replace_order(conn, SHOP, str(i), f"#{i}", "test@example.test",
                                     [dict(number=f"TRK{i}", status="delivered", events=events)],
                                     created_at=f"{year}-12-01" if dated else None)
                self.assertEqual(tracking_analytics.store_delivery_window(conn, SHOP, today=today), expected)
                html = tracking_analytics._render(conn, {"a": (SHOP, "Shop A")}, "a", {}, today=today)
                self.assertIn("First scan to delivery · 20 samples", html)
