"""Fixed windows on independent SQLite connections, without network requests."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from ownmile import app
from ownmile.tracking import db

SHOP = "sample.myshopify.com"


class LookupBudgets(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(tmp) / "fixture.db"
        self.conn = self.enterContext(closing(db.connect(self.path)))
        self.clock = self.enterContext(patch.object(app.time, "time", return_value=6000))

    def test_direct_dual_stack_peers_have_separate_ipv4_budgets(self):
        def spend(ip):
            return app.allowed_lookup(self.conn, {"REMOTE_ADDR": ip}, SHOP)

        with patch.object(app, "DIRECT_LOOKUPS_PER_MINUTE", 1):
            self.assertTrue(spend("::ffff:192.0.2.1"))
            self.assertTrue(spend("::ffff:192.0.2.2"))
            self.assertFalse(spend("192.0.2.1"))
            self.assertTrue(spend("2001:db8:1::1"))
            self.assertFalse(spend("2001:db8:1::2"))
            self.assertTrue(spend("2001:db8:2::1"))

    def test_zero_attempt_budget_does_not_allow_a_first_attempt(self):
        with patch.object(app, "PROXY_LOOKUPS_PER_MINUTE", 0):
            self.assertFalse(app.allowed_lookup(self.conn, {}, SHOP, proxied=True))

    def test_pruning_is_batched_and_continues_in_the_same_window(self):
        with self.conn:
            self.conn.executemany("INSERT INTO lookup_rate VALUES (1, ?, 1)", [(str(i),) for i in range(150)])
        env = {"REMOTE_ADDR": "127.0.0.1"}
        for n in (50, 0):
            self.assertTrue(app.allowed_lookup(self.conn, env, SHOP))
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM lookup_rate WHERE bucket=1").fetchone()[0], n)

    def test_pending_proxy_lookups_count_toward_the_miss_limit(self):
        def reserve(conn, identity):
            return app.allowed_lookup(conn, {}, SHOP, proxied=True, proxy_client=identity)

        with patch.object(app, "PROXY_MISSES_PER_MINUTE", 1), closing(db.connect(self.path)) as second:
            self.assertTrue(reserve(self.conn, "first"))
            self.assertFalse(reserve(second, "first"))
            self.assertTrue(reserve(second, "second"))
            self.clock.return_value += 60
            self.assertTrue(reserve(second, "first"))
            app._release_miss(self.conn, SHOP, "first", 100)
            self.assertFalse(reserve(second, "first"))

    def test_concurrent_requests_cannot_overspend_one_address(self):
        sync = threading.Barrier(6, timeout=5)

        def spend(_):
            with closing(db.connect(self.path, timeout=2)) as conn:
                sync.wait()
                return app.allowed_lookup(conn, {"REMOTE_ADDR": "127.0.0.1"}, SHOP)

        with patch.object(app, "DIRECT_LOOKUPS_PER_MINUTE", 3), ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(sum(pool.map(spend, range(6))), 3)
        self.clock.return_value += 60
        self.assertTrue(app.allowed_lookup(self.conn, {"REMOTE_ADDR": "127.0.0.1"}, SHOP))
