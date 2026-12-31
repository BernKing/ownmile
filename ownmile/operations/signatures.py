"""HMAC-SHA256 verification during a signing key rotation."""
from base64 import b64encode
import hmac
import logging


def signing_keys(configured):
    current, *previous = (key.strip() for key in configured.split(b","))
    if not current or len(previous) > 1:
        return ()
    return (current, previous[0]) if previous and previous[0] else (current,)


def matches(keys, message, supplied, source, *, base64_digest=False):
    """Check both configured slots before returning, preferring the current one."""
    matched = None
    for slot, key in enumerate(keys):
        digest = hmac.digest(key, message, "sha256")
        expected = b64encode(digest) if base64_digest else digest.hex().encode("ascii")
        if hmac.compare_digest(expected, supplied) and matched is None:
            matched = slot
    if len(keys) > 1 and matched is not None:
        logging.getLogger(__name__).info("%s verified with %s key", source, "current" if matched == 0 else "previous")
    return matched is not None
