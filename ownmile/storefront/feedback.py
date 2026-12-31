"""Post-delivery feedback (CSAT).

Shown ONLY on delivered parcels when `show_feedback_prompt` is enabled for a store.
Keep one rating per parcel. Its hash can still be linked to shipment records.
"""
from __future__ import annotations

from datetime import datetime, UTC
from hashlib import sha256
from html import escape
import sqlite3

from ownmile.tracking.i18n import section
from ownmile.tracking.public_timeline import shipment_milestones

_COPY = section("feedback")


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS delivery_feedback (
            shop TEXT NOT NULL,
            parcel_hash TEXT NOT NULL,
            rating INTEGER NOT NULL CHECK(rating IN (1, 5)),
            day TEXT NOT NULL,
            PRIMARY KEY (shop, parcel_hash)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS feedback_shop_day ON delivery_feedback(shop, day)")


def parcel_hash(shop: str, number: str) -> str:
    return sha256(f"{shop}|{number.strip().upper()}".encode()).hexdigest()


def record(conn: sqlite3.Connection, shop: str, number: str, rating: int, *, settings=None) -> bool:
    """Persist the first rating for a parcel shown as delivered."""
    if rating not in (1, 5) or not number or len(number) > 150:
        return False
    row = conn.execute(
        "SELECT events,status FROM shipments WHERE shop=? AND number=?",
        (shop, number),
    ).fetchone()
    if not row or shipment_milestones(row[0], row[1], settings or {})[0] != "delivered":
        return False
    ensure_schema(conn)
    day = datetime.now(UTC).date().isoformat()
    with conn:
        inserted = conn.execute(
            """INSERT INTO delivery_feedback(shop, parcel_hash, rating, day) VALUES (?, ?, ?, ?)
               ON CONFLICT(shop, parcel_hash) DO NOTHING""",
            (shop, parcel_hash(shop, number), rating, day),
        )
    return bool(inserted.rowcount)


def existing_rating(conn: sqlite3.Connection, shop: str, number: str) -> int | None:
    try:
        row = conn.execute(
            "SELECT rating FROM delivery_feedback WHERE shop=? AND parcel_hash=?",
            (shop, parcel_hash(shop, number)),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return int(row[0]) if row else None


def summary(conn: sqlite3.Connection, shop: str) -> dict[str, int | float | None]:
    """Aggregate parcel ratings for operator analytics."""
    try:
        row = conn.execute(
            """SELECT COUNT(*), COALESCE(SUM(CASE WHEN rating=5 THEN 1 ELSE 0 END), 0)
               FROM delivery_feedback WHERE shop=?""",
            (shop,),
        ).fetchone()
    except sqlite3.OperationalError:
        return {"total": 0, "positive": 0, "rate": None}
    total, positive = int(row[0] or 0), int(row[1] or 0)
    return {"total": total, "positive": positive, "rate": (positive / total) if total else None}


def render_prompt(conn: sqlite3.Connection, shop: str, number: str, route: str, lang: str, *,
                  ref: str | None = None, email: str | None = None, tracking_only: bool = False) -> str:
    """Render zero-JS HTML feedback strip for a delivered parcel."""
    question, good, bad, thanks = _COPY.get(lang, _COPY["en"])
    if existing_rating(conn, shop, number) is not None:
        return f'<p class="feedback-thanks" role="status">{escape(thanks)}</p>'
    hidden = [
        '<input type="hidden" name="mode" value="feedback">',
        f'<input type="hidden" name="parcel" value="{parcel_hash(shop, number)}">',
    ]
    if tracking_only:
        hidden.append(f'<input type="hidden" name="ref" value="{escape(ref or number, quote=True)}">')
        hidden.append('<input type="hidden" name="view" value="tracking">')
    elif ref and email:
        hidden.append(f'<input type="hidden" name="ref" value="{escape(ref, quote=True)}">')
        hidden.append(f'<input type="hidden" name="email" value="{escape(email, quote=True)}">')
    fields = "".join(hidden)
    return (
        f'<form class="feedback-bar" method="post" action="{route}" aria-label="{escape(question)}">'
        f'<span>{escape(question)}</span>{fields}'
        f'<div class="feedback-actions">'
        f'<button type="submit" name="rating" value="5" class="fb-good">👍 {escape(good)}</button>'
        f'<button type="submit" name="rating" value="1" class="fb-bad">👎 {escape(bad)}</button>'
        f'</div></form>'
    )
