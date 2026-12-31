"""A partial product refresh must not replace the previous local snapshot."""
from contextlib import closing, redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ownmile.shopify_integration import shopify_sync as sync, upsell_catalog as catalog
from tests.test_import import SHOP, page


def product(key):
    return dict(id=f"gid://shopify/Product/{key}", handle=f"product-{key}", title=f"Product {key}", status="ACTIVE",
                onlineStoreUrl="https://shop.example", featuredMedia={"preview": {"image": {
                    "url": "https://cdn.shopify.com/sample.jpg"}}},
                variants=page([dict(id=f"gid://shopify/ProductVariant/{key}", availableForSale=True, price="12.00")]))


class CatalogRefresh(unittest.TestCase):
    def test_large_catalog_adapts_to_rejected_query_cost_without_losing_references(self):
        sizes = []
        ids = [f"gid://shopify/Product/{key}" for key in range(1, 126)]

        def reply(query, variables, read):
            self.assertTrue(read)
            if "UpsellTrend" in query:
                return {"data": {"shop": {"currencyCode": "USD", "metafield": {"value": json.dumps(ids[:5])}}}}
            if "UpsellLists" in query:
                start = int(variables["after"] or 0)
                nodes = [dict(id=f"gid://shopify/Product/{i}", handle=f"product-{i}",
                              metafield={"value": json.dumps([ids[i % len(ids)]])})
                         for i in range(start + 1, start + 251)]
                return {"data": {"products": page(nodes, str(start + 250) if start < 2250 else None)}}
            self.assertEqual(query, catalog.DETAILS)
            sizes.append(len(variables["ids"]))
            if sizes[-1] > 12:
                return {"errors": [{"extensions": {"code": "MAX_COST_EXCEEDED"}}]}
            return {"data": {"nodes": [product(gid.split("/")[-1]) for gid in reversed(variables["ids"])]}}

        with closing(sync.Shopify(SHOP, "sample")) as client, patch.object(client, "_http", side_effect=reply):
            snapshot = catalog.build(client)
        self.assertEqual((len(snapshot["lists"]), len(snapshot["products"])), (2500, 125))
        self.assertEqual(snapshot["lists"]["product-2500"], ["product-1"])
        self.assertEqual(snapshot["trend"], [f"product-{i}" for i in range(1, 6)])
        self.assertLessEqual(len(sizes), 13)

    def test_partial_or_repeated_product_does_not_replace_snapshot(self):
        a, b = product(1), product(2)
        trend = {"shop": {"currencyCode": "USD", "metafield": {"value": json.dumps([a["id"], b["id"]])}}}
        with tempfile.TemporaryDirectory() as tmp, patch.object(os, "umask"), \
                patch.dict(os.environ, {"SHOPIFY_ADMIN_TOKEN": "sample"}, clear=True), \
                patch("sys.argv", ["upsell", "--shop", SHOP, "--dir", tmp]), redirect_stderr(StringIO()):
            target = Path(tmp) / f"{SHOP}.json"
            target.write_bytes(b"previous")
            for nodes in ([a], [a, a], [a, product(3)]):
                with self.subTest(nodes=nodes), patch.object(sync.Shopify, "request", side_effect=[
                        trend, {"products": page([])}, {"nodes": nodes}]):
                    self.assertEqual(catalog.main(), 1)
                    self.assertEqual(target.read_bytes(), b"previous")

    def test_cyclic_product_pages_stop_on_first_repeat(self):
        entry = dict(id="gid://shopify/Product/1", handle="sample")
        pages = [{"products": page([entry], cursor)} for cursor in ("a", "b", "a")]
        with closing(sync.Shopify(SHOP, "sample")) as client, patch.object(client, "request",
                side_effect=[{"shop": {"currencyCode": "USD"}}, *pages]), self.assertRaises(sync.SyncError):
            catalog.build(client)
