"""Store orders and shipments separately so split and shared shipments work."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from datetime import date, datetime
from threading import Lock
from ownmile.tracking.shipment_history import decode_events, reconcile_snapshot


# Relative to the working directory of the service unless configured. Never inside the installed package.
STATE_DIR = Path(os.environ.get("TRACKER_STATE_DIR", "state")).absolute()
DEFAULT_DB = STATE_DIR / "tracker.sqlite3"

_PERF_INDEXES = (
    "CREATE INDEX IF NOT EXISTS parcels_shop_number_order ON parcels(shop,number,order_id)",
    "CREATE INDEX IF NOT EXISTS evidence_shop_number_provider ON notification_tracking_evidence(shop,number,provider)",
    "CREATE INDEX IF NOT EXISTS shipments_combined_numbers ON shipments(shop,number) WHERE instr(number, ',') > 0",
    "CREATE INDEX IF NOT EXISTS order_dates_created ON order_dates(shop,created_date)",
)
_INIT_LOCK = Lock()
_INITIALIZED_DBS = set()


_SCAN_STATS_VIEW = """
    CREATE VIEW shipment_scan_stats AS
        SELECT shop,number,
            strftime('%Y-%m-%dT%H:%M:%SZ',max(julianday(scan_time))) AS last_scan,
            count(julianday(scan_time)) AS scan_count,
            unixepoch(max(julianday(scan_time))) AS last_scan_ts
        FROM (
            SELECT s.shop,s.number,CASE WHEN j.type='object' THEN json_extract(j.value,'$.time') END AS scan_time
            FROM shipments s LEFT JOIN json_each(CASE WHEN json_valid(s.events) THEN s.events ELSE '[]' END) j
        ) GROUP BY shop,number;
"""
_UPSERT_SCAN_SUMMARY = """
    INSERT INTO shipment_summary SELECT * FROM shipment_scan_stats WHERE shop=NEW.shop AND number=NEW.number
        ON CONFLICT(shop,number) DO UPDATE SET last_scan=excluded.last_scan,
            scan_count=excluded.scan_count,last_scan_ts=excluded.last_scan_ts;
"""


def set_busy_timeout(conn, timeout):
    conn.execute(f"PRAGMA busy_timeout={max(1000, int(timeout * 1000))}")


def _apply_pragmas(conn, timeout):
    set_busy_timeout(conn, timeout)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA cache_size=-16000")
    conn.execute("PRAGMA mmap_size=67108864")


def refresh_statistics(conn, *, force=False):
    """Give the query planner current table sizes once the order count has doubled.

    A database that was analyzed while empty keeps bad plans as it grows. Open connections read
    statistics when they load the schema, so long-lived ones pick them up after reconnecting.
    """
    orders = conn.execute("SELECT count(*) FROM orders").fetchone()[0]
    known = 0
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'").fetchone():
        row = conn.execute("SELECT stat FROM sqlite_stat1 WHERE tbl='orders' LIMIT 1").fetchone()
        known = int(row[0].split()[0]) if row else 0
    if orders and (force or orders >= 2 * known):
        conn.execute("PRAGMA analysis_limit=1000")
        conn.execute("ANALYZE")
        conn.commit()


def _ensure_perf_indexes(conn, path):
    is_memory = str(path) == ":memory:"
    key = None
    if not is_memory:
        try:
            st = os.stat(path)
            key = (os.path.abspath(os.fspath(path)), st.st_dev, st.st_ino)
        except OSError:
            key = None
        if key:
            with _INIT_LOCK:
                if key in _INITIALIZED_DBS:
                    return
    if not is_memory:
        mode = conn.execute("PRAGMA journal_mode").fetchone()
        if not mode or str(mode[0]).lower() != "wal":
            conn.execute("PRAGMA journal_mode=WAL")
    missing = False
    existing = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name IN "
            "('parcels_shop_number_order','evidence_shop_number_provider','shipments_combined_numbers','order_dates_created')"
        )
    }
    if len(existing) < len(_PERF_INDEXES):
        with conn:
            for ddl in _PERF_INDEXES:
                conn.execute(ddl)
        missing = True
    if not is_memory:
        try:
            refresh_statistics(conn, force=missing)
        except sqlite3.OperationalError:
            pass  # Another process is writing. The next start or import refreshes them.
        if key:
            with _INIT_LOCK:
                _INITIALIZED_DBS.add(key)


def connect_readonly(path, *, timeout=30):
    """Open an existing tracking DB read-only, tolerating WAL DBs without an existing -shm file."""
    resolved = Path(path).resolve(strict=True)
    uri = resolved.as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    except sqlite3.OperationalError:
        conn = sqlite3.connect(resolved, timeout=timeout)
        try:
            conn.execute("PRAGMA query_only=ON")
        except Exception:
            conn.close()
            raise
    try:
        conn.row_factory = sqlite3.Row
        set_busy_timeout(conn, timeout)
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-16000")
        conn.execute("PRAGMA mmap_size=67108864")
        return conn
    except Exception:
        conn.close()
        raise


def schema_version(conn):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > 7:
        raise sqlite3.DatabaseError(f"Tracking database schema version {version} is unsupported")
    return version


def connect(path, *, timeout=30):
    # SQLite derives WAL and SHM permissions from the database. Leave existing access rules intact.
    if os.fsdecode(path) not in ("", ":memory:") and not os.path.exists(path):
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass  # Another worker created the file first.
        except OSError as error:
            raise sqlite3.OperationalError("Unable to create the tracking database") from error
    conn = sqlite3.connect(path, timeout=timeout)
    try:
        conn.row_factory = sqlite3.Row
        _apply_pragmas(conn, timeout)
        version = schema_version(conn)
        if version < 2:
            conn.execute("PRAGMA journal_mode=WAL")
            _initialize(conn)
        if version < 3:
            conn.executescript(f"""
                BEGIN IMMEDIATE;
                DROP VIEW IF EXISTS shipment_scan_stats;
                {_SCAN_STATS_VIEW}
                INSERT OR REPLACE INTO shipment_summary SELECT * FROM shipment_scan_stats;
                DROP TRIGGER IF EXISTS summary_insert;
                DROP TRIGGER IF EXISTS summary_update;
                CREATE TRIGGER summary_insert AFTER INSERT ON shipments BEGIN
                    {_UPSERT_SCAN_SUMMARY}
                END;
                CREATE TRIGGER summary_update AFTER UPDATE OF events ON shipments
                    WHEN NEW.events IS NOT OLD.events BEGIN
                    {_UPSERT_SCAN_SUMMARY}
                END;
                CREATE TRIGGER IF NOT EXISTS summary_remove AFTER DELETE ON shipments BEGIN
                    DELETE FROM shipment_summary WHERE shop=OLD.shop AND number=OLD.number;
                END;
                CREATE INDEX IF NOT EXISTS shipment_estimate_carrier
                    ON shipments(shop,status,trim(carrier) COLLATE NOCASE);
                CREATE TABLE IF NOT EXISTS shopify_order_queue (
                    shop TEXT NOT NULL, order_id TEXT NOT NULL,
                    generation INTEGER NOT NULL, attempts INTEGER NOT NULL,
                    ready_at INTEGER NOT NULL,
                    PRIMARY KEY(shop,order_id));
                CREATE INDEX IF NOT EXISTS shopify_queue_ready
                    ON shopify_order_queue(shop,ready_at,order_id);
                CREATE TABLE IF NOT EXISTS shopify_webhook_receipts (
                    shop TEXT NOT NULL, delivery_hash BLOB NOT NULL, expires_at INTEGER NOT NULL,
                    PRIMARY KEY(shop,delivery_hash));
                CREATE INDEX IF NOT EXISTS shopify_receipts_expiry ON shopify_webhook_receipts(expires_at);
                PRAGMA user_version=3;
                COMMIT;
            """)
        if version < 4:
            conn.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS order_customer (
                    shop TEXT NOT NULL, order_id TEXT NOT NULL,
                    customer_id TEXT NOT NULL CHECK(
                        length(customer_id) BETWEEN 1 AND 20 AND
                        substr(customer_id,1,1) BETWEEN '1' AND '9' AND
                        customer_id NOT GLOB '*[^0-9]*'
                    ),
                    PRIMARY KEY(shop,order_id),
                    FOREIGN KEY(shop,order_id) REFERENCES orders ON DELETE CASCADE);
                CREATE INDEX IF NOT EXISTS customer_orders ON order_customer(shop,customer_id);
                CREATE INDEX IF NOT EXISTS provider_number_scope ON shipments(upper(trim(number)), shop);
                PRAGMA user_version=4;
                COMMIT;
            """)
        if version < 5:
            conn.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS shipment_products (
                    shop TEXT NOT NULL, order_id TEXT NOT NULL, number TEXT NOT NULL,
                    position INTEGER NOT NULL, title TEXT NOT NULL, variant TEXT,
                    quantity INTEGER NOT NULL CHECK(quantity > 0), image_url TEXT, product_url TEXT,
                    PRIMARY KEY(shop,order_id,number,position),
                    FOREIGN KEY(shop,order_id,number) REFERENCES parcels ON DELETE CASCADE);
                CREATE INDEX IF NOT EXISTS parcel_number_nocase ON parcels(shop,number COLLATE NOCASE);
                CREATE TABLE IF NOT EXISTS shipment_last_mile (
                    shop TEXT NOT NULL, number TEXT NOT NULL, carrier TEXT NOT NULL, suffix TEXT,
                    PRIMARY KEY(shop,number),
                    FOREIGN KEY(shop,number) REFERENCES shipments(shop,number) ON DELETE CASCADE);
                PRAGMA user_version=5;
                COMMIT;
            """)
        if version < 6:
            conn.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS order_dates (
                    shop TEXT NOT NULL, order_id TEXT NOT NULL, created_date TEXT NOT NULL
                        CHECK(created_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
                    PRIMARY KEY(shop,order_id),
                    FOREIGN KEY(shop,order_id) REFERENCES orders ON DELETE CASCADE);
                PRAGMA user_version=6;
                COMMIT;
            """)
        if version < 7:
            conn.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS notification_tracking_evidence (
                    shop TEXT NOT NULL, order_id TEXT NOT NULL, number TEXT NOT NULL,
                    provider TEXT NOT NULL, status TEXT NOT NULL, checked_at INTEGER NOT NULL,
                    PRIMARY KEY(shop,order_id,number,provider),
                    FOREIGN KEY(shop,order_id,number) REFERENCES parcels ON DELETE CASCADE);
                PRAGMA user_version=7;
                COMMIT;
            """)
        _ensure_perf_indexes(conn, path)
        return conn
    except Exception:
        conn.close()
        raise


def _initialize(conn):
    conn.executescript("""
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS orders (
            shop TEXT, order_id TEXT, name TEXT, email_hash TEXT,
            PRIMARY KEY(shop,order_id));
        CREATE INDEX IF NOT EXISTS lookup ON orders(shop,name,email_hash);
        CREATE TABLE IF NOT EXISTS shipments (
            shop TEXT, number TEXT, carrier TEXT, status TEXT, events TEXT,
            eta TEXT, provider_updated INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(shop,number));
        CREATE TABLE IF NOT EXISTS parcels (
            shop TEXT, order_id TEXT, number TEXT, PRIMARY KEY(shop,order_id,number),
            FOREIGN KEY(shop,order_id) REFERENCES orders ON DELETE CASCADE,
            FOREIGN KEY(shop,number) REFERENCES shipments ON DELETE CASCADE);
        CREATE INDEX IF NOT EXISTS parcel_number ON parcels(shop,number);
        CREATE INDEX IF NOT EXISTS shipment_status ON shipments(shop,status,carrier);
        CREATE TABLE IF NOT EXISTS lookup_daily (
            shop TEXT, day TEXT, lookups INTEGER DEFAULT 0, matched INTEGER DEFAULT 0, PRIMARY KEY(shop,day));
        CREATE TABLE IF NOT EXISTS shop_settings (shop TEXT PRIMARY KEY, settings TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS lookup_rate (bucket INTEGER, client TEXT, hits INTEGER, PRIMARY KEY(bucket,client));
        CREATE TABLE IF NOT EXISTS shipment_summary (
            shop TEXT, number TEXT, last_scan TEXT, scan_count INTEGER NOT NULL,
            last_scan_ts INTEGER, PRIMARY KEY(shop,number));
        CREATE INDEX IF NOT EXISTS scan_time ON shipment_summary(shop,last_scan_ts);
        CREATE INDEX IF NOT EXISTS lookup_by_carrier ON shipments(shop,carrier,status);
        PRAGMA user_version=2;
        COMMIT;
    """)


def email_hash(value):
    return hashlib.sha256((value or '').strip().casefold().encode()).hexdigest()


def _order_date(value):
    if not isinstance(value, str):
        return None
    try:
        if len(value) == 10:
            result = date.fromisoformat(value)
        elif value[10:11] == "T":
            instant = datetime.fromisoformat(value)
            if instant.tzinfo is None:
                return None
            result = instant.date()
        else:
            return None
    except ValueError:
        return None
    canonical = result.isoformat()
    return canonical if canonical == value[:10] else None


def _upsert_shipment(conn, shop, number, item):
    carrier = item.get("carrier") or ""
    status = item.get("status") or "unknown"
    events = item.get("events") or []
    eta = item.get("eta")
    existing = conn.execute("""
        SELECT carrier,status,events,eta,provider_updated FROM shipments WHERE shop=? AND number=?
    """, (shop, number)).fetchone()
    if existing is None:
        conn.execute("""
            INSERT INTO shipments(shop,number,carrier,status,events,eta) VALUES(?,?,?,?,?,?)
        """, (shop, number, carrier, status, json.dumps(events, ensure_ascii=False), eta))
        return
    old_carrier, old_status, old_raw_events, old_eta, provider_updated = existing
    old_events = decode_events(old_raw_events)
    same_carrier = (old_carrier or "").strip().casefold() == carrier.strip().casefold()
    if same_carrier:
        status, events, eta = reconcile_snapshot(
            old_status, old_events, old_eta, status, events, eta,
            from_shopify=True, shopify_only=not provider_updated,
        )
    else:
        provider_updated = 0
        conn.execute("DELETE FROM notification_tracking_evidence WHERE shop=? AND number=?", (shop, number))
        conn.execute("DELETE FROM shipment_last_mile WHERE shop=? AND number=?", (shop, number))
    if same_carrier and (carrier, status, events, eta) == (old_carrier, old_status, old_events, old_eta):
        return
    conn.execute("""
        UPDATE shipments SET carrier=?,status=?,events=?,eta=?,provider_updated=? WHERE shop=? AND number=?
    """, (carrier, status, old_raw_events if events == old_events else json.dumps(events, ensure_ascii=False),
          eta, provider_updated, shop, number))


def replace_order(conn, shop, order_id, order_name, email, shipments, *, customer_id=None, created_at=None):
    conn.execute(
        """INSERT INTO orders VALUES(?,?,?,?)
           ON CONFLICT(shop,order_id) DO UPDATE SET name=excluded.name,email_hash=excluded.email_hash
           WHERE name IS NOT excluded.name OR email_hash IS NOT excluded.email_hash""",
        (shop, order_id, order_name.strip().lstrip('#').casefold(), email_hash(email)),
    )
    if created_date := _order_date(created_at):
        conn.execute("""
            INSERT INTO order_dates(shop,order_id,created_date) VALUES(?,?,?)
            ON CONFLICT(shop,order_id) DO UPDATE SET created_date=excluded.created_date
            WHERE created_date IS NOT excluded.created_date
        """, (shop, order_id, created_date))
    if customer_id is None:
        conn.execute("DELETE FROM order_customer WHERE shop=? AND order_id=?", (shop, order_id))
    else:
        conn.execute("""
            INSERT INTO order_customer(shop,order_id,customer_id) VALUES(?,?,?)
            ON CONFLICT(shop,order_id) DO UPDATE SET customer_id=excluded.customer_id
            WHERE customer_id IS NOT excluded.customer_id
        """, (shop, order_id, customer_id))
    old = {row[0] for row in conn.execute("SELECT number FROM parcels WHERE shop=? AND order_id=?", (shop, order_id))}
    for item in shipments:
        number = item['number'].strip()
        if not number:
            continue
        old.discard(number)
        _upsert_shipment(conn, shop, number, item)
        conn.execute("INSERT OR IGNORE INTO parcels VALUES(?,?,?)", (shop, order_id, number))
        if "products" in item:
            new_rows = [
                (position, product["title"], product.get("variant"),
                 product["quantity"], product.get("image_url"), product.get("product_url"))
                for position, product in enumerate(item["products"])
            ]
            existing_rows = [
                tuple(r) for r in conn.execute(
                    """SELECT position,title,variant,quantity,image_url,product_url FROM shipment_products
                       WHERE shop=? AND order_id=? AND number=? ORDER BY position""",
                    (shop, order_id, number),
                )
            ]
            if existing_rows != new_rows:
                conn.execute("DELETE FROM shipment_products WHERE shop=? AND order_id=? AND number=?",
                             (shop, order_id, number))
                if new_rows:
                    conn.executemany("""INSERT INTO shipment_products VALUES(?,?,?,?,?,?,?,?,?)""", [
                        (shop, order_id, number, *row) for row in new_rows
                    ])
    for number in old:
        conn.execute("DELETE FROM parcels WHERE shop=? AND order_id=? AND number=?",
                     (shop, order_id, number))
        conn.execute("""DELETE FROM shipments WHERE shop=? AND number=? AND NOT EXISTS
            (SELECT 1 FROM parcels WHERE shop=? AND number=?)""",(shop,number,shop,number))


# Use the case-insensitive parcel index even on installations without SQLite
# statistics. Check ownership and read private order data in the same statement.
_PARCEL_ORDER_ID = """
    SELECT min(order_id) FROM parcels INDEXED BY parcel_number_nocase
    WHERE shop=:shop AND number=:number COLLATE NOCASE
    HAVING min(order_id)=max(order_id)
"""


def shipment_products(conn, shop, number):
    """Return verified parcel contents only when the number resolves to one order."""
    rows = conn.execute(f"""
        SELECT title,variant,quantity,image_url,product_url FROM shipment_products
        WHERE shop=:shop AND order_id=({_PARCEL_ORDER_ID}) AND number=:number COLLATE NOCASE
        ORDER BY position
    """, {"shop": shop, "number": number})
    return [dict(row) for row in rows]


def parcel_order_date(conn, shop, number):
    """Return the order creation date for a parcel associated with a single order."""
    row = conn.execute(f"""
        SELECT created_date FROM order_dates
        WHERE shop=:shop AND order_id=({_PARCEL_ORDER_ID})
    """, {"shop": shop, "number": number}).fetchone()
    return _order_date(row[0]) if row else None


def parcel_order_name(conn, shop, number):
    """Return the order heading for a tracking-only lookup with one owner."""
    row = conn.execute(f"""
        SELECT name FROM orders WHERE shop=:shop AND order_id=({_PARCEL_ORDER_ID})
    """, {"shop": shop, "number": number}).fetchone()
    return row[0] if row else None
