"""The scheduled import must verify the source of each page before committing it."""
import unittest
from unittest.mock import Mock

from ownmile.shopify_integration import shopify_sync as sync
from ownmile.tracking import db


class ImportIdentity(unittest.TestCase):
    def test_require_the_expected_shop_before_importing_orders(self):
        client = Mock(shop="sample.myshopify.com")
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        order = dict(id="gid://shopify/Order/1", name="#1", email=None, fulfillments=[])
        page = {"nodes": [order], "pageInfo": {"hasNextPage": False}}
        client.request.return_value = {"orders": page, "shop": {"myshopifyDomain": "other.myshopify.com"}}
        with self.assertRaisesRegex(sync.SyncError, "store"):
            sync.sync_shop(conn, client)
        self.assertIsNone(conn.execute("SELECT 1 FROM orders").fetchone())
        self.assertIsNone(conn.execute("SELECT 1 FROM shopify_sync_state").fetchone())
        self.assertIn("myshopifyDomain", client.request.call_args.args[0])
        client.request.return_value["shop"] = {"myshopifyDomain": client.shop}
        self.assertEqual(sync.sync_shop(conn, client, customer_accounts=True), (1, 0))
        self.assertIn("myshopifyDomain", client.request.call_args.args[0])
