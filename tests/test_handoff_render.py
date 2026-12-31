"""One query per authorized parcel even when both route and details are enabled."""
from unittest import TestCase
from unittest.mock import patch

from ownmile.storefront import customer_ui
from ownmile.tracking import db


class HandoffRender(TestCase):
    def test_handoff_is_never_reused_across_requests_or_shops(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        shops = ("sample-a.myshopify.com", "sample-b.myshopify.com")
        with conn:
            for i, shop in enumerate(shops):
                db.replace_order(conn, shop, "1", "#1", None, [
                    dict(number="DEMO-10000", products=[dict(title="Private item", quantity=1)])])
                conn.execute("INSERT INTO shipment_last_mile VALUES(?,?,?,?)", (shop, "DEMO-10000", "CTT", str(4444+i)))
        for details, route in ((True, True), (False, True), (True, False), (False, False)):
            settings = dict(show_details=details, show_route_visual=route)
            for i, shop in enumerate(shops):
                with patch.object(customer_ui, "get_settings", return_value=settings), patch.object(
                    customer_ui.last_mile, "details", wraps=customer_ui.last_mile.details
                ) as read:
                    html = customer_ui.render(conn, shop, "Example", "en", "en", tracking_ref="DEMO-10000")
                    self.assertEqual(read.call_count, int(details or route))
                    self.assertNotIn("Private item", html)
                    self.assertNotIn(f"•••• {4445-i}", html)
                    self.assertEqual(f"•••• {4444+i}" in html, details)
