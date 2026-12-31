"""Shipment route drawing for the tracking page: inline SVG, no JavaScript.

Renders a crisp, lightweight (<0.05 ms) stylized route arc showing the parcel's
journey across 5 neutral milestones (Order -> Dispatch -> Transit -> Local -> Delivered)
without exposing origin countries, Chinese cities, supplier names, or external map JS.
"""
from __future__ import annotations

from html import escape

from ownmile.storefront.translations import COPY
from ownmile.tracking.i18n import section

_STAGE_INDEX = {
    "pending": 0,
    "unknown": 0,
    "info_received": 1,
    "picked_up": 1,
    "in_transit": 2,
    "customs_processing": 2,
    "customs_cleared": 2,
    "delayed": 2,
    "out_for_delivery": 3,
    "available_for_pickup": 3,
    "delivery_attempted": 3,
    "delivery_failed": 3,
    "delivered": 4,
}

_ATTENTION = {
    "delivery_attempted", "delivery_failed", "exception", "delayed",
    "return_scheduled", "return_in_progress", "returned", "expired",
}

_LABELS = section("route")
_ARIA = section("aria")

# Five evenly-spaced coordinates along a gentle arc inside viewBox="0 0 600 116".
_NODES = (
    (52, 74),
    (176, 46),
    (300, 32),
    (424, 46),
    (548, 74),
)

_SEGMENTS = (
    "M52 74 Q114 54 176 46",
    "M176 46 Q238 34 300 32",
    "M300 32 Q362 34 424 46",
    "M424 46 Q486 54 548 74",
)


def render(state: str, lang: str, *, local_carrier: str | None = None) -> str:
    """Return an inline, CSP-safe SVG journey strip for the given canonical state."""
    lang = lang if lang in _LABELS else "en"
    labels = list(_LABELS[lang])
    if state == "available_for_pickup":
        labels[3] = COPY[lang]["pickup_step"]
    if local_carrier:
        labels[3] += f" · {local_carrier}"
    stage = _STAGE_INDEX.get(state, 2 if state in _ATTENTION else 0)
    summary = f"{stage + 1} / {len(labels)} · {labels[stage]}"
    is_alert = state in _ATTENTION
    active_stroke = "#b45309" if is_alert else "var(--progress, #225346)"

    paths = []
    for idx, d in enumerate(_SEGMENTS):
        if idx < stage:
            paths.append(f'<path d="{d}" fill="none" stroke="{active_stroke}" stroke-width="3.5" stroke-linecap="round"/>')
        else:
            paths.append(f'<path d="{d}" fill="none" stroke="#d5dbd7" stroke-width="2.5" stroke-dasharray="5 5" stroke-linecap="round"/>')

    dots = []
    for idx, ((x, y), text) in enumerate(zip(_NODES, labels)):
        done = idx <= stage
        current = idx == stage
        if current:
            dots.append(
                f'<circle cx="{x}" cy="{y}" r="11" fill="{active_stroke}" fill-opacity="0.16"/>'
                f'<circle cx="{x}" cy="{y}" r="6" fill="{active_stroke}" stroke="#fff" stroke-width="2"/>'
            )
        elif done:
            dots.append(f'<circle cx="{x}" cy="{y}" r="5" fill="{active_stroke}"/>')
        else:
            dots.append(f'<circle cx="{x}" cy="{y}" r="4.5" fill="#fff" stroke="#c3cbc6" stroke-width="2"/>')
        weight = "650" if current else "500"
        fill = "#1f2421" if done else "#6c736d"
        dots.append(
            f'<text x="{x}" y="{y + 24}" text-anchor="middle" font-size="11" font-weight="{weight}" fill="{fill}">'
            f'{escape(text)}</text>'
        )

    return (
        f'<figure class="route-visual" role="img" aria-label="{escape(_ARIA[lang])} · {escape(summary)}">'
        f'<svg viewBox="0 0 600 116" width="100%" height="116" aria-hidden="true">'
        f'<rect x="1" y="1" width="598" height="114" rx="10" fill="#f8faf9" stroke="#e3e8e5"/>'
        f'{"".join(paths)}{"".join(dots)}'
        f'</svg><figcaption>{escape(summary)}</figcaption></figure>'
    )
