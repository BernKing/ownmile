"""Shared storefront masthead for the customer tracking page."""
from base64 import b64encode
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

from ownmile.operations.tracking_settings import safe_url

_LOGO_CACHE: dict[str, tuple[tuple[int, int], str]] = {}
_MIME = {".png": "image/png", ".webp": "image/webp", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".svg": "image/svg+xml"}


def _local_logo(path_str: str) -> str:
    if not isinstance(path_str, str) or not path_str.strip():
        return ""
    path = Path(path_str)
    mime = _MIME.get(path.suffix.lower())
    if not mime:
        return ""
    try:
        st = path.stat()
        stamp = (st.st_mtime_ns, st.st_size)
        key = str(path)
        cached = _LOGO_CACHE.get(key)
        if cached and cached[0] == stamp:
            return cached[1]
        uri = f"data:{mime};base64," + b64encode(path.read_bytes()).decode("ascii")
        _LOGO_CACHE[key] = (stamp, uri)
        return uri
    except OSError:
        return ""


def render(settings, brand, nav=""):
    # The caller has already escaped brand and rendered the locale links.
    logo = ""
    if settings.get("show_logo", True):
        try:
            url = safe_url(settings.get("logo_url", ""))
        except ValueError:
            url = ""
        if url and urlsplit(url).netloc == "cdn.shopify.com":
            logo = escape(url)
        elif settings.get("logo_file"):
            logo = _local_logo(settings["logo_file"])
    mark = f'<img width="80" height="80" src="{logo}" alt="{brand}" referrerpolicy="no-referrer">' if logo else f'<strong class="brand">{brand}</strong>'
    links = []
    for label, url in settings.get("header_links", []):
        try:
            href = safe_url(url)
        except ValueError:
            continue
        if href and label:
            links.append(f'<a href="{escape(href)}" rel="noreferrer">{escape(label)}</a>')
    menu = f'<nav class="collections">{"".join(links)}</nav>' if links else ""
    return f"""<style>
.site-header .wrap.masthead{{display:flex;flex-direction:row;align-items:center;gap:clamp(12px,2vw,32px);max-width:1200px;margin:auto}}
.masthead img{{display:block;object-fit:contain}}
.masthead .collections{{display:flex;align-items:center;gap:clamp(12px,2vw,32px);flex:1}}
.masthead .collections a{{color:#283644;font-weight:650;text-decoration:none;white-space:nowrap;font-size:.94rem}}
.masthead .locales{{margin-inline-start:auto}}
@media(max-width:980px){{.site-header .wrap.masthead{{flex-wrap:wrap;gap:.25rem .75rem}}.masthead img{{width:4rem;height:4rem}}.masthead .collections{{order:3;width:100%;flex:auto;overflow-x:auto;padding-bottom:8px}}}}
</style><header class="site-header"><div class="wrap masthead">{mark}{menu}<nav class="locales">{nav}</nav></div></header>"""
