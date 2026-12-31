"""One private operator identity. Serve over HTTPS or loopback only."""
from base64 import b64encode
from hmac import compare_digest
import os

from ownmile.operations.http_headers import private_headers


def configured():
    password = os.environ.get("TRACKER_OPERATOR_PASSWORD", "")
    return len(password) >= 32 and password.isascii() and password.isprintable()


def guard(env, start):
    """Return a WSGI denial, or None after successful authentication."""
    password = os.environ.get("TRACKER_OPERATOR_PASSWORD", "")
    headers = private_headers("text/plain; charset=utf-8")
    if not configured():
        start("503 Service Unavailable", headers)
        return [b"Operator access is not configured."]
    scheme, _, supplied = env.get("HTTP_AUTHORIZATION", "").partition(" ")
    expected = b64encode(("admin:" + password).encode())
    if scheme.lower() == "basic" and compare_digest(supplied.encode(), expected):
        return None
    headers.append(("WWW-Authenticate", 'Basic realm="OwnMile", charset="UTF-8"'))
    start("401 Unauthorized", headers)
    return [b"Sign in to OwnMile."]
