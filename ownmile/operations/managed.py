"""Single-store entry point for Docker and Render. The multi-store WSGI apps remain separate."""
from contextlib import closing
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

from ownmile.operations import onboarding, operator_auth, retention
from ownmile.operations.http_headers import private_headers
from ownmile.operations.tracker_backup import copy_database
from ownmile.tracking.db import connect

ROOT = Path(os.environ.get("TRACKER_MANAGED_DATA", "/data"))
ACTIVE = ROOT / "store"
DATABASE = ROOT / "tracker.sqlite3"
JOBS = ROOT / "jobs.json"
LOAD = threading.Lock()
_app = None


def origin():
    host = os.environ.get("RENDER_EXTERNAL_HOSTNAME")
    value = os.environ.get("TRACKER_ORIGIN") or (f"https://{host}" if host else "http://127.0.0.1:8080")
    u = urlsplit(value)
    if (u.scheme != "https" and not (u.scheme == "http" and u.hostname in {"localhost", "127.0.0.1"})
            or not u.hostname or u.username is not None or not value.isascii()
            or value != f"{u.scheme}://{u.netloc}" or any(c in value for c in "<>&\"'\\ ")):
        raise ValueError("Set TRACKER_ORIGIN to an HTTPS origin with no path or trailing slash.")
    return value


def proxy_secrets():
    """Follow a credential change without a restart. The replaced secret keeps working for one day."""
    creds = json.loads((ACTIVE / "credentials.json").read_text())
    secrets = [creds["secret"]]
    if time.time() < creds.get("previous_until", 0):
        secrets.append(creds["previous_secret"])
    return ",".join(secrets)


def load_app():
    global _app
    with LOAD:
        if _app is None:
            os.environ.update(TRACKER_MANAGED_DATA=str(ROOT), TRACKING_DB=str(DATABASE),
                              TRACKER_STORES_FILE=str(ACTIVE / "stores.json"),
                              TRACKER_OPERATOR_HOSTS=urlsplit(origin()).netloc)
            from ownmile import app
            if set(app.STORES) != {"store"}:
                raise RuntimeError("Unexpected registry in the single-store distribution.")
            _app = app
    return _app


def _text(start, status, message):
    start(status, private_headers("text/plain"))
    return [message.encode()]


def application(env, start):
    path = env["PATH_INFO"]
    if path == "/healthz":
        method = env["REQUEST_METHOD"]
        if method not in ("GET", "HEAD"):
            start("405 Method Not Allowed", private_headers("text/plain") + [("Allow", "GET, HEAD")])
            return [b"Method not allowed."]
        if ACTIVE.exists():
            load_app()
        return _text(start, "200 OK", "" if method == "HEAD" else "ready")
    base = origin()
    expected = urlsplit(base)
    host = env.get("HTTP_HOST", "").lower()
    target = expected.netloc.lower()
    if host != target:
        if expected.scheme != "https" or ":" in target or host != target + ":443":
            return _text(start, "403 Forbidden", "Unknown host.")
        env = env | {"HTTP_HOST": target}
    if path.removesuffix("/") in {"/proxy", "/proxy/account", "/proxy/estimate"}:
        if not ACTIVE.exists():
            return _text(start, "404 Not Found", "Not connected.")
        # Each thread verifies against a single snapshot, without changing the environment of other requests.
        return load_app().customer_application(env | {"tracker.proxy_secrets": proxy_secrets()}, start)
    if env.get("HTTP_ORIGIN", base) != base:
        return _text(start, "403 Forbidden", "Unexpected origin.")
    if ACTIVE.exists() and path != onboarding.RECONNECT:
        return load_app().application(env, start)
    denial = operator_auth.guard(env, start)
    if denial is not None:
        return denial
    if path != (onboarding.RECONNECT if ACTIVE.exists() else "/") or env["REQUEST_METHOD"] not in {"GET", "POST"}:
        return _text(start, "404 Not Found", "Not found.")
    return onboarding.setup(env, start, ROOT, base)


def read_jobs(path=None):
    # This file is scheduling metadata. Import checkpoints live in SQLite.
    try:
        data = json.loads((path or JOBS).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    now = time.time()
    return {key: value for key, value in data.items()
            if not key.endswith("_ok") or (type(value) is int and 0 <= value <= now)}


def record(job, ok):
    data = read_jobs()
    data[job + "_failed"] = not ok
    if ok:
        data[job + "_ok"] = int(time.time())
    draft = JOBS.with_suffix(".tmp")  # One writer: the scheduler process.
    draft.write_text(json.dumps(data))
    draft.replace(JOBS)


def retention_days():
    value = os.environ.get("TRACKER_RETENTION_DAYS", "").strip()
    if not value:
        return None
    if not value.isdecimal() or int(value) < retention.MIN_DAYS:
        raise ValueError(f"TRACKER_RETENTION_DAYS must be a number of days, at least {retention.MIN_DAYS}.")
    return int(value)


def sync():
    creds = json.loads((ACTIVE / "credentials.json").read_text())
    shop = json.loads((ACTIVE / "stores.json").read_text())[0]["shop"]
    env = {"PATH": os.environ["PATH"], "HOME": str(ROOT), "TRACKER_TOKEN_CACHE_DIR": str(ACTIVE),
           "SHOPIFY_CLIENT_ID": creds["client"], "SHOPIFY_CLIENT_SECRET": creds["secret"]}
    # Never run writeback, carrier enrollment, notifications or arbitrary user commands.
    subprocess.run([sys.executable, "-m", "ownmile.shopify_integration.shopify_sync", "--shop", shop,
                    "--db", str(DATABASE), "--days", "30"], env=env, check=True, timeout=800,
                   stdout=subprocess.DEVNULL)  # Its errors name the store and the cause, never order data.


def snapshot():
    directory = ROOT / "backups"
    directory.mkdir(mode=0o700, exist_ok=True)
    copy_database(DATABASE, directory / f"auto-{int(time.time())}.sqlite3")
    for old in sorted(directory.glob("auto-*.sqlite3"))[:-7] + sorted(ROOT.glob("before-*.sqlite3"))[:-3]:
        old.unlink()


def prune():
    with closing(connect(DATABASE)) as conn:
        retention.delete(conn, retention.matching(conn, older_than=retention_days()))


def jobs():
    # One scheduler per volume. The sync command also takes its per-store worker lock.
    retries = {}
    work = [("sync", sync, 900), ("backup", snapshot, 86400)]
    if retention_days():
        work.append(("prune", prune, 86400))
    while True:
        onboarding.expire(ROOT)
        if ACTIVE.is_dir() and not (ROOT / "paused").exists():
            for name, run, interval in work:
                if time.monotonic() < retries.get(name, 0):
                    continue
                if time.time() < read_jobs().get(name + "_ok", 0) + interval:
                    continue
                try:
                    run()
                    record(name, True)
                except (OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError, ValueError, KeyError) as error:
                    print(f"{name} failed ({type(error).__name__})", file=sys.stderr, flush=True)
                    retries[name] = time.monotonic() + 300
                    try:
                        record(name, False)
                    except (OSError, ValueError):  # A failed checkpoint must not stop the page.
                        print("jobs.json could not be written", file=sys.stderr, flush=True)
        time.sleep(10)


def serve():
    os.umask(0o077)
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not ROOT.is_absolute():
        raise SystemExit("TRACKER_MANAGED_DATA must be an absolute directory.")
    origin()
    retention_days()
    if not operator_auth.configured():
        raise SystemExit("Set TRACKER_OPERATOR_PASSWORD to a generated secret of at least 32 characters.")
    with closing(connect(DATABASE)) as conn:
        conn.execute("SELECT 1 FROM shipments LIMIT 1")
    port = int(os.environ.get("PORT", "8080"))
    bind = os.environ.get("TRACKER_BIND", "127.0.0.1")
    web = [sys.executable, "-m", "gunicorn", "--bind", f"{bind}:{port}", "--workers", "1",
           "--config", "python:ownmile.operations.web_server", "--timeout", "120", "--umask", "077", "--no-control-socket",
           "ownmile.operations.managed:application"]
    children = {}
    stopping = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopping.set())
    try:
        children["web"] = subprocess.Popen(web, start_new_session=True)
        children["jobs"] = subprocess.Popen([sys.executable, "-m", "ownmile.operations.managed", "jobs"],
                                            start_new_session=True)
        while not stopping.wait(1):
            for name, child in children.items():
                code = child.poll()
                if code is not None:
                    raise SystemExit(f"Required {name} process stopped (return code {code}).")
    finally:
        for child in children.values():
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        for child in children.values():
            try:
                child.wait(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()


if __name__ == "__main__":
    jobs() if sys.argv[1:] == ["jobs"] else serve()
