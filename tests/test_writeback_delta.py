"""The writeback re-reads only what changed. It must write exactly what a full sweep would, at the same run."""
from __future__ import annotations

from contextlib import closing
import contextlib
import copy
import datetime as dt
import io
import json
import os
from pathlib import Path
import random
import re
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from ownmile.shopify_integration import shopify_writeback as wb
from ownmile.tracking import db as tdb

SHOP = "shop-a.myshopify.com"
PAGE = "https://shop-a.example/apps/tracking"
START = 1_796_000_000
SCANS = ("info_received", "picked_up", "in_transit", "out_for_delivery", "available_for_pickup",
         "delivery_attempted", "delivered")


def iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    """A pretend Shopify store, its tracker database and a clock."""

    def __init__(self, folder, module=wb):
        self.wb, self.now, self.orders, self.writes, self.requests = module, START, {}, [], 0
        self.index_lag = self.pages = self.by_id = 0
        self.fail_write = self.no_access = None
        self.path = Path(folder) / "tracker.sqlite3"
        self.conn = tdb.connect(self.path)

    # What the store and the carriers do
    def order(self, key, number, *, service="MANUAL"):
        gid = f"gid://shopify/Order/{key}"
        self.orders[gid] = {"id": gid, "name": f"#{key}", "updatedAt": iso(self.now), "searchable": self.now, "fulfillments": [
            {"id": f"gid://shopify/Fulfillment/{key}", "status": "SUCCESS", "service": {"type": service},
             "trackingInfo": [{"number": number, "company": "CTT", "url": f"https://carrier.example/{number}"}],
             "events": {"nodes": []}}]}
        return gid

    def touch(self, gid):
        self.orders[gid].update(updatedAt=iso(self.now), searchable=self.now + self.index_lag)

    def sync(self):
        """What shopify_sync stores about these orders."""
        with self.conn:
            for gid, order in self.orders.items():
                tdb.replace_order(self.conn, SHOP, gid, order["name"], "a@example.test", [
                    {"number": i["number"], "carrier": "CTT", "status": "info_received", "events": []}
                    for f in order["fulfillments"] for i in f["trackingInfo"]])

    def scan(self, number, status, *, provider="lastscanned", late=0):
        with self.conn:
            row = self.conn.execute("SELECT events FROM shipments WHERE shop=? AND number=?", (SHOP, number)).fetchone()
            if row is None:
                return
            events = json.loads(row[0]) + [{"time": iso(self.now - late), "status": status, "text": status}]
            self.conn.execute("UPDATE shipments SET status=?, events=?, provider_updated=? WHERE shop=? AND number=?",
                              (status, json.dumps(events), self.now, SHOP, number))
        self.checked(number, provider)

    def checked(self, number, provider="lastscanned"):
        """A carrier check, with or without news."""
        with self.conn:
            self.conn.execute("""INSERT INTO notification_tracking_evidence
                SELECT shop, order_id, number, ?, 'x', ? FROM parcels WHERE shop=? AND number=?
                ON CONFLICT DO UPDATE SET checked_at=excluded.checked_at""", (provider, self.now, SHOP, number))

    def close(self):
        pass  # The worker closes the client after each run.

    # What the worker sees
    def request(self, query, variables):
        self.requests += 1
        if "WritebackShop" in query:
            return {"shop": {"myshopifyDomain": SHOP}}
        if "updated_at" in str(variables.get("query")):
            since = re.search(r">=(\S+)", variables["query"])[1]
            hits = sorted((o for o in self.orders.values() if o["updatedAt"] >= since and o["searchable"] <= self.now),
                          key=lambda o: (o["updatedAt"], o["id"]))
            at = int(variables["after"] or 0)
            self.pages += 1
            return {"orders": {"pageInfo": {"hasNextPage": at + 50 < len(hits), "endCursor": str(at + 50)},
                               "nodes": copy.deepcopy(hits[at:at + 50])}}
        if "ids" in variables:
            self.by_id += 1
            return {"nodes": [copy.deepcopy(self.orders.get(i)) for i in variables["ids"]]}
        kind = "tracking" if "info" in variables else "event"
        target = variables["id"] if kind == "tracking" else variables["event"]["fulfillmentId"]
        name = "fulfillmentTrackingInfoUpdate" if kind == "tracking" else "fulfillmentEventCreate"
        if target == self.no_access:
            return {name: {"userErrors": [{"field": None, "message": f"The app {self.wb.NO_ACCESS} order"}]}}
        lost, self.fail_write = self.fail_write, None
        if lost == "rejected":
            return {name: {"userErrors": [{"field": None, "message": "Invalid shipment"}]}}
        if lost == "refused":
            raise self.wb.SyncError("Shopify response unavailable")
        gid = target.replace("Fulfillment", "Order")
        fulfillment = self.orders[gid]["fulfillments"][0]
        if kind == "tracking":
            for info, url in zip(fulfillment["trackingInfo"], variables["info"]["urls"]):
                info["url"] = url
            self.writes.append((self.now, "tracking", target, *variables["info"]["urls"]))
        else:
            event = variables["event"]
            fulfillment["events"]["nodes"].append({"status": event["status"], "happenedAt": event["happenedAt"]})
            fulfillment["events"]["nodes"].sort(key=lambda e: e["happenedAt"], reverse=True)
            self.writes.append((self.now, "event", target, event["status"], event["happenedAt"]))
        self.touch(gid)
        if lost == "reply lost":
            raise self.wb.SyncError("Shopify response unavailable")
        if kind == "tracking":
            return {name: {"userErrors": [], "fulfillment": {"id": target}}}
        return {name: {"userErrors": [], "fulfillmentEvent": {"id": "event", "status": event["status"]}}}

    def run(self, *extra):
        """One timer run. Returns its report, or None when it failed."""
        world = self

        class Clock(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(world.now, tz)
        out = io.StringIO()
        argv = ["writeback", "--db", str(self.path), "--shop", SHOP, "--tracking-url", PAGE, "--live", *extra]
        with patch.object(self.wb, "Shopify", lambda *a, **k: self), patch.object(self.wb, "datetime", Clock), \
             patch.object(self.wb, "time", types.SimpleNamespace(time=lambda: self.now)), \
             patch.object(sys, "argv", argv), patch.dict(os.environ, {self.wb.token_env(SHOP): "t"}), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            if self.wb.main() and not out.getvalue():
                return None
        return json.loads(out.getvalue())


def live_through(module, seed, runs=60, lag=0):
    """The same random days for any version of the worker: orders, scans, edits, failures and refusals."""
    dice = random.Random(seed)  # noqa: S311 - repeatable fictional edits
    with tempfile.TemporaryDirectory() as folder:
        store = Store(folder, module)
        with closing(store.conn):
            for key in range(1, 41):
                store.order(key, f"TRK{key:04d}")
                store.orders[f"gid://shopify/Order/{key}"]["updatedAt"] = iso(START - dice.randrange(60) * 86400)
            store.sync()
            next_key = 41
            for step in range(runs):
                store.now += 300
                store.index_lag = dice.choice((0, 0, 0, lag))
                keys = [int(g.rsplit("/", 1)[1]) for g in store.orders]
                number = lambda k: store.orders[f"gid://shopify/Order/{k}"]["fulfillments"][0]["trackingInfo"][0]["number"]
                for _ in range(dice.randrange(3)):
                    store.scan(number(dice.choice(keys)), dice.choice(SCANS), late=dice.choice((0, 0, 3600)),
                               provider=dice.choice(("lastscanned",) * 4 + ("17track",)))
                if dice.random() < .2:
                    store.order(next_key, f"TRK{next_key:04d}", service=dice.choice(("MANUAL", "THIRD_PARTY")))
                    next_key += 1
                if dice.random() < .15:  # Someone edits the parcel in Shopify: another link, or another number.
                    gid = f"gid://shopify/Order/{dice.choice(keys)}"
                    info = store.orders[gid]["fulfillments"][0]["trackingInfo"][0]
                    info["url"] = "https://carrier.example/edited"
                    if dice.random() < .5:
                        info["number"] = f"NEW{step:04d}"
                    store.touch(gid)
                if step % 2:
                    store.sync()
                if step % 3 == 0:
                    store.checked(number(dice.choice(keys)))
                store.fail_write = dice.choice((None,) * 8 + ("refused", "reply lost"))
                store.no_access = f"gid://shopify/Fulfillment/{dice.choice(keys)}" if dice.random() < .2 else None
                store.run(*(("--max-writes", "2") if dice.random() < .2 else ()))
            store.fail_write = store.no_access = None
            for _ in range(6):
                store.now += 300
                store.sync()
                store.checked("TRK0001")
                store.run()
            return store.writes, store.requests


class WritebackDelta(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(folder.name)
        self.addCleanup(self.store.conn.close)
        for key in range(1, 131):
            self.store.order(key, f"TRK{key:04d}")
        self.store.sync()
        self.store.checked("TRK0001")
        for _ in range(5):
            if not self.store.run()["planned"]:
                break
        else:
            self.fail("Initial reconciliation did not finish")
        self.store.now += 3 * 3600  # Past the overlap, so the first writes are no longer re-read.
        self.store.checked("TRK0001")
        self.assertEqual(self.store.run()["sweep"], "delta")
        self.store.writes.clear()

    def carrier_check(self):
        """A check without news: enough to stop the next run from being skipped."""
        self.store.now += 1
        self.store.checked("TRK0001")

    def next_run(self, *extra):
        self.store.now += 300
        self.store.requests = self.store.pages = self.store.by_id = 0
        return self.store.run(*extra)

    def test_no_news_costs_two_requests(self):
        self.carrier_check()
        report = self.next_run()
        self.assertEqual((report["sweep"], self.store.requests, self.store.writes), ("delta", 2, []))
        self.assertTrue(self.next_run()["fast_skip"])
        self.assertEqual(self.store.requests, 0)

    def test_shopify_only_edit_does_not_wait_six_hours(self):
        store = self.store
        order = store.orders["gid://shopify/Order/1"]
        order["fulfillments"][0]["trackingInfo"][0]["url"] = "https://carrier.example/changed"
        store.touch(order["id"])
        store.now += wb.MAX_SKIP_SECONDS
        self.assertEqual(self.next_run()["tracking"], 1)

    def test_edited_number_waits_for_evidence_on_the_correct_order(self):
        store = self.store
        store.scan("TRK0007", "delivered")
        # A staff edit arrives in Shopify before the next import.
        order = store.orders["gid://shopify/Order/8"]
        order["fulfillments"][0]["trackingInfo"][0]["number"] = "TRK0007"
        store.touch(order["id"])
        self.next_run("--force")
        targets = [entry[2] for entry in store.writes if entry[1] == "event"]
        self.assertEqual(targets, ["gid://shopify/Fulfillment/7"])
        self.assertEqual([entry[2] for entry in store.writes if entry[1] == "tracking"],
                         ["gid://shopify/Fulfillment/8"])
        # Once the provider confirms both parcel links, a shared parcel is legitimate.
        store.sync()
        store.checked("TRK0007")
        store.writes.clear()
        self.next_run()
        self.assertEqual([entry[2] for entry in store.writes if entry[1] == "event"],
                         ["gid://shopify/Fulfillment/8"])

    def test_whole_fulfillment_waits_for_the_last_parcel(self):
        store = self.store
        items = store.orders["gid://shopify/Order/7"]["fulfillments"][0]["trackingInfo"]
        items.append({"number": "SECOND", "company": "CTT", "url": None})
        store.sync()
        store.scan("TRK0007", "delivered")
        report = self.next_run("--force")
        self.assertEqual((report["tracking"], report["event"]), (1, 0))
        self.assertEqual(store.writes[0][3:], (PAGE + "?nums=TRK0007", PAGE + "?nums=SECOND"))
        store.scan("SECOND", "in_transit")
        self.assertEqual(self.next_run()["event"], 0)
        store.scan("SECOND", "delivered")
        completed = iso(store.now)
        self.assertEqual(self.next_run()["event"], 1)
        self.assertEqual(store.writes[-1][3:], ("DELIVERED", completed))
        self.assertEqual(self.next_run("--force")["event"], 0)

    def test_refused_writes_consume_the_run_budget(self):
        for number in ("TRK0007", "TRK0008", "TRK0009"):
            self.store.scan(number, "in_transit")
        state = wb._watermark_path(self.store.path, SHOP)
        original = state.read_bytes()
        self.store.no_access = "gid://shopify/Fulfillment/7"
        with patch.object(wb, "apply", wraps=wb.apply) as write:
            result = self.next_run("--force", "--max-writes", "1")
        self.assertEqual(result["skipped_no_access"], 1)
        self.assertEqual(write.call_count, 1)
        self.assertEqual(state.read_bytes(), original)
        self.store.no_access = None
        self.assertEqual(self.next_run()["event"], 3)

    def test_partial_write_acknowledgements_stop_without_checkpointing(self):
        state = wb._watermark_path(self.store.path, SHOP)
        original = state.read_bytes()
        self.store.scan("TRK0007", "delivered")
        request = self.store.request

        def missing_event(query, variables):
            if "event" in variables:
                return {"fulfillmentEventCreate": {"userErrors": [], "fulfillmentEvent": None}}
            return request(query, variables)

        with patch.object(self.store, "request", missing_event):
            self.assertIsNone(self.next_run())
        self.assertEqual(state.read_bytes(), original)
        self.assertEqual(self.next_run()["event"], 1)

        def wrong_fulfillment(query, variables):
            if "info" in variables:
                return {"fulfillmentTrackingInfoUpdate": {"userErrors": [], "fulfillment": {"id": "other"}}}
            return request(query, variables)

        self.store.order(501, "DEMO-501")
        original = state.read_bytes()
        with patch.object(self.store, "request", wrong_fulfillment):
            self.assertIsNone(self.next_run("--force"))
        self.assertEqual(state.read_bytes(), original)
        self.assertEqual(self.next_run("--force")["tracking"], 1)

    def test_scheduled_writeback_keeps_order_details_out_of_logs(self):
        self.store.scan("TRK0007", "in_transit")
        self.store.scan("TRK0008", "in_transit")
        self.store.no_access = "gid://shopify/Fulfillment/8"
        report = self.next_run()
        self.assertEqual((report["event"], report["skipped_no_access"]), (1, 1))
        self.assertEqual(report["examples"], {})
        self.assertEqual(report["skipped_no_access_sample"], [])
        rejected = {"userErrors": [{"message": "invalid DEMO-REFERENCE"}]}
        with patch.object(self.store, "request", return_value={"fulfillmentEventCreate": rejected}):
            with self.assertRaises(wb.SyncError) as caught:
                wb.apply(self.store, "event", ("sample", {"status": "IN_TRANSIT"}))
        self.assertNotIn("DEMO-REFERENCE", str(caught.exception))

    def test_partial_writeback_reads_do_not_skip_pending_orders(self):
        store = self.store
        order = store.orders["gid://shopify/Order/7"]
        with patch.object(store, "request", return_value={"nodes": []}):
            with self.assertRaises(wb.SyncError):
                list(wb._orders_by_id(store, [order["id"]], wb.ORDER_FIELDS))
        with patch.object(store, "request", return_value={"nodes": [None]}):
            self.assertEqual(list(wb._orders_by_id(store, [order["id"]], wb.ORDER_FIELDS)), [])
        page = {"nodes": [order], "pageInfo": {"hasNextPage": True, "endCursor": "again"}}
        with patch.object(store, "request", return_value={"orders": page}) as read:
            with self.assertRaises(wb.SyncError):
                list(wb._orders_since(store, iso(store.now), wb.ORDER_FIELDS))
            self.assertEqual(read.call_count, 2)

    def test_real_changes_are_written_on_the_next_run(self):
        store = self.store
        store.scan("TRK0007", "in_transit")
        self.next_run()
        self.assertEqual([w[1:4] for w in store.writes], [("event", "gid://shopify/Fulfillment/7", "IN_TRANSIT")])
        # A new order, and one whose number was edited.
        store.writes.clear()
        store.order(500, "TRK0500")
        edited = store.orders["gid://shopify/Order/9"]["fulfillments"][0]["trackingInfo"][0]
        edited.update(number="TRK9999", url="https://carrier.example/TRK9999")
        store.touch("gid://shopify/Order/9")
        store.sync()
        self.next_run()
        self.assertEqual({w[3] for w in store.writes}, {f"{PAGE}?nums=TRK0500", f"{PAGE}?nums=TRK9999"})

    def test_a_scan_is_written_even_when_the_search_index_is_behind(self):
        self.store.orders["gid://shopify/Order/8"]["searchable"] = self.store.now + 86400
        self.store.scan("TRK0008", "in_transit")
        self.next_run()
        self.assertEqual(len(self.store.writes), 1)

    def test_a_failed_or_refused_write_is_tried_again(self):
        store = self.store
        store.scan("TRK0007", "in_transit")
        store.fail_write = "refused"
        self.assertIsNone(self.next_run())
        self.assertEqual(self.next_run()["event"], 1)
        store.scan("TRK0011", "in_transit")
        store.no_access = "gid://shopify/Fulfillment/11"
        self.assertEqual(self.next_run()["skipped_no_access"], 1)
        store.no_access = None
        store.now += 3 * 3600
        store.checked("TRK0002")
        self.assertEqual(self.next_run()["event"], 1)
        # The reply is lost after Shopify created the event: it must not be created twice.
        store.writes.clear()
        store.scan("TRK0012", "in_transit")
        store.fail_write = "reply lost"
        self.assertIsNone(self.next_run())
        self.next_run()
        self.assertEqual(len(store.writes), 1)

    def test_partial_refusal_does_not_checkpoint_or_repeat_other_writes(self):
        store = self.store
        state = wb._watermark_path(store.path, SHOP)
        previous = state.read_bytes()
        for number in ("TRK0007", "TRK0008"):
            store.scan(number, "in_transit", provider="17track")
        store.fail_write = "rejected"
        report = self.next_run()
        self.assertEqual((report["event"], report["rejected"]), (1, 1))
        self.assertEqual(state.read_bytes(), previous)
        self.assertEqual(self.next_run()["event"], 1)
        self.assertEqual(len({w[2] for w in store.writes}), 2)

    def test_links_only_never_adds_events_and_switching_back_reconciles(self):
        self.store.scan("TRK0009", "in_transit")
        self.assertEqual(self.next_run("--tracking-only")["sweep"], "full")
        self.assertEqual(self.store.writes, [])
        self.assertEqual(self.next_run()["event"], 1)

    def test_everything_is_checked_again_when_it_must_be(self):
        store = self.store
        state = wb._watermark_path(store.path, SHOP)
        good = json.loads(state.read_text())
        for change in ({"rules": "old"}, {"orders": None}, {"read_ts": store.now + 9999}, {"days": 1},
                       {"sweep_ts": store.now - 6 * 3600}):
            state.write_text(json.dumps(good | change))
            self.assertEqual(self.next_run()["sweep"], "full", change)
        state.write_text("{")
        self.assertEqual(self.next_run()["sweep"], "full")
        self.assertEqual(self.next_run("--force")["sweep"], "full")

    def test_orders_outside_the_window_stay_untouched(self):
        self.store.orders["gid://shopify/Order/5"]["updatedAt"] = iso(self.store.now - 46 * 86400)
        self.store.scan("TRK0005", "in_transit")
        self.next_run()
        self.assertEqual(self.store.writes, [])

    def test_an_order_edited_while_pages_are_read_keeps_only_its_newest_copy(self):
        old = self.store.orders["gid://shopify/Order/3"]
        new = copy.deepcopy(old) | {"updatedAt": iso(self.store.now)}
        new["fulfillments"][0]["trackingInfo"][0]["number"] = "CORRECTED"
        with patch.object(wb, "_orders_since", return_value=[old, new, old]):
            self.assertEqual([f["trackingInfo"][0]["number"] for f in wb.fulfillments(None, 45)], ["CORRECTED"])

    def test_a_failed_partial_read_becomes_a_full_sweep_in_the_same_run(self):
        self.store.scan("TRK0007", "in_transit")
        with patch.object(wb, "_orders_by_id", lambda client, ids, fields: self.fail_read() if ids else ()):
            report = self.next_run()
        self.assertEqual((report["sweep"], report["event"]), ("full", 1))

    @staticmethod
    def fail_read():
        raise wb.SyncError("Shopify HTTP 500")

    def test_many_changed_orders_are_all_written_and_too_many_mean_a_full_sweep(self):
        store = self.store
        for key in range(1, 121):
            store.scan(f"TRK{key:04d}", "in_transit")
        self.assertEqual(self.next_run("--max-writes", "500")["event"], 120)
        with patch.object(wb, "MAX_DELTA_ORDERS", 5):
            for key in range(1, 7):
                store.scan(f"TRK{key:04d}", "out_for_delivery")
            self.assertEqual(self.next_run()["sweep"], "full")

    def test_an_edit_that_the_search_index_shows_an_hour_late_is_still_caught(self):
        store = self.store
        store.orders["gid://shopify/Order/9"]["fulfillments"][0]["trackingInfo"][0]["url"] = "https://carrier.example/x"
        store.index_lag = 3600
        store.touch("gid://shopify/Order/9")
        for _ in range(13):  # Each run reads, sees nothing yet, and moves its mark forward.
            self.carrier_check()
            self.assertEqual(self.next_run()["sweep"], "delta")
        self.assertEqual([w[1] for w in store.writes], ["tracking"])

    def test_an_edit_during_the_read_is_caught_next_run(self):
        store, request = self.store, self.store.request

        def slow(query, variables):
            result = request(query, variables)
            if "updated_at" in str(variables.get("query")):  # The answer is on its way when the store edits the link.
                store.now += 3 * 3600
                store.orders["gid://shopify/Order/9"]["fulfillments"][0]["trackingInfo"][0]["url"] = "https://carrier.example/x"
                store.touch("gid://shopify/Order/9")
                store.now += 3 * 3600 - 600
            return result
        self.carrier_check()
        with patch.object(store, "request", slow), patch.object(wb, "SWEEP_INTERVAL_SECONDS", 10 ** 6):
            self.next_run()
        self.carrier_check()
        with patch.object(wb, "SWEEP_INTERVAL_SECONDS", 10 ** 6):
            self.assertEqual(self.next_run()["sweep"], "delta")
        self.assertEqual(len(store.writes), 1)

    def test_partial_runs_do_not_postpone_the_full_sweep(self):
        sweeps = []
        for _ in range(80):
            self.carrier_check()
            sweeps.append(self.next_run()["sweep"])
        self.assertEqual(sweeps.count("full"), 1)

    def test_every_refused_third_party_order_is_tried_again(self):
        store = self.store
        for key in (601, 602):
            store.order(key, f"TRK0{key}", service="THIRD_PARTY")
        store.sync()
        store.now += 3 * 3600  # Too old for the overlap to bring them back.
        store.no_access = "gid://shopify/Fulfillment/601"
        self.assertEqual(self.next_run()["skipped_no_access"], 2)  # The second one is skipped without asking.
        store.no_access = None
        store.now += 3 * 3600
        self.carrier_check()
        self.assertEqual(self.next_run()["tracking"], 2)

    def test_state_files_work_across_versions(self):
        state = wb._watermark_path(self.store.path, SHOP)
        now = json.loads(state.read_text())
        self.assertLessEqual({"fingerprint", "sweep_ts", "tracking_only", "days"}, set(now))  # What older versions read.
        state.write_text(json.dumps({k: now[k] for k in ("fingerprint", "sweep_ts", "tracking_only", "days")}))
        self.assertEqual(self.next_run()["sweep"], "full")
        self.store.scan("TRK0007", "in_transit")
        report = self.next_run()
        self.assertEqual((report["sweep"], report["event"]), ("delta", 1))

    def test_the_customer_language_is_read_in_both_kinds_of_run(self):
        for query in (wb.ORDERS_BY_DATE, wb.ORDERS_BY_ID):
            self.assertIn("customerLocale", query % wb.LOCALIZED_ORDER_FIELDS)

    def test_same_writes_as_a_full_sweep_every_time(self):
        # Compare the same schedule, including skips. Replace only the Shopify read.
        read = wb.orders

        def read_all(client, days, fields, delta):
            return read(client, days, fields)

        for seed in range(8):
            delta, _ = live_through(wb, seed)
            with patch.object(wb, "orders", read_all):
                full, _ = live_through(wb, seed)
            self.assertEqual(delta, full, f"seed {seed}")
            self.assertGreater(len(full), 20)


if __name__ == "__main__":
    unittest.main()
