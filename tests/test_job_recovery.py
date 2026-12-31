"""One scheduler cycle with a disposable volume and no service requests."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ownmile.operations import managed


class JobRecovery(unittest.TestCase):
    def test_bad_job_history_cannot_stop_scheduled_imports_and_backups(self):
        for state in ("{", "[]", '{"sync_ok":null}', '{"sync_ok":9999999999,"backup_ok":9999999999}'):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                history = root / "jobs.json"
                history.write_text(state)
                (root / "store").mkdir()
                with patch.multiple(managed, ROOT=root, ACTIVE=root / "store", JOBS=history), \
                        patch.object(managed, "retention_days", return_value=None), \
                        patch.object(managed, "sync") as sync, patch.object(managed, "snapshot") as backup, \
                        patch.object(managed.time, "sleep", side_effect=StopIteration):
                    with self.assertRaises(StopIteration):
                        managed.jobs()
                    sync.assert_called_once()
                    backup.assert_called_once()
                    for key in ("sync", "backup"):
                        self.assertFalse(managed.read_jobs()[key + "_failed"])
                        self.assertGreater(managed.read_jobs()[key + "_ok"], 0)
