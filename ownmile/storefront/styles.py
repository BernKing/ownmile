"""Inline the customer page styles and scope them for Shopify's theme layout."""

from base64 import b64encode
from functools import cache, lru_cache
from pathlib import Path
import re

from ownmile.storefront import themes


ASSETS = Path(__file__).resolve().parents[1] / "assets"
CSS = (ASSETS / "customer.css").read_text(encoding="utf-8")
_HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}")


@cache
def _colors(raw, default):
    color = raw if isinstance(raw, str) and _HEX_COLOR.fullmatch(raw) else default
    rgb = [int(color[offset:offset + 2], 16) / 255 for offset in (1, 3, 5)]
    linear = [value / 12.92 if value <= .04045 else ((value + .055) / 1.055) ** 2.4 for value in rgb]
    luminance = sum(channel * weight for channel, weight in zip(linear, (.2126, .7152, .0722)))
    return color, "#ffffff" if luminance <= .179 else "#000000", color if luminance <= .135 else "#263c30"


def accent_style(raw, progress_color=None, border_radius=None):
    accent, on_accent, ink_accent = _colors(raw, "#225346")
    progress, on_progress, progress_ink = _colors(progress_color, "#008000")
    radius = themes.radius_vars(border_radius)
    return (f"--accent:{accent};--on-accent:{on_accent};--ink-accent:{ink_accent};"
            f"--progress:{progress};--on-progress:{on_progress};--progress-ink:{progress_ink}{radius}")


@cache
def editorial_fonts():
    faces = []
    for weight in (400, 700):
        font = b64encode((ASSETS / f"montserrat-{weight}.woff2").read_bytes()).decode("ascii")
        faces.append(f"@font-face{{font-family:Montserrat;font-style:normal;font-weight:{weight};"
                     f"font-display:swap;src:url(data:font/woff2;base64,{font}) format('woff2')}}")
    return "".join(faces)


def page_css(settings):
    slug = themes.canonical_name(settings.get("theme") or settings.get("typography"))
    fonts = editorial_fonts() if slug == "editorial" else ""
    return CSS + fonts + themes.theme_rules(slug)


def theme_css(typography):
    """Isolate portal rules and preserve their pixel sizes within the theme layout."""
    slug = themes.canonical_name(typography)
    fonts = editorial_fonts() if slug == "editorial" else ""
    return fonts + _scoped(themes.theme_rules(slug))


@lru_cache(maxsize=32)
def _scoped(theme_rules):
    # Keyed on the theme text itself, so an edited theme file is picked up without a restart.
    rules = CSS + theme_rules
    rules = re.sub(r"(?<![.\w#-])(?:html\s*,\s*body|html|body)\s*\{", ":scope{", rules)
    rules = re.sub(r"(?<![.\w#-])main\s*\{", ".tracking-page{", rules)
    # Start at a numeric token boundary and bound both parts of the CSS dimension.
    rules = re.sub(r"(?<![\d.])([0-9]{1,20}(?:\.[0-9]{1,20})?|\.[0-9]{1,20})rem\b",
                   lambda match: f"{float(match[1]) * 16:g}px", rules)
    return "@scope (#tracking-portal){" + rules + "}"
