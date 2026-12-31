"""Isolate connection state across requests on the same thread."""
import threading
import unittest
from unittest.mock import patch

from ownmile import app


class RequestStorage(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(app, "_DB_LOCAL", threading.local()))

    def tearDown(self):
        entry = getattr(app._DB_LOCAL, "conn_entry", None)
        if entry:
            entry[3].close()

    def test_pooled_connection_uses_the_current_request_timeout(self):
        with app._pooled_conn(":memory:", timeout=5) as first:
            self.assertEqual(first.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
        for seconds in (30, 5):
            with app._pooled_conn(":memory:", timeout=seconds) as conn:
                self.assertIs(conn, first)
                self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], seconds * 1000)

    def test_failed_request_cannot_leave_uncommitted_work_for_the_next_request(self):
        with self.assertRaisesRegex(ValueError, "render failed"):
            with app._pooled_conn(":memory:") as conn:
                conn.execute("INSERT INTO lookup_rate VALUES (1, 'client', 1)")
                raise ValueError("render failed")
        with app._pooled_conn(":memory:") as conn:
            self.assertFalse(conn.in_transaction)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM lookup_rate").fetchone()[0], 0)
