"""Rehearse snapshot and restore with a fictional order and private temporary files."""
from contextlib import closing, redirect_stderr, redirect_stdout
import errno
from io import StringIO
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from ownmile.operations import tracker_backup as backup
from ownmile.storefront.customer_ui import _lookup
from ownmile.tracking import db


SHOP = "sample.myshopify.com"


class Backup(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.home / "db"
        self.copy = self.home / "snapshot"
        self.restored = self.home / "restored"
        with closing(db.connect(self.source)) as conn, conn:
            db.replace_order(conn, SHOP, "1", "#101", "buyer@example.test", [dict(number="DEMO-1")])

    def test_round_trip_reopens_without_overwriting_a_previous_restore(self):
        backup.copy_database(self.source, self.copy)
        backup.copy_database(self.copy, self.restored)
        self.assertEqual(self.restored.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(FileExistsError):
            backup.copy_database(self.source, self.restored)
        with closing(db.connect(self.restored)) as conn:
            rows = _lookup(conn, SHOP, "#101", "buyer@example.test")
            self.assertEqual([r["number"] for r in rows], ["DEMO-1"])

    def test_no_partial_publication_after_storage_failure_or_invalid_source(self):
        backup.copy_database(self.source, self.copy)
        original = self.copy.read_bytes()
        with patch.object(backup.os, "fsync", side_effect=OSError(errno.ENOSPC, "disk full")), \
                self.assertRaises(OSError):
            backup.copy_database(self.copy, self.restored)
        self.assertFalse(self.restored.exists())
        self.assertEqual(self.copy.read_bytes(), original)
        damaged = self.home / "damaged"
        damaged.write_bytes(b"unfinished snapshot")
        with self.assertRaises(sqlite3.DatabaseError):
            backup.copy_database(damaged, self.restored)
        self.assertFalse(self.restored.exists())

    def test_restore_never_reuses_old_sqlite_side_files(self):
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(suffix=suffix):
                target = self.home / ("restored" + suffix)
                old = target.with_name(target.name + suffix)
                old.write_bytes(b"old")
                with self.assertRaises(FileExistsError):
                    backup.copy_database(self.source, target)
                self.assertFalse(target.exists())
                self.assertEqual(old.read_bytes(), b"old")
                old.unlink()

    def test_stalled_backup_stops_and_a_later_attempt_can_succeed(self):
        def stalled(writer, *, progress=None, **options):
            if progress is None:
                self.fail("No limit on backup retries")
            progress(sqlite3.SQLITE_BUSY, 0, 0)
            progress(sqlite3.SQLITE_OK, 400, 656)  # Partial progress resets the deadline.
            progress(sqlite3.SQLITE_OK, 400, 656)
            progress(sqlite3.SQLITE_LOCKED, 400, 656)
            self.fail("A stalled backup must return control to the scheduler")

        with patch.object(backup, "monotonic", create=True, side_effect=[0, 60, 110, 125, 231]) as clock, \
                patch.object(backup, "connect_readonly") as reader:
            reader.return_value.backup.side_effect = stalled
            with self.assertRaises(TimeoutError):
                backup.copy_database(self.source, self.copy)
        self.assertEqual(clock.call_count, 5)
        self.assertFalse(self.copy.exists())
        backup.copy_database(self.source, self.copy)
        self.assertTrue(self.copy.is_file())

    def test_incompatible_databases_are_not_published_as_verified(self):
        for kind in ("missing tables", "newer schema"):
            with self.subTest(kind=kind):
                path = self.home / kind
                if kind == "missing tables":
                    with closing(sqlite3.connect(path)) as conn:
                        conn.execute("CREATE TABLE shipments(shop, number)")
                else:
                    with closing(db.connect(path)) as conn:
                        conn.execute("PRAGMA user_version=999")
                with self.assertRaises(sqlite3.DatabaseError):
                    backup.copy_database(path, self.home / (kind + "-copy"))
                self.assertFalse((self.home / (kind + "-copy")).exists())

    def test_failed_command_returns_an_error_without_logging_private_paths(self):
        missing = self.home / "missing"
        with patch("sys.argv", ["backup", str(missing), str(self.restored)]), \
                redirect_stderr(StringIO()) as errors, redirect_stdout(StringIO()) as output:
            self.assertEqual(backup.main(), 1)
        self.assertIn("FileNotFoundError", errors.getvalue())
        self.assertNotIn(str(self.home), errors.getvalue())
        self.assertFalse(output.getvalue())
