"""Private first-run assistant for the single-store distribution."""
import argparse
from contextlib import closing
from html import escape
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time
from urllib.parse import parse_qs

from ownmile.providers.http_pool import bounded_flock
from ownmile.shopify_integration.oauth_token import get_token
from ownmile.shopify_integration.shopify_sync import Shopify, shop_domain
from ownmile.storefront.themes import BUILTIN_META
from ownmile.tracking.i18n import LANGUAGES

ACCESS = """query TrackerAccess {
  shop { myshopifyDomain }
  currentAppInstallation { accessScopes { handle } }
}"""
BASE = Path(__file__).resolve().parents[1]
LOGO = (BASE / "assets/logo.svg").read_text()
CSS = (BASE / "assets/connect.css").read_text()
SCRIPT = (BASE / "assets/connect.js").read_text()
CSRF = secrets.token_urlsafe(32)
RECONNECT = "/reconnect"


class SetupError(Exception):
    pass


def verify_shop(domain, client_id, secret, root):
    """Check identity and scopes without fetching orders or leaving a token cache."""
    try:
        with tempfile.TemporaryDirectory(dir=root) as cache:
            token = get_token(domain, client_id, secret, force_refresh=True, cache_dir=Path(cache))
            with closing(Shopify(domain, token)) as client:
                data = client.request(ACCESS, {})
        granted = {item["handle"] for item in data["currentAppInstallation"]["accessScopes"]}
        actual = data["shop"]["myshopifyDomain"]
    except (OSError, KeyError, TypeError, RuntimeError, ValueError):
        raise SetupError("Could not verify access. Check the original domain, app installation and credentials.") from None
    if actual != domain:
        raise SetupError("The connected Shopify store does not match the domain.")
    if not {"read_orders", "write_app_proxy"} <= granted:
        raise SetupError("Install a version of the app with read_orders and write_app_proxy.")
    return sorted(granted)


def connected(root):
    """Return the store entry when an installation is already connected."""
    try:
        return json.loads((root / "store" / "stores.json").read_text())[0]
    except FileNotFoundError:
        return None


def _entry(values):
    try:
        domain = shop_domain(values["shop"][0])
    except (KeyError, argparse.ArgumentTypeError):
        raise SetupError("Enter the original domain ending in .myshopify.com.") from None
    if len(domain.split(".")[0]) > 63:
        raise SetupError("Check the original Shopify domain.")
    brand = values.get("brand", [""])[0].strip()
    lang = values.get("lang", [""])[0]
    theme = values.get("theme", [""])[0]
    languages = list(dict.fromkeys([lang] + values.get("extra", [])))
    if not 1 <= len(brand) <= 100 or theme not in BUILTIN_META or not set(languages) <= LANGUAGES.keys():
        raise SetupError("Check the store name, language and theme.")
    entry = dict(code="store", shop=domain, brand=brand, lang=lang,
                 defaults={"typography": theme, "show_tracking_lookup": False, "results_first": True})
    if len(languages) > 1:
        entry["languages"] = languages
    return entry


def _write(path, data):
    file = open(path, "x", encoding="utf-8", opener=lambda name, flags: os.open(name, flags, 0o600))
    try:
        with file:
            json.dump(data, file)
            file.flush()
            os.fsync(file.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _check(values, root):
    current = connected(root)
    entry = current or _entry(values)
    cid, secret = (values.get(k, [""])[0].strip() for k in ("client", "secret"))
    if not all(v.isascii() and v.isprintable() and 16 <= len(v) <= 256 for v in (cid, secret)):
        raise SetupError("Enter both credentials from the installed app.")
    granted = verify_shop(entry["shop"], cid, secret, root)
    ticket = secrets.token_hex(24)
    # This file is private, expires quickly and cannot start a sync.
    _write(root / ("pending-" + ticket), dict(entry=entry, client=cid, secret=secret))
    confirm = f'''<input type="hidden" name="ticket" value="{ticket}">
    <button name="action" value="start">{"Use these credentials" if current else "Start read-only imports"}</button>
    <button class="secondary" name="action" value="cancel">Cancel and discard</button>'''
    if current:
        return f"""<h1>Replace the credentials?</h1><p>Verified <b>{escape(entry['shop'])}</b>.</p>
        <section><h2>Permissions reported by Shopify</h2><p>{escape(', '.join(granted))}</p>
        <p>Orders and page settings stay. The old secret keeps working for tracking pages for 24 hours,
        so you can revoke it in Shopify now.</p></section>{confirm}"""
    return f"""<h1>Review your connection</h1><p>Verified <b>{escape(entry['shop'])}</b> for {escape(entry['brand'])}.</p>
    <section><h2>Permissions reported by Shopify</h2><p>{escape(', '.join(granted))}</p>
    <p>Access to protected email fields still needs a test order.</p></section>
    <section><h2>What happens next</h2><p>The first import reads orders updated in the last 30 days.
    Further imports run every 15 minutes. A local backup runs daily. This setup sends no emails,
    buys no carrier watches and makes no Shopify order changes.</p>
    <p>After import, test your page before adding it to the store menu.</p></section>
    {confirm}"""


def _replace_credentials(active, data):
    with tempfile.TemporaryDirectory(dir=active.parent) as tmp:
        staged = Path(tmp) / active.name
        _write(staged, data)
        staged.replace(active)


def expire(root):
    for path in root.glob("pending-*"):
        try:
            if time.time() - path.stat().st_mtime > 600:
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass

    active = root / "store" / "credentials.json"
    if not active.is_file():
        return
    # Never overwrite a simultaneous rotation with an older copy of the active credentials.
    try:
        with bounded_flock(active.with_name(".credentials.lock"), wait_seconds=0) as acquired:
            if not acquired:
                return
            data = json.loads(active.read_text())
            if (isinstance(data, dict) and "previous_secret" in data
                    and type(data.get("previous_until")) is int and time.time() >= data["previous_until"]):
                del data["previous_secret"], data["previous_until"]
                _replace_credentials(active, data)
    except (OSError, ValueError):
        # Authentication checks the deadline independently. Retry cleanup on the next pass.
        print("Could not check or remove expired credentials.", file=sys.stderr)


def _apply(root, action, ticket):
    if len(ticket) != 48 or any(c not in "0123456789abcdef" for c in ticket):
        raise SetupError("Please check the connection again.")
    pending = root / ("pending-" + ticket)
    if action == "cancel":
        pending.unlink(missing_ok=True)
        return
    try:
        data = json.loads(pending.read_text())
    except FileNotFoundError:
        raise SetupError("The confirmation expired. Please reconnect.") from None
    if current := connected(root):
        # A confirmation started before the store was connected cannot replace it with another one.
        if data["entry"]["shop"] != current["shop"]:
            raise SetupError("This installation is connected to a different store.")
        active = root / "store" / "credentials.json"
        with bounded_flock(active.with_name(".credentials.lock"), wait_seconds=2) as acquired:
            if not acquired:
                raise SetupError("Another credential change is in progress. Please retry.")
            old = json.loads(active.read_text())
            new = dict(client=data["client"], secret=data["secret"])
            if old["secret"] != new["secret"]:
                new.update(previous_secret=old["secret"], previous_until=int(time.time()) + 86400)
            elif "previous_secret" in old:  # Confirmed twice: the replaced secret keeps its original deadline.
                new.update(previous_secret=old["previous_secret"], previous_until=old["previous_until"])
            _replace_credentials(active, new)
        pending.unlink(missing_ok=True)
        return
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        staged = Path(tmp) / "store"
        staged.mkdir(mode=0o700)
        _write(staged / "stores.json", [data["entry"]])
        _write(staged / "credentials.json", {k: data[k] for k in ("client", "secret")})
        # A concurrent confirmation cannot replace a non-empty active directory.
        staged.rename(root / "store")
    pending.unlink(missing_ok=True)


def _credentials(title):
    return f"""<section><h2>{title}</h2>
    <label>Client ID<input name="client" required maxlength="256" autocomplete="off" spellcheck="false"></label>
    <label>Client secret<input name="secret" type="password" maxlength="256" required autocomplete="new-password"></label>
    <p>Verification reads the store domain and permissions. Credentials stay on this server’s private disk.
    Unconfirmed credentials expire after ten minutes.</p></section>
    <button name="action" value="check">Verify connection</button>"""


def _reconnect_form(entry):
    return f"""<h1>Replace Shopify credentials</h1>
    <p>For <b>{escape(entry['shop'])}</b>. Use this after creating a new client secret or a new app.
    The current connection keeps working until you confirm.</p>{_credentials("App credentials")}
    <p><a href="/system/store">Back to System health</a></p>"""


def _form(origin):
    options = "".join(f'<option value="{code}"{" selected" if code == "en" else ""}>{name}</option>'
                      for code, name in LANGUAGES.items())
    extras = "".join(f'<label><input type="checkbox" name="extra" value="{code}">{name}</label>'
                     for code, name in LANGUAGES.items())
    themes = "".join(f'<option value="{slug}">{escape(info[0])}</option>'
                     for slug, info in BUILTIN_META.items())
    return f"""<h1>Connect your Shopify store</h1>
    <p>For an app and store owned by the same Shopify organization. Start with a development store.</p>
    <section><h2>1. Choose a store</h2>
    <label>Load stores.json from the offline setup tool (optional)
    <input id="file" type="file" accept=".json,application/json"></label><p role="status" id="notice"></p>
    <label>Store name<input name="brand" required maxlength="100" placeholder="Example Store"></label>
    <label>Original Shopify domain<input name="shop" required spellcheck="false" placeholder="example-training-shop.myshopify.com"></label>
    <div class="columns"><label>Default language<select name="lang">{options}</select></label>
    <label>Tracking page theme<select name="theme">{themes}</select></label></div>
    <details><summary>Additional languages</summary><div class="choices">{extras}</div></details></section>
    <section><h2>2. Install a store-owned app</h2>
    <p>In the Shopify Dev Dashboard, create an app in your store’s organization. Open the app,
    choose <b>Versions → Create a version</b> and turn off embedding.</p>
    <p>Open <b>App proxy</b> in the version editor. The first app creation form may omit it.
    The proxy needs both a scope and a route. Use these values for a new installation.</p>
    <dl><dt>App URL</dt><dd>{escape(origin)}</dd><dt>Scopes</dt><dd>read_orders,write_app_proxy</dd>
    <dt>Proxy prefix and subpath</dt><dd>apps / tracking</dd><dt>Proxy URL</dt><dd>{escape(origin)}/proxy</dd></dl>
    <p>Release that version, install the app on this store and confirm access to checkout email.
    Keep the tracking link out of your store menu until you have tested it.</p></section>
    {_credentials("3. Check access")}"""


def setup(env, start, root, origin):
    expire(root)
    status, content, error = "200 OK", "", ""
    current = connected(root)
    home = RECONNECT if current else "/"
    if env["REQUEST_METHOD"] == "POST":
        try:
            size = int(env.get("CONTENT_LENGTH") or "0")
            if not 0 < size <= 8192 or env.get("CONTENT_TYPE", "").split(";")[0] != "application/x-www-form-urlencoded":
                raise ValueError
            values = parse_qs(env["wsgi.input"].read(size).decode(), max_num_fields=26)
            if not secrets.compare_digest(values.get("csrf", [""])[0].encode(), CSRF.encode()):
                raise SetupError("Reopen the setup page and try again.")
            action = values.get("action", [""])[0]
            if action == "check":
                content = _check(values, root)
            elif action in {"start", "cancel"}:
                _apply(root, action, values.get("ticket", [""])[0])
                start("303 See Other", [("Location", "/system/store" if action == "start" else home),
                                        ("Cache-Control", "no-store")])
                return [b""]
            else:
                raise ValueError
        except SetupError as exc:
            status, error = "400 Bad Request", str(exc)
        except (ValueError, OSError):
            status, error = "400 Bad Request", "Check the form and the server’s data directory."
    nonce = secrets.token_urlsafe(20)
    warning = f'<p role="alert">{escape(error)}</p>' if error else ""
    document = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1"><title>OwnMile · Setup</title>
    <style>{CSS}</style></head><body><main><strong>{LOGO}OwnMile</strong>
    <form method="post" action="{home}" autocomplete="off"><input type="hidden" name="csrf" value="{CSRF}">
    {warning}{content or (_reconnect_form(current) if current else _form(origin))}</form></main><script nonce="{nonce}">{SCRIPT}</script></body></html>"""
    start(status, [("Content-Type","text/html; charset=utf-8"), ("Cache-Control","no-store"),
                   ("X-Frame-Options","DENY"), ("Referrer-Policy","same-origin"),
                   ("Content-Security-Policy", f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'")])
    return [document.encode()]
