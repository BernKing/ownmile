"""Reconcile overlapping shipment observations from Shopify and carrier APIs."""

from datetime import datetime, UTC
import json

from ownmile.tracking.filters import _placeholder_event, canonical_status, public_milestones


_MILESTONE_ORDER = {
    "unknown": 0, "carrier_update": 0, "pending": 1, "info_received": 2,
    "picked_up": 3, "in_transit": 4, "customs_processing": 5, "customs_cleared": 5,
    "out_for_delivery": 6, "exception": 6, "delayed": 6,
    "available_for_pickup": 7, "delivery_attempted": 7, "delivery_failed": 7,
    "return_scheduled": 8, "return_in_progress": 9, "delivered": 10, "returned": 10,
}
_EARLY = {"unknown", "carrier_update", "pending", "info_received"}
_TERMINAL = {"delivered", "returned"}
_SCAN_STATES = {
    "in_transit": {"picked_up", "in_transit", "customs_processing", "customs_cleared"},
    "exception": {"exception", "delayed", "delivery_attempted", "delivery_failed", "return_scheduled", "return_in_progress"},
}


def decode_events(value):
    try:
        events = json.loads(value) if value else []
    except (ValueError, TypeError, RecursionError):
        return []
    return events if isinstance(events, list) else []


def scan_time(value):
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00"))
        if len(value) == 10:
            return moment, 0
        if moment.tzinfo is None:
            return moment, 1
        return moment.astimezone(UTC).replace(tzinfo=None), 2
    except (ValueError, OverflowError):
        return None


def compare_scans(incoming, stored):
    if incoming is None or stored is None:
        return None
    first, first_precision = incoming
    second, second_precision = stored
    if first_precision == second_precision == 2 or first_precision == second_precision == 1:
        return (first > second) - (first < second)
    # A calendar-only scan or a local time cannot establish order against a
    # more precise reading from the same date.
    if first.date() != second.date():
        return (first.date() > second.date()) - (first.date() < second.date())
    return 0 if first_precision == second_precision == 0 else None


def _event_key(event):
    if not isinstance(event, dict):
        return None
    stamp = scan_time(event.get("time"))
    if stamp is None:
        return None
    return stamp, canonical_status(event.get("status"))


def _description(event):
    text = event.get("text") or event.get("description")
    return " ".join(text.split()) if isinstance(text, str) else ""


def merge_events(stored, incoming):
    merged = list(stored)
    positions = {}
    for index, event in enumerate(stored):
        key = _event_key(event)
        if key is not None:
            positions.setdefault(key, {})[_description(event)] = index
    for event in incoming:
        key = _event_key(event)
        if key is None:
            continue
        description = _description(event)
        equivalents = positions.setdefault(key, {})
        if description in equivalents or (not description and equivalents):
            continue
        if "" in equivalents:
            index = equivalents.pop("")
            merged[index] = {**merged[index], **event}
        else:
            index = len(merged)
            merged.append(event)
        equivalents[description] = index
    return merged


def _latest(milestones, states=None):
    return max(
        (stamp for event in milestones
         if event["status"] not in _EARLY and (states is None or event["status"] in states)
         if (stamp := scan_time(event["time"])) is not None),
        default=None,
    )


def _newest(milestones, states):
    return max((stamp for event in milestones if event["status"] in states
                if (stamp := scan_time(event["time"])) is not None), default=None)


def _described(stored_events, events, states):
    """Whether any carrier scan in these states carries a real description."""
    for event in (*stored_events, *events):
        if not isinstance(event, dict) or canonical_status(event.get("status")) not in states:
            continue
        for field in ("text", "description"):
            text = event.get(field)
            if isinstance(text, str) and text.strip() and not _placeholder_event((" ".join(text.split()),)):
                return True
    return False


def reconcile_snapshot(stored_status, stored_events, stored_eta, status, events, eta, *,
                       from_shopify=False, shopify_only=False):
    """Keep historical scans and require dated evidence for a competing current status."""
    current, candidate = canonical_status(stored_status), canonical_status(status)
    existing_milestones = public_milestones(stored_events)
    received_milestones = public_milestones(events)
    previous_scan = _latest(existing_milestones)
    latest_scan = _latest(received_milestones)
    candidate_scan = _latest(received_milestones, _SCAN_STATES.get(candidate, {candidate}))
    current_scan = _latest(existing_milestones, _SCAN_STATES.get(current, {current}))
    current_order = _MILESTONE_ORDER.get(current, 0)
    candidate_order = _MILESTONE_ORDER.get(candidate, 0)
    comparison = compare_scans(candidate_scan, previous_scan)
    timing = compare_scans(latest_scan, previous_scan)

    headline = stored_status
    if from_shopify and candidate == "delivered":
        # Shopify remains authoritative for its explicit delivery confirmation.
        headline = status
    elif candidate != current and current not in _TERMINAL:
        if candidate in _EARLY:
            advance = current in _EARLY and candidate_order > current_order or (
                # A bare "in transit" stamp (historical import, Shopify fulfillment) is not a carrier scan.
                # When the carrier's only described scans say it has just the label, trust the carrier.
                not from_shopify and candidate == "info_received"
                and current in _SCAN_STATES["in_transit"]
                and compare_scans(_newest(received_milestones, {"info_received"}),
                                  _newest(existing_milestones, _SCAN_STATES["in_transit"])) == 1
                and not _described(stored_events, events, _SCAN_STATES["in_transit"]))
        elif candidate == "expired":
            advance = previous_scan is None or timing in (0, 1)
        else:
            advance = (
                (comparison == 1 and (current_scan is not None or candidate_order >= current_order))
                or (comparison == 0 and candidate_order > current_order)
                or (previous_scan is None and (candidate_scan is not None or candidate_order > current_order))
                or (shopify_only and latest_scan is None and candidate_order > current_order)
            )
        if advance:
            headline = status

    estimate = stored_eta
    headline_state = canonical_status(headline)
    matches_headline = candidate == headline_state or (candidate == "unknown" and stored_eta is None)
    current_estimate = (
        previous_scan is None or comparison in (0, 1)
        or (shopify_only and latest_scan is None)
        or (stored_eta is None and timing != -1)
    )
    if eta and headline_state not in _TERMINAL and matches_headline and current_estimate:
        estimate = eta
    return headline, merge_events(stored_events, events), estimate
