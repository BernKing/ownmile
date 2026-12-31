"""Erasure must stop at the store boundary and preserve shared deliveries."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from ownmile.operations import retention
from ownmile.storefront import feedback
from ownmile.tracking import db


class Retention(unittest.TestCase):
    def test_scoped_removal_preserves_undated_and_other_store_orders(self):
        shop = "sample-a.myshopify.com"
        other = "sample-b.myshopify.com"
        with tempfile.TemporaryDirectory() as tmp, closing(db.connect(Path(tmp) / "store.db")) as conn:
            for domain, order, created in ((shop, 1, "2000-01-01"), (shop, 2, None), (other, 3, "2000-01-01")):
                with conn:
                    db.replace_order(conn, domain, str(order), f"#{order}", "demo@example.test", [
                        dict(number="DEMO-1", status="delivered", events=[
                            dict(time="2000-01-02", status="delivered")])], created_at=created)
            for domain in (shop, other):
                self.assertTrue(feedback.record(conn, domain, "DEMO-1", 5))
            selected = retention.matching(conn, shop=shop, older_than=30)
            self.assertEqual(selected, [(shop, "1")])
            self.assertEqual(retention.delete(conn, selected), 0)
            self.assertEqual(feedback.existing_rating(conn, shop, "DEMO-1"), 5)
            self.assertEqual(retention.delete(conn, retention.matching(conn, shop=shop, order="#2")), 1)
            self.assertIsNone(feedback.existing_rating(conn, shop, "DEMO-1"))
            self.assertEqual(feedback.existing_rating(conn, other, "DEMO-1"), 5)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 1)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_busy_wal_is_reported_even_after_the_deletion_commits(self):
        shop = "sample.myshopify.com"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "store.db"
            wal = Path(str(path) + "-wal")
            with closing(db.connect(path)) as writer, closing(db.connect_readonly(path)) as reader:
                writer.execute("PRAGMA busy_timeout=1")
                with writer:
                    db.replace_order(writer, shop, "1", "#1", None, [dict(number="DEMO-OLD")])
                reader.execute("BEGIN")
                self.assertEqual(reader.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 1)
                with self.assertRaisesRegex(sqlite3.OperationalError, "WAL"):
                    retention.delete(writer, [(shop, "1")])
                self.assertEqual(writer.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)
                self.assertEqual(reader.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 1)
                self.assertGreater(wal.stat().st_size, 0)
                reader.rollback()
                self.assertEqual(retention.delete(writer, []), 0)
                self.assertEqual(wal.stat().st_size, 0)

    def test_one_order_request_cannot_erase_two_normalized_names(self):
        shop = "sample.myshopify.com"
        with closing(db.connect(":memory:")) as conn:
            for key, name in (("1", "#AB12"), ("2", "ab12")):
                with conn:
                    db.replace_order(conn, shop, key, name, None, [dict(number="DEMO-" + key)])
            with self.assertRaisesRegex(ValueError, "ambiguous"):
                retention.matching(conn, shop=shop, order="#AB12")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 2)
