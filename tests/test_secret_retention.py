"""Only the managed installation stores a previous Shopify signing secret."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ownmile.operations import managed, onboarding
from ownmile.providers.http_pool import bounded_flock


class SecretRetention(unittest.TestCase):
    def test_expired_secret_is_removed_without_interfering_with_rotation(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = root / "store"
        active = store / "credentials.json"
        now = self.enterContext(patch.object(onboarding.time, "time", return_value=1000))
        self.enterContext(patch.object(managed, "ACTIVE", store))

        def rotate(i):
            ticket = str(i) * 48
            onboarding._write(root / ("pending-" + ticket), dict(entry={"shop": "example.myshopify.com"},
                                                                 client="test", secret=f"sample-{i}"))
            onboarding._apply(root, "start", ticket)

        rotate(1)
        rotate(2)
        now.return_value += 86399
        onboarding.expire(root)
        self.assertEqual(managed.proxy_secrets(), "sample-2,sample-1")
        now.return_value += 1
        self.assertEqual(managed.proxy_secrets(), "sample-2")
        # A concurrent rotation takes priority. The next cleanup must see the new deadline.
        with bounded_flock(store / ".credentials.lock", wait_seconds=0) as acquired:
            self.assertTrue(acquired)
            onboarding.expire(root)
            self.assertIn("previous_secret", json.loads(active.read_text()))
        rotate(3)
        onboarding.expire(root)
        self.assertEqual(managed.proxy_secrets(), "sample-3,sample-2")
        now.return_value += 86400
        with patch.object(onboarding, "_write", side_effect=OSError()), patch("builtins.print") as report:
            onboarding.expire(root)
            report.assert_called_once()
            self.assertEqual(managed.proxy_secrets(), "sample-3")
            self.assertIn("previous_secret", json.loads(active.read_text()))
        onboarding.expire(root)
        self.assertEqual(json.loads(active.read_text()), {"client": "test", "secret": "sample-3"})
        self.assertEqual(active.stat().st_mode & 0o777, 0o600)
        self.assertEqual(managed.proxy_secrets(), "sample-3")
