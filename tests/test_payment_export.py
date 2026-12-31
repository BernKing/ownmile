"""The payment export follows the requested record limit and the dashboard CSV conventions."""
from contextlib import closing
import csv
import errno
from datetime import datetime, UTC
from pathlib import Path
import tempfile
import unittest

from ownmile.shopify_integration import payment_sync
from ownmile.tracking import db


class PaymentExport(unittest.TestCase):
    def test_limit_zero_has_no_pending_parcels(self):
        shop = "sample.myshopify.com"
        with closing(db.connect(":memory:")) as conn:
            today = datetime.now(UTC).date().isoformat()
            with conn:
                db.replace_order(conn, shop, "1", "#1", "demo@example.test",
                                 [dict(number="DEMO", status="delivered")], created_at=today)
                conn.execute("INSERT INTO notification_tracking_evidence VALUES (?,?,?,?,?,?)",
                             (shop, "1", "DEMO", "lastscanned", "delivered", 1))
            self.assertEqual(len(payment_sync.pending_records(conn, shop, limit=1)), 1)
            self.assertEqual(len(payment_sync.pending_records(conn, shop, limit=0)), 0)

    def test_csv_uses_the_dashboard_text_policy_in_all_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "pending.csv"
            cells = ("  +North", "＠West", "\nExpress", "Regular, 2", "Parcel 3")
            records = [dict.fromkeys(payment_sync.FIELDS, cell) for cell in cells]
            payment_sync._write_csv(output, records)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            with output.open(encoding="utf-8", newline="") as stream:
                rows = list(csv.DictReader(stream))
            expected = ["'  +North", "'＠West", "'\nExpress", "Regular, 2", "Parcel 3"]
            for field in payment_sync.FIELDS:
                self.assertEqual([row[field] for row in rows], expected)

    def test_interrupted_csv_does_not_publish_partial_rows_or_replace_an_export(self):
        def interrupted():
            yield dict.fromkeys(payment_sync.FIELDS, "sample")
            raise OSError(errno.ENOSPC, "No space left on device")

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "pending.csv"
            with self.assertRaises(OSError) as exc:
                payment_sync._write_csv(output, interrupted())
            self.assertEqual(exc.exception.errno, errno.ENOSPC)
            self.assertEqual(list(output.parent.iterdir()), [])
            payment_sync._write_csv(output, [dict.fromkeys(payment_sync.FIELDS, "complete")])
            saved = output.read_bytes()
            with self.assertRaises(FileExistsError):
                payment_sync._write_csv(output, [])
            self.assertEqual(output.read_bytes(), saved)
