"""Project stored carrier scans into the headline and timeline shared by customer and support views."""

from datetime import datetime, UTC
from functools import lru_cache

from ownmile.tracking.filters import canonical_status, public_milestones
from ownmile.tracking.shipment_history import decode_events

_EARLY_STATES = {"unknown", "pending", "info_received"}
DETAIL_STATES = {
    "available_for_pickup", "delivery_attempted", "delivery_failed", "exception",
    "delayed", "return_scheduled", "return_in_progress", "returned", "expired",
}


@lru_cache(maxsize=8192)
def _parse_chronology(stamp_str):
    stamp = datetime.fromisoformat(stamp_str)
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def _chronology(event):
    return _parse_chronology(event["time"])


def event_day(event):
    # Preserve chronological date order without exposing a carrier's time zone.
    try:
        return _parse_chronology(event["time"]).astimezone(UTC).date().isoformat()
    except OverflowError:
        return event["time"][:10]


_DELIVERY_ATTEMPTS = {"delivery_attempted", "delivery_failed"}


def _has_description(event):
    t = event.get("text")
    if isinstance(t, str) and t.strip():
        return True
    d = event.get("description")
    return isinstance(d, str) and bool(d.strip())


@lru_cache(maxsize=8192)
def _utc_day_str(value):
    try:
        moment = datetime.fromisoformat(value.strip().replace("z", "Z").replace("Z", "+00:00"))
        return (moment.astimezone(UTC) if moment.tzinfo else moment).date()
    except (ValueError, OverflowError):
        return None


def _utc_day(value):
    if not isinstance(value, str):
        return None
    return _utc_day_str(value)


def _without_echoes(raw):
    """Drop text-less copies of a described scan from the same day.

    Imported histories can repeat a carrier scan with no description and a shifted
    clock, which reads as a second "in transit" or a second delivery attempt.
    """
    if not isinstance(raw, (list, tuple)):
        return raw
    described = {}
    has_undescribed = False
    for event in raw:
        if isinstance(event, dict):
            if _has_description(event):
                day = _utc_day(event.get("time"))
                if day is not None:
                    status = event.get("status")
                    # A description can establish a scan even without a carrier status code.
                    described.setdefault(day, set()).add(status if isinstance(status, str) else None)
            else:
                has_undescribed = True
    if not has_undescribed or not described:
        return raw
    kept = []
    for event in raw:
        if isinstance(event, dict) and not _has_description(event):
            statuses = described.get(_utc_day(event.get("time")))
            if statuses:
                status = event.get("status")
                if isinstance(status, (str, type(None))) and (
                    status in statuses or status == "in_transit"
                    or status in _DELIVERY_ATTEMPTS and statuses & _DELIVERY_ATTEMPTS
                ):
                    continue
        kept.append(event)
    return kept


def shipment_milestones(raw, status, settings):
    if isinstance(raw, str):
        raw = decode_events(raw)
    raw = _without_echoes(raw)
    keywords = settings.get("hide_keywords", ())
    if keywords:
        observed, visible = public_milestones(raw, keywords, include_details=True, return_both=True)
        observed.sort(key=_chronology, reverse=True)
        visible.sort(key=_chronology, reverse=True)
    else:
        observed = public_milestones(raw, include_details=True)
        observed.sort(key=_chronology, reverse=True)
        visible = observed
    return _status(status, observed), visible


def _status(raw_status, observed):
    state = canonical_status(raw_status)
    if state == "carrier_update":
        state = "unknown"
    latest = next((event["status"] for event in observed if event["status"] != "carrier_update"), None)
    if latest is None:
        return state
    if (state in {"unknown", "pending"} and latest == "info_received"
            or state in _EARLY_STATES and latest not in _EARLY_STATES
            or state == "in_transit" and latest in (DETAIL_STATES | {"customs_cleared", "delivered", "out_for_delivery"})
            or state in {"returned", "return_in_progress"} and latest == "return_scheduled"
            or state == "returned" and latest == "return_in_progress"):
        return latest
    return state
