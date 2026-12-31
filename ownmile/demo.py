"""Fictional orders for the local demo. Dates are relative to today so the dashboard queues look alive."""
from datetime import datetime, timedelta, UTC

from ownmile.tracking.db import replace_order

_JOURNEY = ("info_received", "picked_up", "in_transit", "customs_processing", "customs_cleared",
            "in_transit", "out_for_delivery")
_PRODUCTS = (("Stoneware mug", "Sand"), ("Linen tea towel", "Olive"), ("Oak serving board", None),
             ("Wool throw", "Oatmeal"), ("Beeswax candle", "Large"))
# order, days since purchase, [(final status, scans so far, days since the last scan)]
_ORDERS = (
    ("1001", 9, (("out_for_delivery", 7, 0), ("delivery_failed", 7, 1))),
    ("1002", 12, (("available_for_pickup", 7, 2),)),
    ("1003", 6, (("in_transit", 3, 1),)),
    ("1004", 15, (("delivered", 7, 3),)),
    ("1005", 21, (("in_transit", 3, 10),)),
    ("1006", 7, (("info_received", 0, 0),)),
    ("1007", 11, (("exception", 4, 1),)),
    ("1008", 18, (("delivered", 7, 6),)),
    ("1009", 1, ()),
    ("1010", 25, (("return_in_progress", 7, 4),)),
    ("1011", 8, (("customs_processing", 4, 2),)),
    ("1012", 30, (("delivered", 7, 14),)),
)


def seed(conn, shop):
    now = datetime.now(UTC).replace(microsecond=0)
    with conn:
        for index, (name, age, parcels) in enumerate(_ORDERS):
            shipments = []
            for part, (status, scans, quiet) in enumerate(parcels):
                states = [*_JOURNEY[:scans]]
                if scans and states[-1] != status:
                    states.append(status)
                last = now - timedelta(days=quiet, hours=2 + index)
                step = (timedelta(days=age - quiet) - timedelta(hours=30)) / max(1, len(states))
                events = [{"time": (last - step * back).isoformat(), "status": state, "text": ""}
                          for back, state in zip(range(len(states) - 1, -1, -1), states)]
                title, variant = _PRODUCTS[(index + part) % len(_PRODUCTS)]
                shipments.append({"number": f"DEMO{name}{part + 1:02d}", "carrier": "Demo Post" if index % 3 else "Demo Express",
                                  "status": status, "events": events,
                                  "products": [{"title": title, "variant": variant, "quantity": 1}]})
            replace_order(conn, shop, f"demo-{name}", f"#{name}", "demo@example.test", shipments,
                          created_at=(now - timedelta(days=age)).date().isoformat())
