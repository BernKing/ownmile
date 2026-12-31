"""Lastscanned recovery and rate limits with a local worker and a simulated provider."""
import unittest
from unittest.mock import Mock, patch

from ownmile.providers import lastscanned as worker, lastscanned_webhook
from ownmile.tracking import db


class WatchRecovery(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        worker.state_schema(self.conn)

    def enroll(self, key, watch_id):
        number = f"DEMO-{key}"
        with self.conn:
            db.replace_order(self.conn, "sample.myshopify.com", str(key), f"#{key}", None,
                             [dict(number=number, carrier="4PX", status="in_transit")])
            worker.save_state(self.conn, dict(number=number, source_carrier="4PX"), watch_id, 0)

    def poll(self, client, now):
        with patch.object(worker.time, "time", return_value=now):
            return worker.run(self.conn, client, 10, 5, 50, 300, worker.CARRIERS)

    def test_bulk_rate_limit_defers_reads_without_losing_a_newer_callback(self):
        for i in range(4):
            self.enroll(i, f"wat_{i}")

        def limited(path):
            if path.startswith("/watches?"):
                lastscanned_webhook.wake(self.conn, "evt_new", "wat_1", "DEMO-1", 1001)
                raise worker.LastscannedError(429, retryable=True, wait=600)
            return dict(id=path.split("/")[-1], trackingNumber="DEMO-" + path[-1], carrier="4px")

        client = Mock(supports_bulk_poll=True)
        client.request.side_effect = limited
        counts = self.poll(client, 1000)
        self.assertEqual(client.request.call_count, 1)
        self.assertEqual(counts["poll_deferred"], 4)
        checks = self.conn.execute("SELECT next_check FROM lastscanned_tracking ORDER BY number")
        self.assertEqual([row[0] for row in checks], [1600, -1, 1600, 1600])

    def test_incomplete_listing_never_authorizes_a_second_watch(self):
        self.enroll(1, "")  # Previous creation may have succeeded but its response was lost.
        client = Mock(supports_bulk_poll=False)
        found = dict(id="wat_1", trackingNumber="DEMO-1", carrier="4px")
        for now, listing in [(1000, {"watches": [None]}), (2000, {"watches": [], "nextCursor": 7}),
                             (4000, {"watches": [found], "nextCursor": "again"})]:
            client.request.return_value = listing
            self.assertEqual(self.poll(client, now)["recovery_deferred"], 1)
            self.assertEqual(self.conn.execute("SELECT watch_id FROM lastscanned_tracking").fetchone()[0], "")
        client.request.side_effect = [{"watches": [found]}, {"watches": []}]
        self.assertEqual(self.poll(client, 8000)["recovered"], 1)
        self.assertEqual(self.conn.execute("SELECT watch_id FROM lastscanned_tracking").fetchone()[0], "wat_1")
        self.assertTrue(all(call.args[0].startswith("/watches?") for call in client.request.call_args_list))

    def test_broken_listing_still_uses_working_single_reads(self):
        for i in range(10):
            self.enroll(i, f"wat_{i}")

        def reply(path):
            if "?" in path:
                raise worker.LastscannedError(500, retryable=True)
            return dict(id=path.split("/")[-1], trackingNumber="DEMO-" + path[-1], carrier="4px")

        client = Mock(supports_bulk_poll=True)
        client.request.side_effect = reply
        self.assertEqual(self.poll(client, 1000)["polled"], 10)
        self.assertEqual(client.request.call_count, 11)

    def test_retry_exhaustion_on_both_paths_is_bounded_and_work_resumes(self):
        for i in range(10):
            self.enroll(i, f"wat_{i}")
        client = Mock(supports_bulk_poll=True)
        client.request.side_effect = worker.LastscannedError(500, retryable=True)
        self.assertEqual(self.poll(client, 1000)["poll_deferred"], 10)
        self.assertEqual(client.request.call_count, 4)
        checks = self.conn.execute("SELECT next_check FROM lastscanned_tracking ORDER BY number")
        self.assertEqual([row[0] for row in checks], [1300] * 3 + [1060] * 7)
        client.request.side_effect = None
        client.request.return_value = {"watches": [
            dict(id=f"wat_{i}", trackingNumber=f"DEMO-{i}", carrier="4px") for i in range(10)]}
        self.assertEqual(self.poll(client, 1300)["polled"], 10)
        self.assertEqual(client.request.call_count, 5)

    def test_single_rate_limit_uses_end_of_request_and_keeps_wakeup(self):
        for i in range(3):
            self.enroll(i, f"wat_{i}")
        client = Mock(supports_bulk_poll=True)

        def reply(path):
            lastscanned_webhook.wake(self.conn, "evt_new", "wat_2", "DEMO-2", 1010)
            raise worker.LastscannedError(429, retryable=True, wait=600)

        client.request.side_effect = reply
        with patch.object(worker.time, "time", side_effect=[1000, 1015]):
            counts = worker.run(self.conn, client, 10, 5, 50, 300, worker.CARRIERS)
        self.assertEqual(counts["poll_deferred"], 3)
        self.assertEqual(client.request.call_count, 1)
        checks = self.conn.execute("SELECT next_check FROM lastscanned_tracking ORDER BY number")
        self.assertEqual([row[0] for row in checks], [1615, 1615, -1])

    def test_three_bad_ids_cannot_permanently_starve_the_rest(self):
        for i in range(10):
            self.enroll(i, f"wat_{i}")

        def reply(path):
            if "?" in path or int(path[-1]) < 3:
                raise worker.LastscannedError(500, retryable=True)
            return dict(id=path.split("/")[-1], trackingNumber="DEMO-" + path[-1], carrier="4px")

        client = Mock(supports_bulk_poll=True)
        client.request.side_effect = reply
        self.assertEqual(self.poll(client, 1000)["polled"], 0)
        self.assertEqual(self.poll(client, 1900)["polled"], 7)
