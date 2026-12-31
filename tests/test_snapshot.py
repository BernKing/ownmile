"""Snapshot and restore contracts using disposable SQLite files."""
from contextlib import closing
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from ownmile.operations import tracker_backup
from ownmile.tracking import db


class Snapshot(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.directory / "source.db"
        with closing(db.connect(self.source)) as conn, conn:
            db.replace_order(conn, "example.myshopify.com", "1", "#1", None, [dict(number="DEMO-1")])

    def test_restore_refuses_old_sqlite_sidecars(self):
        previous = self.directory / "previous.db"
        shutil.copyfile(self.source, previous)
        with closing(db.connect(previous)) as writer:
            with writer:
                db.replace_order(writer, "example.myshopify.com", "1", "#1", None, [dict(number="OLD")])
            for suffix in ("-wal", "-shm", "-journal"):
                with self.subTest(suffix=suffix):
                    destination = self.directory / ("restore" + suffix + ".db")
                    old = Path(str(destination) + suffix)
                    content = Path(str(previous) + suffix).read_bytes() if suffix != "-journal" else b"old"
                    old.write_bytes(content)
                    with self.assertRaises(FileExistsError):
                        tracker_backup.copy_database(self.source, destination)
                    self.assertFalse(destination.exists())
                    self.assertEqual(old.read_bytes(), content)
        destination = self.directory / "fresh.db"
        tracker_backup.copy_database(self.source, destination)
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
        with closing(db.connect_readonly(destination)) as restored:
            self.assertEqual(restored.execute("SELECT number FROM shipments").fetchone()[0], "DEMO-1")

    def test_native_creation_keeps_database_and_wal_private(self):
        path = self.directory / "another.db"
        previous = os.umask(0o022)
        try:
            with closing(db.connect(path)) as conn:
                conn.execute("SELECT COUNT(*) FROM orders")
                for suffix in ("", "-wal", "-shm"):
                    file = Path(str(path) + suffix)
                    with self.subTest(suffix=suffix):
                        self.assertEqual(file.stat().st_mode & 0o077, 0)
        finally:
            os.umask(previous)
