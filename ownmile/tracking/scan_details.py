"""Localized timeline text for explicit carrier phrases that add detail to a transit scan.

Only the fixed labels below are ever shown: the carrier text is used to pick a label,
never displayed, so facility names, origin cities or tracking numbers cannot leak.
A phrase matches the start of a carrier description up to its first separator
(", Carrier Tracking Number: …", ", Portugal", ". The shipping process …").
"""
from functools import lru_cache
import re

from ownmile.tracking.i18n import section

_PHRASES = {
    # Carrier has the parcel / its data.
    "information about the item received": "info",
    "shipment picked up": "collected",
    "acceptance": "collected",
    "item has been collected": "collected",
    "item accepted": "collected",
    # Origin-side sorting.
    "arrived at the port of origin": "hub",
    "arrived at sorting center": "hub",
    "arrived at sorting centre": "hub",
    "shipment arrived at facility and measured": "hub",
    "arrive at overseas processing center": "hub",
    "item inbound in sorting center": "hub",
    "arrive at transit center": "hub",
    "parcel arrives at sorting center": "hub",
    "depart from facility to service provider": "departure",
    "item outbound in sorting center": "departure",
    "item departed from origin": "departure",
    "departed sunyou facility": "departure",
    "parcels outbound from sorting center": "departure",
    "released from export customs": "export",
    # Air leg.
    "hand over to airline": "airport",
    "arrive at international airport to abroad": "airport",
    "arrived export airport": "airport",
    "departed from port of origin": "flight",
    "departed from the port of origin": "flight",
    "departure from the original airport": "flight",
    "item flight departure": "flight",
    "connecting flights flight takeoff": "flight",
    "shipment departed from original country": "flight",
    "arrived at destination country airport": "destination",
    "arrived in destination country": "destination",
    "arrived at the destination country": "destination",
    "arrival to the destination airport": "destination",
    "item flight landing": "destination",
    "initial landing": "destination",
    "arrived at import airport": "destination",
    "noa-notification of arrival from gha": "destination",
    # Destination customs.
    "customs clearance agent received the shipment in destnation country": "customs",
    "customs clearance agent received the shipment in destination country": "customs",
    "inbound to customs temporary warehouse": "customs",
    "customs clearance in process": "customs",
    "released from customs": "released",
    "released from import customs": "released",
    # Local carrier.
    "prepared for last mile handover": "handoff_ready",
    "handed over to the local carrier": "handoff",
    "handed over to last mile carrier": "handoff",
    "hand over to last mile": "handoff",
    "delivery to local courier": "handoff",
    "local courier has received the parcel": "handoff",
    "parcel has been accepted by last mile": "handoff",
    "arrived at the delivery company": "handoff",
    "arrived at the processing center of the last mile provider": "handoff",
    "pendiente de recepción en ctt express": "awaiting_local",
    "arrival at operations centre": "local_hub",
    "arrived at the delivery office": "local_hub",
    "being processed at local sorting center": "local_hub",
    "domestic allocation has begun": "local_hub",
    "departure from operations centre": "local_departure",
    "departed from the delivery office": "local_departure",
    "item held at operations centre": "held",
    "almacenado temporalmente": "held",
    "incidencia en el reparto": "incident",
    "nuevo reparto": "redelivery",
}
LABELS = section("scan")

_LEAD = re.compile(r"^(.*?)(?:[,;:]|\.\s|\.?$)")


@lru_cache(maxsize=4096)
def _scan_detail_str(description):
    phrase = " ".join(description.strip().casefold().split())
    exact = _PHRASES.get(phrase.rstrip("."))
    if exact:
        return exact
    lead = _LEAD.match(phrase)
    return _PHRASES.get(lead[1].strip().rstrip(".")) if lead else None


def scan_detail(description):
    if not isinstance(description, str):
        return None
    return _scan_detail_str(description)
