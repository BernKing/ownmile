"""OAuth worker tests using generated placeholders and simulated responses."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ownmile.shopify_integration import oauth_token


class WorkerOAuth(unittest.TestCase):
    def setUp(self):
        self.cache = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.post = self.enterContext(patch.object(oauth_token._POOL, "request"))
        self.enterContext(patch.object(oauth_token.time, "sleep"))

    def read(self, credential):
        return oauth_token.get_token("example.myshopify.com", "sample", credential, cache_dir=self.cache)

    def test_provider_errors_do_not_echo_response_data(self):
        payload = {"access_token": "fixture", "expires_in": "DEMO-REFERENCE"}
        self.post.return_value = (200, {}, json.dumps(payload).encode())
        with self.assertRaises(RuntimeError) as caught:
            self.read("sample")
        self.assertNotIn("DEMO-REFERENCE", str(caught.exception))
        self.assertEqual(self.post.call_count, 3)
        self.assertFalse(list(self.cache.iterdir()))

    def test_rotated_credentials_do_not_share_cached_tokens(self):
        self.post.side_effect = [(200, {}, json.dumps({"access_token": f"sample-{i}"}).encode())
                                 for i in (1, 2)]
        self.assertEqual(self.read("first"), "sample-1")
        self.assertEqual(self.read("second"), "sample-2")
        self.assertEqual(self.read("second"), "sample-2")
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual([p.stat().st_mode & 0o777 for p in self.cache.iterdir()], [0o600, 0o600])
