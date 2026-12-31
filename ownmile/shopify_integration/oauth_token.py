"""Fetch Shopify client-credentials tokens and cache them until shortly before they expire."""
from __future__ import annotations

from hashlib import sha256
import json
import os
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode

from ownmile.providers.http_pool import HTTPSPool, HTTPStatusError

DEFAULT_CACHE_DIR = Path.home() / ".config" / "tracker"
REFRESH_MARGIN_SECONDS = 900  # Refresh 15 min before 24h expiry.
_POOL = HTTPSPool(max_idle=4)


def _cache_path(shop: str, client_id: str, client_secret: str, cache_dir: Path | None = None) -> Path:
    base = Path(cache_dir or os.environ.get("TRACKER_TOKEN_CACHE_DIR") or DEFAULT_CACHE_DIR)
    safe = shop.strip().lower().replace("/", "_")
    # New credentials must not reuse a token issued to the old ones.
    owner = sha256(f"{client_id}\0{client_secret}".encode()).hexdigest()[:16]
    return base / f".token-cache-{safe}-{owner}.json"


def _read_cache(path: Path) -> str | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        token = data.get("access_token")
        expires_at = float(data.get("expires_at", 0))
        if isinstance(token, str) and token and time.time() < expires_at - REFRESH_MARGIN_SECONDS:
            return token
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return None


def _write_cache(path: Path, token: str, expires_at: float) -> None:
    tmp_name = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as tmp:
            tmp_name = tmp.name
            json.dump({"access_token": token, "expires_at": expires_at}, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
        tmp_name = None
    except OSError:
        pass
    finally:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def get_token(
    shop: str,
    client_id: str,
    client_secret: str,
    *,
    force_refresh: bool = False,
    cache_dir: Path | None = None,
) -> str:
    path = _cache_path(shop, client_id, client_secret, cache_dir)
    if not force_refresh:
        cached = _read_cache(path)
        if cached:
            return cached
    body = urlencode({
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret,
    }).encode("utf-8")
    url = f"https://{shop}/admin/oauth/access_token"
    for attempt in range(3):
        try:
            _, _, raw = _POOL.request(
                "POST",
                url,
                body=body,
                headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
                timeout=20.0,
                max_bytes=128 * 1024,
                idempotent=True,
            )
            payload = json.loads(raw)
            token = payload.get("access_token")
            if not isinstance(token, str) or not token:
                raise RuntimeError("Shopify OAuth response missing access_token")
            expires_in = int(payload.get("expires_in") or 86399)
            _write_cache(path, token, time.time() + max(60, expires_in))
            return token
        except HTTPStatusError as err:
            if err.code not in {429, 500, 502, 503, 504} or attempt == 2:
                raise RuntimeError(f"Shopify OAuth HTTP {err.code}") from None
            ra = err.headers.get("retry-after", "")
            wait = min(30, max(2 ** attempt, int(ra))) if ra.isdigit() else 2 ** attempt
            time.sleep(wait)
        except Exception:
            # Decoding and HTTP exceptions may include part of the confidential response.
            if attempt == 2:
                raise RuntimeError("Shopify OAuth response unavailable or invalid") from None
            time.sleep(2 ** attempt)
    raise RuntimeError("Shopify OAuth retry limit exceeded")


def token_from_env(shop: str, *, client_id_var: str | None = None, client_secret_var: str | None = None):
    """Resolve (token, refresh_callback_or_None) from OAuth client env vars when present."""
    cid = os.environ.get(client_id_var) if client_id_var else os.environ.get("SHOPIFY_CLIENT_ID")
    csec = os.environ.get(client_secret_var) if client_secret_var else os.environ.get("SHOPIFY_CLIENT_SECRET")
    if cid and csec:
        token = get_token(shop, cid, csec)
        return token, lambda: get_token(shop, cid, csec, force_refresh=True)
    return None, None
