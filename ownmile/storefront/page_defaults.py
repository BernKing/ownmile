"""Neutral storefront defaults merged with optional per-store overrides from stores.json."""
from __future__ import annotations

from ownmile.tracking.i18n import section
from ownmile.shopify_integration.shop_registry import store_defaults as _registry_defaults

# Default clean editorial design shared across stores unless overridden in stores.json or /settings/<code>.
DESIGN = {
    "show_order_heading": True,
    "accent": "#242424",
    "typography": "editorial",
    "show_delivery_estimate": False,
}

# Neutral localized copy shared by every store (a store entry or DB setting may override any language).
INTRO = section("intro")
HELP_TEXT = section("help")

DEFAULT_PREVIEW_PRODUCTS = [
    {"title": "Sample Product", "variant": "Standard", "quantity": 1, "image_url": "", "product_url": ""},
]


def defaults(shop: str) -> dict:
    """Return baseline storefront settings merged with any per-store defaults in stores.json."""
    base = DESIGN | {"intro": dict(INTRO), "help_text": dict(HELP_TEXT)}
    overrides = _registry_defaults(shop)
    if not overrides:
        return base
    merged = base | overrides
    for key in ("intro", "help_text", "page_title", "faq"):
        if key in overrides and isinstance(overrides[key], dict) and isinstance(base.get(key), dict):
            merged[key] = base[key] | overrides[key]
    return merged
