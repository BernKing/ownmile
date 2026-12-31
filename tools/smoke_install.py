"""Run outside the checkout against an installed wheel. Uses only synthetic data."""
from base64 import b64encode
from contextlib import closing
from io import BytesIO
import hmac
import os
from pathlib import Path
import re
import secrets
import tempfile
import time
from unittest.mock import patch
from urllib.parse import urlencode


def split_order(status, domain):
    """Two fulfillment records, one of which changes on the second import."""
    from ownmile.shopify_integration import shopify_sync as api
    stamp = "2026-01-03T10:00:00Z" if status == "DELIVERED" else "2026-01-02T10:00:00Z"
    parcels = {
        f"gid://shopify/Fulfillment/{i}": (f"DEMO-{i}", title, status if i == 1 else "IN_TRANSIT")
        for i, title in enumerate(("Stoneware mug", "Linen towel"), 1)
    }

    def page(records):
        return {"nodes": list(records), "pageInfo": {"hasNextPage": False}}

    def reply(query, variables):
        if query == api.ORDERS:
            shipments = [dict(id=gid, status="SUCCESS", displayStatus=state, updatedAt=stamp,
                              inTransitAt=None, deliveredAt=None, estimatedDeliveryAt=None,
                              trackingInfo=[dict(company="Demo Post", number=number)])
                         for gid, (number, _, state) in parcels.items()]
            return {"shop": {"myshopifyDomain": domain},
                    "orders": page([dict(id="gid://shopify/Order/1", name="#1001", email="buyer@example.test",
                                         createdAt="2026-01-01T10:00:00Z", updatedAt=stamp, fulfillments=shipments)])}
        if query == api.EVENTS:
            return {"nodes": [dict(id=gid, events=page([dict(happenedAt=stamp, status=parcels[gid][2], message="")]))
                              for gid in variables["ids"]]}
        if query == api.PRODUCTS:
            return {"nodes": [dict(id=gid, updatedAt=stamp, totalQuantity=1,
                                   fulfillmentLineItems=page([dict(id=gid, quantity=1,
                                       lineItem=dict(id=gid, title=parcels[gid][1]))]))
                              for gid in variables["ids"]]}
        raise AssertionError("Unexpected Shopify operation")
    return reply


def exercise(root):
    password, secret = secrets.token_hex(24), secrets.token_hex(24)
    host = "tracker.example.test"
    os.environ.update(TRACKER_OPERATOR_PASSWORD=password, TRACKER_ORIGIN="https://" + host,
                      TRACKER_MANAGED_DATA=str(root))
    from ownmile.operations import managed, onboarding
    from ownmile.shopify_integration.shopify_sync import sync_shop
    from ownmile.tracking import db
    from ownmile.tracking.filters import public_status

    def request(path="/", status=200, auth=True, signed=False, **form):
        result = []
        data = urlencode(form, doseq=True).encode()
        env = dict(PATH_INFO=path, HTTP_HOST=host, REQUEST_METHOD="POST" if data else "GET",
                   CONTENT_TYPE="application/x-www-form-urlencoded", CONTENT_LENGTH=str(len(data)))
        env["wsgi.input"] = BytesIO(data)
        if signed:
            query = dict(shop=domain, path_prefix="/apps/tracking", timestamp=str(int(time.time())),
                         logged_in_customer_id="")
            message = "".join(sorted(f"{key}={value}" for key, value in query.items()))
            query["signature"] = hmac.new(secret.encode(), message.encode(), "sha256").hexdigest()
            env.update(QUERY_STRING=urlencode(query), HTTP_ACCEPT_LANGUAGE="fr-FR", REMOTE_ADDR="127.0.0.1")
        if auth:
            env["HTTP_AUTHORIZATION"] = "Basic " + b64encode(("admin:" + password).encode()).decode()
        if data:  # Browsers send "null" instead when the form's page sets Referrer-Policy: no-referrer.
            env["HTTP_ORIGIN"] = "https://" + host
        headers = {}
        body = b"".join(managed.application(env, lambda s, h: (result.append(int(s.split()[0])),
                                                                headers.update(h)))).decode()
        assert result == [status], (path, result)
        if headers.get("Content-Type", "").startswith("text/plain") or path == "/proxy" and managed.ACTIVE.exists():
            assert headers.get("Referrer-Policy") == "no-referrer", path
        else:
            assert headers.get("Referrer-Policy", "same-origin") == "same-origin", path
        assert secret not in body and password not in body
        return body

    domain = "example-test.myshopify.com"
    with closing(db.connect(managed.DATABASE)) as conn:
        assert request("/healthz", auth=False) == "ready"
        request(auth=False, status=401)
        request("/proxy", auth=False, status=404)
        csrf = re.search('name="csrf" value="([^"]+)"', request())[1]
        form = dict(action="check", shop=domain, brand="Example", lang="en", extra=["fr", "it"],
                    theme="minimal", client=secrets.token_hex(16), secret=secret)
        permissions = [{"handle": "read_orders"}]
        result = {"shop": {"myshopifyDomain": domain}, "currentAppInstallation": {"accessScopes": permissions}}
        with patch.object(onboarding, "get_token", return_value="sample") as token, \
                patch.object(onboarding.Shopify, "request", return_value=result) as api:
            request(status=400, **form)
            token.assert_not_called()
            request(status=400, csrf=csrf, **form)
            permissions.append({"handle": "write_app_proxy"})
            request(status=400, csrf=csrf, **(form | {"shop": "other.myshopify.com"}))
            for action in ("cancel", "expire", "start"):
                ticket = re.search('name="ticket" value="([a-f0-9]+)"', request(csrf=csrf, **form))[1]
                assert not managed.ACTIVE.exists()
                pending = root / ("pending-" + ticket)
                if action == "expire":
                    os.utime(pending, (0, 0))
                    request(status=400, action="start", csrf=csrf, ticket=ticket)
                else:
                    request(status=303, action=action, csrf=csrf, ticket=ticket)
                assert not pending.exists()
            assert all(call.args[0] == onboarding.ACCESS for call in api.call_args_list)
        assert (managed.ACTIVE / "credentials.json").stat().st_mode & 0o777 == 0o600
        request("/system/store", status=401, auth=False)
        request("/proxy", auth=False, status=401)
        assert managed.load_app().STORE_LANGUAGES == {"store": ("en", "fr", "it")}
        assert "theme-gallery" in request("/settings/store")
        page = request("/settings/store")
        token = re.search('name="csrf" value="([^"]+)"', page)[1]
        request("/settings/store", status=403, csrf="wrong")
        assert "Example" in page and token
        assert "System health" in request("/system/store")
        assert "Example" in request("/")
        with closing(onboarding.Shopify(domain, "sample")) as client:
            for state in ("IN_TRANSIT", "DELIVERED"):
                with patch.object(client, "request", side_effect=split_order(state, domain)):
                    assert sync_shop(conn, client, days=7) == (1, 2)
                page = request("/proxy", auth=False, signed=True, ref="#1001", email="buyer@example.test")
                assert 'lang="fr"' in page and "Stoneware mug" in page and "Linen towel" in page
                assert (public_status("delivered", "fr") in page) == (state == "DELIVERED")
                assert page.index('class="results"') < page.index('class="lookup-forms')
                miss = request("/proxy", auth=False, signed=True, ref="#1001", email="other@example.test")
                assert "Stoneware mug" not in miss and "Linen towel" not in miss and 'role="status"' in miss
        # Replace the client secret: same store only, no reconnection and no interruption of signed requests.
        assert "Replace Shopify credentials" in request("/system/store")
        request("/reconnect", status=401, auth=False)
        assert "Client secret" in request("/reconnect")
        fresh = secrets.token_hex(24)
        form = dict(action="check", client=secrets.token_hex(16), secret=fresh, shop="other.myshopify.com")
        with patch.object(onboarding, "get_token", return_value="sample"), \
                patch.object(onboarding.Shopify, "request", return_value=result):
            page = request("/reconnect", csrf=csrf, **form)
        assert fresh not in page and domain in page
        ticket = re.search('name="ticket" value="([a-f0-9]+)"', page)[1]
        request("/reconnect", status=303, action="start", csrf=csrf, ticket=ticket)
        assert (managed.ACTIVE / "credentials.json").stat().st_mode & 0o777 == 0o600
        assert managed.proxy_secrets() == f"{fresh},{secret}"
        request("/proxy", auth=False, signed=True)
        assert "SHOPIFY_PROXY_SECRET_STORE" not in os.environ
        with patch.object(managed.time, "time", return_value=time.time() + 90000):
            assert managed.proxy_secrets() == fresh
        managed.record("sync", True)
        managed.snapshot()
        managed.record("backup", True)
        assert "Not recorded" not in request("/system/store")
        managed.record("sync", False)
        assert "Last attempt failed" in request("/system/store")
        managed.copy_database(next((root / "backups").glob("*.sqlite3")), root / "restore.db")
        with closing(db.connect_readonly(root / "restore.db")) as restored:
            assert restored.execute("SELECT shop FROM shopify_sync_state").fetchone()[0] == domain
            assert [r[0] for r in restored.execute("SELECT status FROM shipments ORDER BY number")] == [
                "delivered", "in_transit"]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"HOME": tmp}, clear=True), \
            patch("socket.getaddrinfo", side_effect=AssertionError("Unexpected network access")):
        exercise(Path(tmp))
    print("Clean install passed • access, consent, isolation, simulated split shipment and update, signed lookups, new credentials, backup and restore")
