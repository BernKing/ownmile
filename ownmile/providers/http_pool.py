"""Zero-dependency stdlib HTTPS keep-alive connection pool and bounded file locking."""
from __future__ import annotations

import fcntl
import http.client
import select
import ssl
import threading
import time
from collections import deque
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit


_SSL_CTX = ssl.create_default_context()
MAX_IDLE_SECONDS = 30.0


class HTTPStatusError(RuntimeError):
    def __init__(self, code: int, headers: dict[str, str], body: bytes = b""):
        super().__init__(f"HTTP {code}")
        self.code = code
        self.headers = headers
        self.body = body


def retry_after(value):
    if not value:
        return 0
    try:
        if value.isdigit():
            return max(0, int(value))
        return max(0, int(parsedate_to_datetime(value).timestamp() - time.time()))
    except (ValueError, TypeError, OverflowError):
        return 0


def _close(conn) -> None:
    try:
        conn.close()
    except OSError:
        pass


def _usable(conn, parked_at: float) -> bool:
    """An idle connection must be recent and silent. Readable means the server closed it or sent an alert."""
    if conn.sock is None or time.monotonic() - parked_at > MAX_IDLE_SECONDS:
        return False
    try:
        return not select.select([conn.sock], [], [], 0)[0]
    except (OSError, ValueError):
        return False


class HTTPSPool:
    """Thread-safe keep-alive HTTPS connection pool. Never follows redirects.

    A request is replayed after a lost connection only when repeating it is harmless: GET, HEAD, or a call
    marked ``idempotent``. Everything else raises, so the caller can check what happened before trying again.
    """

    def __init__(self, max_idle: int = 8, *, connect=None):
        self._connect = connect
        self._max_idle = max_idle
        self._lock = threading.Lock()
        self._pools: dict[tuple[str, int], deque[tuple[http.client.HTTPSConnection, float]]] = {}

    def _checkout(self, host: str, port: int, timeout: float) -> tuple[http.client.HTTPSConnection, bool]:
        key = (host, port)
        while True:
            with self._lock:
                bucket = self._pools.get(key)
                parked = bucket.pop() if bucket else None
            if parked is None:
                break
            conn = parked[0]
            if _usable(*parked):
                conn.timeout = timeout
                conn.sock.settimeout(timeout)
                return conn, True
            _close(conn)
        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=_SSL_CTX)
        if self._connect is not None:
            conn._create_connection = self._connect
        return conn, False

    def _checkin(self, host: str, port: int, conn: http.client.HTTPSConnection) -> None:
        key = (host, port)
        with self._lock:
            bucket = self._pools.setdefault(key, deque())
            if len(bucket) < self._max_idle:
                bucket.append((conn, time.monotonic()))
                return
        _close(conn)

    def close(self) -> None:
        with self._lock:
            buckets = list(self._pools.values())
            self._pools.clear()
        for bucket in buckets:
            while bucket:
                _close(bucket.pop()[0])

    def request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 20.0,
        max_bytes: int = 8 * 1024 * 1024,
        idempotent: bool = False,
    ) -> tuple[int, dict[str, str], bytes]:
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname:
            raise ValueError(f"Only HTTPS URLs are supported: {url!r}")
        host = parts.hostname
        port = parts.port or 443
        target = parts.path or "/"
        if parts.query:
            target = f"{target}?{parts.query}"
        req_headers = {"Connection": "keep-alive"}
        if headers:
            req_headers.update(headers)
        if body is not None and "Content-Length" not in req_headers:
            req_headers["Content-Length"] = str(len(body))

        replayable = idempotent or method in ("GET", "HEAD")
        for attempt in range(2):
            conn, reused = self._checkout(host, port, timeout)
            try:
                conn.request(method, target, body=body, headers=req_headers)
                with conn.getresponse() as resp:
                    status = resp.status
                    resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                    if not 200 <= status < 300:
                        _close(conn)
                        raise HTTPStatusError(status, resp_headers)
                    data = resp.read(max_bytes + 1)
                    if len(data) > max_bytes:
                        raise http.client.HTTPException("Response exceeds size limit")
                    # A sized read can return a short body without raising IncompleteRead.
                    if resp.length:
                        raise http.client.HTTPException("Incomplete response")
                if resp.will_close or resp_headers.get("connection", "").lower() == "close":
                    conn.close()
                else:
                    self._checkin(host, port, conn)
                return status, resp_headers, data
            except HTTPStatusError:
                raise
            except (http.client.BadStatusLine, BrokenPipeError, ConnectionResetError):
                _close(conn)
                if reused and attempt == 0 and replayable:
                    continue
                raise
            except Exception:
                _close(conn)
                raise
        raise http.client.HTTPException("Connection pool retry exhausted")


@contextmanager
def bounded_flock(lock_path, *, wait_seconds: float = 30.0, poll_interval: float = 0.25):
    """Acquire an exclusive flock with a bounded wait; yields True if acquired, False if timed out."""
    deadline = time.monotonic() + max(0.0, wait_seconds)
    with open(lock_path, "a") as handle:
        acquired = False
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(min(poll_interval, max(0.01, deadline - time.monotonic())))
        try:
            yield acquired
        finally:
            if acquired:
                try:
                    fcntl.flock(handle, fcntl.LOCK_UN)
                except OSError:
                    pass
