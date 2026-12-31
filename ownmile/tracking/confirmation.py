"""Decide when recent carrier readings confirm a stored status."""


class TrackerUnavailable(Exception):
    pass


STATUS = {
    "info_received": "INFO_RECEIVED", "picked_up": "IN_TRANSIT",
    "in_transit": "IN_TRANSIT", "customs_processing": "IN_TRANSIT",
    "customs_cleared": "IN_TRANSIT", "out_for_delivery": "OUT_FOR_DELIVERY",
    "available_for_pickup": "READY_FOR_PICKUP", "delivered": "DELIVERED",
    "delivery_attempted": "FAILED_ATTEMPT", "delivery_failed": "FAILED_ATTEMPT",
    "exception": "EXCEPTION", "delayed": "EXCEPTION", "expired": "EXPIRED",
    "returned": "EXCEPTION", "return_in_progress": "EXCEPTION",
}


PROVIDERS = {"17track", "lastscanned"}


def confirmed_status(headline, evidence):
    """Return the notification status when every recent carrier reading agrees."""
    status = STATUS.get(headline)
    if status and {STATUS.get(state) for state in evidence} == {status}:
        return status
    return None
