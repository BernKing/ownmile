"""Verify the signed parameters Shopify adds to storefront app-proxy requests."""

import os
import re
import time
from urllib.parse import parse_qs

from ownmile.operations.signatures import matches, signing_keys
from ownmile.tracking.i18n import LANGUAGES


class MissingProxySecret(RuntimeError):
    """The selected store has no current client secret."""


def _unambiguous(message, has_customer):
    # The proxy joins signed fields without separators. Every reserved field must
    # occupy the same position in both the earliest and latest ordered matches.
    customer = "logged_in_customer_id="
    if not has_customer and customer in message:
        return False
    markers = [r"path_prefix=", r"shop=(?=[A-Za-z0-9][A-Za-z0-9-]*\.myshopify\.com)", r"timestamp="]
    if has_customer:
        markers.insert(0, customer)
    positions = [[m.start() for m in re.finditer(marker, message)] for marker in markers]
    left = -1
    earliest = []
    for choices in positions:
        left = next((p for p in choices if p > left), None)
        if left is None:
            return False
        earliest.append(left)
    right = len(message)
    for choices, expected in reversed(list(zip(positions, earliest))):
        right = next((p for p in reversed(choices) if p < right), None)
        if right != expected:
            return False
    return True


def verify(raw_query, stores, *, now=None, account=False, localized=(), secrets=None):
    if len(raw_query) > 8192 or re.search(r"%(?![0-9A-Fa-f]{2})", raw_query):
        return None
    try:
        q = parse_qs(
            raw_query, keep_blank_values=True, max_num_fields=50, errors="strict"
        )
        for k in ("signature", "timestamp", "shop", "path_prefix"):
            if len(q.get(k, ())) != 1:
                return None
        if account:
            allowed = {
                "shop",
                "path_prefix",
                "timestamp",
                "signature",
                "logged_in_customer_id",
                "lang",
                "order",
            }
            if q.keys() - allowed or any(len(values) != 1 for values in q.values()):
                return None
            if "order" in q and not re.fullmatch(
                r"[A-Za-z0-9_-]{1,800}", q["order"][0]
            ):
                return None
        customer = q.get("logged_in_customer_id", [""])
        if len(customer) != 1 or not re.fullmatch(r"[0-9]{0,20}", customer[0]):
            return None
        shop = q["shop"][0]
        code = next((k for k, (domain, _) in stores.items() if domain == shop), None)
        if not code or not re.fullmatch(r"[0-9]{1,12}", q["timestamp"][0]):
            return None
        instant = int(time.time()) if now is None else now
        if abs(instant - int(q["timestamp"][0])) > 90:
            return None
        path = q["path_prefix"][0]
        if account and code not in localized and "lang" in q and q["lang"][0] not in LANGUAGES:
            return None
        locale = r"(?:/[a-zA-Z]{2}(?:-[a-zA-Z]{2})?)?" if code in localized else ""
        if not re.fullmatch(locale + r"/(?:apps|a|community|tools)/[a-zA-Z0-9_-]{1,100}", path):
            return None
        signature = q.pop("signature")[0]
        if not re.fullmatch(r"[0-9a-f]{64}", signature):
            return None
        # While a client secret is being rotated, list the new and the old one separated by a comma.
        configured = secrets if secrets is not None else os.environ.get(
            "SHOPIFY_PROXY_SECRET_" + code.upper().replace("-", "_"), os.environ.get("SHOPIFY_PROXY_SECRET", "")
        )
        keys = signing_keys(configured.encode())
        if not keys:
            raise MissingProxySecret
        message = "".join(
            sorted(f"{key}={','.join(values)}" for key, values in q.items())
        )
        if not _unambiguous(message, "logged_in_customer_id" in q):
            return None
        if matches(keys, message.encode(), signature.encode("ascii"), "Shopify proxy"):
            return code, path
        return None
    except ValueError:
        return None
