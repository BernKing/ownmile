"""Synthetic token expiry and provider failure. No credentials or network required."""
from contextlib import closing
import unittest
from unittest.mock import Mock, patch

from ownmile.providers.http_pool import HTTPStatusError
from ownmile.shopify_integration import shopify_sync as sync


class TokenRefresh(unittest.TestCase):
    def test_expired_token_is_replaced_once(self):
        for retry, expected in (({"data": {"ok": True}}, True), (HTTPStatusError(401, {}), False)):
            refresh = Mock(return_value="replacement")
            with self.subTest(success=expected), closing(sync.Shopify("sample.myshopify.com", "expired",
                                                                     token_refresh=refresh)) as client, \
                    patch.object(client, "_http", side_effect=[HTTPStatusError(401, {}), retry]) as http:
                if expected:
                    self.assertEqual(client.request("query", {}), {"ok": True})
                else:
                    with self.assertRaisesRegex(sync.SyncError, "401"):
                        client.request("query", {})
                self.assertEqual(http.call_count, 2)
                refresh.assert_called_once()

    def test_failed_renewal_is_a_normal_store_error(self):
        refresh = Mock(side_effect=RuntimeError("provider detail"))
        with closing(sync.Shopify("sample.myshopify.com", "expired", token_refresh=refresh)) as client, \
                patch.object(client, "_http", side_effect=HTTPStatusError(401, {})) as http:
            with self.assertRaisesRegex(sync.SyncError, "token refresh failed") as raised:
                client.request("query", {})
            self.assertNotIn("provider detail", str(raised.exception))
            http.assert_called_once()
            refresh.assert_called_once()
