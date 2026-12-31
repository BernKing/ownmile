"""Offline shop imports with late deliveries, stale search results and interrupted reads."""
from contextlib import closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ownmile.operations import tracking_health
from ownmile.providers.http_pool import HTTPStatusError
from ownmile.shopify_integration import integrations, shopify_sync as sync
from ownmile.tracking import db


SHOP = "sample-shop.myshopify.com"
OTHER = "other-shop.myshopify.com"
STAMP = "2026-01-03T10:00:00Z"


def page(nodes, cursor=None):
    return {"nodes": nodes, "pageInfo": {"hasNextPage": bool(cursor), "endCursor": cursor}}


def orders_response(orders):
    return {"shop": {"myshopifyDomain": SHOP}, "orders": orders}


def order(key, number=None):
    shipment = dict(id=f"gid://shopify/Fulfillment/{key}", status="SUCCESS", displayStatus="IN_TRANSIT",
                    updatedAt=STAMP, inTransitAt=None, deliveredAt=None, estimatedDeliveryAt=None,
                    trackingInfo=[dict(number=number or f"DEMO-{key}", company="Example")])
    return dict(id=f"gid://shopify/Order/{key}", name=f"#{key}", email="buyer@example.test",
                createdAt=STAMP, updatedAt=STAMP, fulfillments=[shipment])


class Store:
    shop = SHOP

    def __init__(self):
        self.calls = []

    def request(self, query, variables):
        self.calls.append(query.split()[1].split("(")[0])
        if query in (sync.ORDERS, sync.ORDERS_WITH_CUSTOMER):
            key = variables["query"].removeprefix("id:")
            return orders_response(page([order(key)]))
        ids = variables["ids"]
        if query == sync.EVENTS:
            return {"nodes": [dict(id=gid, events=page([dict(happenedAt=STAMP, status="IN_TRANSIT", message="")]))
                              for gid in ids]}
        if query == sync.PRODUCTS:
            return {"nodes": [dict(id=gid, updatedAt=STAMP, totalQuantity=1,
                                   fulfillmentLineItems=page([dict(id=gid, quantity=1,
                                       lineItem=dict(id=gid, title="Item " + gid.split("/")[-1]))]))
                              for gid in ids]}
        nodes = [order(gid.split("/")[-1]) for gid in reversed(ids)]
        if "customer { id }" in query:
            for node in nodes:
                node["customer"] = {"id": "gid://shopify/Customer/123"}
        return {"shop": {"myshopifyDomain": self.shop}, "nodes": nodes}


class QueuedImports(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.client = Store()

    def queue(self, count):
        for i in range(1, count + 1):
            integrations._record_delivery(self.conn, SHOP, str(i), f"delivery-{i}", 100)

    def test_batch_reads_keep_products_and_accounts_on_the_right_order(self):
        self.queue(100)
        integrations._record_delivery(self.conn, SHOP, "1", "delivery-1", 101)
        integrations._record_delivery(self.conn, OTHER, "1", "delivery-1", 100)
        self.assertEqual(sync.sync_queued(self.conn, self.client, 100, customer_accounts=True), (100, 100, 0))
        self.assertEqual(self.conn.execute("SELECT shop FROM shopify_order_queue").fetchone()[0], OTHER)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM shipment_summary WHERE scan_count=1").fetchone()[0], 100)
        self.assertEqual(db.shipment_products(self.conn, SHOP, "DEMO-17")[0]["title"], "Item 17")
        self.assertLessEqual(len(self.client.calls), 25)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM order_customer WHERE customer_id='123'").fetchone()[0], 100)

    def test_late_callback_uses_current_order_even_while_search_is_stale(self):
        self.queue(1)
        original = self.client.request

        def lagged(query, variables):
            if query == sync.ORDERS:
                return orders_response(page([order(1, "OLD-1")]))
            return original(query, variables)

        with patch.object(self.client, "request", side_effect=lagged):
            self.assertEqual(sync.sync_queued(self.conn, self.client), (1, 1, 0))
        self.assertEqual(self.conn.execute("SELECT number FROM parcels").fetchone()[0], "DEMO-1")

    def test_partial_response_and_newer_delivery_do_not_acknowledge_stale_work(self):
        self.queue(4)
        original = self.client.request

        def partial(query, variables):
            response = original(query, variables)
            if "shop" in response:
                response["nodes"] = [order(1), None, order(3), order(3), order(4)]
            if query == sync.EVENTS:
                integrations._record_delivery(self.conn, SHOP, "4", "new", 102)
            return response

        with patch.object(self.client, "request", side_effect=partial):
            self.assertEqual(sync.sync_queued(self.conn, self.client, clock=lambda: 101), (1, 1, 2))
        pending = self.conn.execute("SELECT order_id, generation, attempts, ready_at FROM shopify_order_queue ORDER BY 1")
        self.assertEqual(list(map(tuple, pending)), [("2", 1, 1, 161), ("3", 1, 1, 161), ("4", 2, 0, 102)])
        self.assertEqual(sync.sync_queued(self.conn, self.client, clock=lambda: 102), (1, 1, 0))
        self.assertEqual(sync.sync_queued(self.conn, self.client, clock=lambda: 161), (2, 2, 0))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM parcels").fetchone()[0], 4)

    def test_one_changed_fulfillment_does_not_block_the_rest(self):
        self.queue(20)
        original = self.client.request

        def partial(query, variables):
            result = original(query, variables)
            if query == sync.EVENTS:
                result["nodes"] = [node for node in result["nodes"] if not node["id"].endswith("/11")]
            return result

        with patch.object(self.client, "request", side_effect=partial):
            self.assertEqual(sync.sync_queued(self.conn, self.client), (19, 19, 1))
        self.assertEqual(self.conn.execute("SELECT order_id FROM shopify_order_queue").fetchone()[0], "11")
        self.assertLessEqual(len(self.client.calls), 5)

    def test_missing_event_batches_do_not_trigger_repeated_order_reads(self):
        self.queue(100)
        original = self.client.request

        def partial(query, variables):
            result = original(query, variables)
            if query == sync.EVENTS:
                result["nodes"] = []
            return result

        with patch.object(self.client, "request", side_effect=partial):
            self.assertEqual(sync.sync_queued(self.conn, self.client, 100), (0, 0, 100))
        self.assertLessEqual(len(self.client.calls), 10)

    def test_partial_product_result_preserves_the_whole_split_order(self):
        self.queue(2)
        original = self.client.request
        with self.conn:
            db.replace_order(self.conn, SHOP, order(1)["id"], "#1", None, [dict(number="PREVIOUS")])

        def partial(query, variables):
            result = original(query, variables)
            if "shop" in result or "orders" in result:
                for node in result.get("orders", result)["nodes"]:
                    if node["id"] == order(1)["id"]:
                        node["fulfillments"].extend(order(3)["fulfillments"])
            if query == sync.PRODUCTS:
                result["nodes"] = [node for node in result["nodes"] if not node["id"].endswith("/3")]
            return result

        with patch.object(self.client, "request", side_effect=partial):
            self.assertEqual(sync.sync_queued(self.conn, self.client), (1, 1, 1))
        self.assertEqual({row[0] for row in self.conn.execute("SELECT number FROM parcels")}, {"PREVIOUS", "DEMO-2"})
        self.assertEqual(self.conn.execute("SELECT order_id FROM shopify_order_queue").fetchone()[0], "1")
        self.assertLessEqual(len(self.client.calls), 3)

    def test_invalid_order_does_not_consume_its_delivery_or_stop_other_orders(self):
        self.queue(2)
        original = self.client.request

        def partial(query, variables):
            result = original(query, variables)
            if "shop" in result or "orders" in result:
                for node in result.get("orders", result)["nodes"]:
                    if node["id"] == order(1)["id"]:
                        node["name"] = None
            return result

        with patch.object(self.client, "request", side_effect=partial):
            self.assertEqual(sync.sync_queued(self.conn, self.client), (1, 1, 1))
        self.assertEqual(self.conn.execute("SELECT order_id FROM shopify_order_queue").fetchone()[0], "1")
        self.assertEqual(self.conn.execute("SELECT number FROM parcels").fetchone()[0], "DEMO-2")

    def test_throttled_child_reads_stop_after_the_client_retry_budget(self):
        self.queue(25)

        def reply(query, variables, read):
            if query == sync.EVENTS:
                return {"errors": [{"extensions": {"code": "THROTTLED"}}], "extensions": {"cost": None}}
            return {"data": self.client.request(query, variables)}

        with closing(sync.Shopify(SHOP, "sample")) as client, patch.object(client, "_http", side_effect=reply) as http, \
                patch.object(sync.time, "sleep") as sleep:
            self.assertEqual(sync.sync_queued(self.conn, client, clock=lambda: 100), (0, 0, 25))
            self.assertEqual(http.call_count, 5)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2, 4])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM orders").fetchone()[0], 0)

    def test_long_retry_after_defers_the_queue_without_more_requests(self):
        self.queue(25)
        error = HTTPStatusError(429, {"retry-after": "120"})
        with closing(sync.Shopify(SHOP, "sample")) as client, patch.object(client, "_http", side_effect=error) as http, \
                patch.object(sync.time, "sleep") as sleep:
            self.assertEqual(sync.sync_queued(self.conn, client, clock=lambda: 100), (0, 0, 25))
            self.assertEqual(http.call_count, 1)
            sleep.assert_not_called()
        self.assertEqual(self.conn.execute("SELECT min(ready_at) FROM shopify_order_queue").fetchone()[0], 220)


class IncrementalImports(unittest.TestCase):
    def test_bad_checkpoint_in_an_interrupted_import_cannot_break_the_next_run(self):
        first = order(1) | {"fulfillments": []}
        second = order(2) | {"fulfillments": [], "updatedAt": "incomplete"}
        replies = [orders_response(page([first], "a")),
                   orders_response(page([second], "b")), sync.SyncError("interrupted")]
        with closing(db.connect(":memory:")) as conn:
            client = Store()
            with patch.object(client, "request", side_effect=replies), self.assertRaises(sync.SyncError):
                sync.sync_shop(conn, client)
            self.assertEqual(conn.execute("SELECT synced_through FROM shopify_sync_state").fetchone()[0], STAMP)
            self.assertEqual(conn.execute("SELECT count(*) FROM orders").fetchone()[0], 1)
            with patch.object(client, "request", return_value=orders_response(page([first]))) as request:
                self.assertEqual(sync.sync_shop(conn, client), (1, 0))
                self.assertIn("updated_at:>='2026-01-03T09:50:00Z'", request.call_args.args[1]["query"])
            self.assertEqual(conn.execute("SELECT count(*) FROM orders").fetchone()[0], 1)

    def test_partial_page_cannot_advance_checkpoint_or_remove_a_parcel(self):
        for invalid in ({"nodes": {}}, {"nodes": [order(1) | {"fulfillments": {}}]},
                        {"pageInfo": {"hasNextPage": None}}, {"nodes": [order(1) | {"fulfillments": []}],
                                                             "pageInfo": {"hasNextPage": True, "endCursor": ""}}):
            with self.subTest(invalid=invalid), closing(db.connect(":memory:")) as conn:
                client = Store()
                with conn:
                    db.replace_order(conn, SHOP, order(1)["id"], "#1", None, [dict(number="PREVIOUS")])
                with patch.object(client, "request", return_value=orders_response(page([]) | invalid)), \
                        self.assertRaises(sync.SyncError):
                    sync.sync_shop(conn, client)
                self.assertIsNone(conn.execute("SELECT * FROM shopify_sync_state").fetchone())
                self.assertEqual(conn.execute("SELECT number FROM parcels").fetchone()[0], "PREVIOUS")

    def test_cyclic_timeline_and_duplicate_fulfillment_fail_before_commit(self):
        event = dict(id=order(1)["fulfillments"][0]["id"], events=page([]))
        scan = dict(happenedAt=STAMP, status="IN_TRANSIT", message="")
        for replies in ([{"nodes": [event, event]}],
                        [{"nodes": [event | {"events": page([scan], "a")}]},
                         {"fulfillment": {"events": page([scan], "b")}},
                         {"fulfillment": {"events": page([scan], "a")}}]):
            with self.subTest(replies=replies), closing(db.connect(":memory:")) as conn:
                client = Store()
                original = client.request

                def respond(query, variables, replies=replies, original=original):
                    if query == sync.ORDERS:
                        return orders_response(page([order(1)]))
                    if query == sync.PRODUCTS:
                        return original(query, variables)
                    return replies.pop(0)

                with patch.object(client, "request", side_effect=respond), self.assertRaises(sync.SyncError):
                    sync.sync_shop(conn, client)
                self.assertIsNone(conn.execute("SELECT * FROM orders").fetchone())


class FirstImportHealth(unittest.TestCase):
    def health(self, path, *args):
        with patch("sys.argv", ["health", "--db", str(path), *args]), redirect_stdout(StringIO()) as output, \
                patch("socket.getaddrinfo", side_effect=AssertionError("network access")):
            code = tracking_health.main()
        self.assertNotIn(SHOP, output.getvalue())
        self.assertNotIn(str(path), output.getvalue())
        return code, json.loads(output.getvalue())

    def test_missing_and_uninitialized_database_return_actionable_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "new.db"
            self.assertEqual(self.health(path), (1, {"error": "database_missing"}))
            self.assertFalse(path.exists())
            path.touch()
            self.assertEqual(self.health(path), (1, {"error": "database_unavailable"}))

    def test_shop_checkpoint_and_queue_are_local_and_independent(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(tracking_health.time, "time", return_value=5000):
            path = Path(tmp) / "tracker.db"
            with closing(db.connect(path)) as conn:
                self.assertEqual(self.health(path)[0], 0)
                code, data = self.health(path, "--shop", SHOP)
                self.assertEqual((code, data["shopify_sync"]["checkpoint"]), (1, "missing"))
                with patch.object(Store, "request", return_value=orders_response(page([]))):
                    sync.sync_shop(conn, Store())
                with conn:
                    conn.execute("UPDATE shopify_sync_state SET synced_through=datetime(4900,'unixepoch')")
                    db.replace_order(conn, SHOP, "1", "#1", None, [{"number": "LOCAL"}])
                    db.replace_order(conn, OTHER, "1", "#1", None, [{"number": "OTHER"}])
                integrations._record_delivery(conn, OTHER, "1", "old", 1)
                integrations._record_delivery(conn, SHOP, "1", "fresh", 4900)
                code, data = self.health(path, "--shop", SHOP)
                self.assertEqual(code, 0)
                self.assertEqual(data["shopify_sync"], dict(checkpoint="current", age_seconds=100, orders=1,
                                 shipments=1, orders_without_email=1, queued=1, retrying=0, overdue=0))
                with conn:
                    conn.execute("UPDATE shopify_order_queue SET attempts=2, ready_at=100 WHERE shop=?", (SHOP,))
                code, data = self.health(path, "--shop", SHOP)
                self.assertEqual((code, data["shopify_sync"]["overdue"], data["shopify_sync"]["retrying"]), (1, 1, 1))
                with conn:
                    conn.execute("UPDATE shopify_order_queue SET ready_at=5100")
                    conn.execute("UPDATE shopify_sync_state SET synced_through=datetime(100,'unixepoch')")
                code, data = self.health(path, "--shop", SHOP)
                self.assertEqual((code, data["shopify_sync"]["checkpoint"]), (1, "stale"))
