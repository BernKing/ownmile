"""One mismatched watch should not stop unrelated existing watches."""
from unittest import TestCase
from unittest.mock import Mock, patch

from ownmile.providers import lastscanned as worker
from ownmile.tracking import db


class WatchMismatch(TestCase):
    def test_quarantine_only_the_mismatched_response_and_skip_paid_work(self):
        shop = "sample.myshopify.com"
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        worker.state_schema(conn)
        with conn:
            for i in range(4):
                number = f"DEMO-{i}"
                db.replace_order(conn, shop, str(i), str(i), None, [dict(number=number, carrier="4PX")])
                if i < 3:
                    worker.save_state(conn, dict(number=number, source_carrier="4PX"), f"wat_{i}", 0)
        client = Mock(supports_bulk_poll=False)
        client.request.side_effect = [
            dict(id="wat_0", carrier="4px", trackingNumber="WRONG"),
            dict(id="wat_1", carrier="4px", trackingNumber="DEMO-1"),
            dict(id="wat_2", carrier="4px", trackingNumber="DEMO-2"),
        ]
        with patch.object(worker.time, "time", return_value=1000):
            counts = worker.run(conn, client, 10, 5, 50, 300, worker.CARRIERS)
        self.assertEqual(counts["watch_identity_mismatch"], 1)
        self.assertEqual(counts["polled"], 2)
        self.assertEqual(counts["creation_deferred"], 1)
        self.assertEqual(client.request.call_count, 3)
        row = conn.execute("SELECT watch_id, next_check, failures FROM lastscanned_tracking WHERE number='DEMO-0'")
        self.assertEqual(tuple(row.fetchone()), ("wat_0", 1300, 1))
        self.assertIsNone(conn.execute("SELECT * FROM notification_tracking_evidence").fetchone())
