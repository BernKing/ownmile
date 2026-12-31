"""Requests on one worker may reuse a connection, but never an unfinished transaction."""
import threading
import unittest
from unittest.mock import patch

from ownmile import app


class RequestDatabase(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(app, "_DB_LOCAL", threading.local()))

    def tearDown(self):
        entry = getattr(app._DB_LOCAL, "conn_entry", None)
        if entry:
            entry[3].close()

    def test_interrupted_settings_change_is_rolled_back(self):
        with self.assertRaisesRegex(ValueError, "render failed"):
            with app._pooled_conn(":memory:") as conn:
                conn.execute("INSERT INTO shop_settings VALUES (?, ?)", ("sample.test", "{}"))
                raise ValueError("render failed")
        with app._pooled_conn(":memory:") as conn:
            self.assertFalse(conn.in_transaction)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM shop_settings").fetchone()[0], 0)

    def test_reads_and_settings_writes_keep_their_own_busy_timeout(self):
        with app._pooled_conn(":memory:", timeout=5) as first:
            self.assertEqual(first.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
        for seconds in (30, 5):
            with app._pooled_conn(":memory:", timeout=seconds) as conn:
                self.assertIs(conn, first)
                self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], seconds * 1000)
