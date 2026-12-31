"""The setup assistant owns its new files and discards failed writes."""
import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ownmile.operations import onboarding


class SetupFiles(unittest.TestCase):
    def test_failed_flush_discards_only_the_new_pending_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pending = root / "pending-example"
            with patch.object(os, "fsync", side_effect=OSError(errno.ENOSPC, "Disk full")), \
                    self.assertRaises(OSError):
                onboarding._write(pending, {"sample": True})
            self.assertFalse(pending.exists())
            onboarding._write(pending, {"sample": True})
            self.assertEqual(pending.stat().st_mode & 0o777, 0o600)
            self.assertEqual(pending.stat().st_uid, os.geteuid())
            with self.assertRaises(FileExistsError):
                onboarding._write(pending, {"sample": False})
            self.assertEqual(pending.read_text(), '{"sample": true}')
