"""A partial recipient lookup must leave the entire notification batch available."""
from datetime import datetime, UTC
import unittest
from unittest.mock import Mock

from ownmile.operations import notifications
from ownmile.tracking import db


class DeliveryQueue(unittest.TestCase):
    def test_incomplete_or_ambiguous_recipient_batch_is_retried_intact(self):
        shop = "sample.myshopify.com"
        client, send = Mock(shop=shop), Mock(return_value=True)
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        notifications.enable(conn, shop, "klaviyo", ["delivered"])
        orders = []
        with conn:
            for i in (1, 2):
                gid, number = f"gid://shopify/Order/{i}", f"DEMO-{i}"
                db.replace_order(conn, shop, gid, f"#{i}", "test@example.test",
                                 [dict(number=number, status="in_transit")],
                                 created_at=datetime.now(UTC).date().isoformat())
                orders.append(dict(id=gid, name=f"#{i}", email="test@example.test", cancelledAt=None,
                                   fulfillments=[dict(status="SUCCESS", trackingInfo=[dict(number=number)])]))
            conn.execute("UPDATE shipments SET status='delivered'")
        batch = notifications.ready(conn, shop, "klaviyo")
        self.assertEqual(len(batch), 2)
        for nodes in (orders[:1], [orders[0]] * 2, [orders[0], {"id": "unexpected"}]):
            client.request.return_value = {"shop": {"myshopifyDomain": shop}, "nodes": nodes}
            with self.assertRaises(notifications.SyncError):
                notifications.deliver(conn, client, batch, "https://example.test", send)
            send.assert_not_called()
            self.assertEqual(notifications.ready(conn, shop, "klaviyo"), batch)
        # An explicit null slot really is an unavailable order.
        client.request.return_value["nodes"] = [orders[0], None]
        self.assertEqual(notifications.deliver(conn, client, batch, "https://example.test", send), (1, 1, 0))
        self.assertEqual(notifications.ready(conn, shop, "klaviyo"), [])
        send.assert_called_once()
