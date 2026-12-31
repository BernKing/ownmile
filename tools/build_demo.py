"""Generate a static gallery. Only synthetic in-memory orders and repository themes are used."""
from contextlib import closing
from unittest.mock import patch
import json
import os
from pathlib import Path
import shutil
import sys

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))
OUTPUT = BASE / "dist/demo"
SHOP = "demo.myshopify.com"
STAGES = {"in_transit": "In transit", "available_for_pickup": "Ready for pickup",
          "delivery_failed": "Delivery failed", "delivered": "Delivered"}


def build():
    from ownmile.storefront import customer_ui, styles, themes
    from ownmile.tracking import db
    from ownmile.tracking.i18n import LANGUAGES

    gallery = {}
    for slug, theme in themes.themes_info().items():
        if slug not in themes.BUILTIN_META:
            continue
        gallery[slug] = dict(name=theme.name, description=theme.description,
                             css=themes.export_theme(slug)[1])
    pages = {}
    with closing(db.connect(":memory:")) as conn:
        settings = dict(intro=dict.fromkeys(LANGUAGES, ""), typography="minimal", show_tracking_lookup=False, show_route_visual=True,
                        show_order_heading=True, show_support_contact=False)
        conn.execute("INSERT INTO shop_settings VALUES(?,?)", (SHOP, json.dumps(settings)))
        for idx, stage in enumerate(STAGES):
            ref = f"#{4821+idx}"
            events = ["info_received", "picked_up", "in_transit"]
            if stage != events[-1]:
                events += ["out_for_delivery", stage]
            parcel = dict(number=f"DEMO1000{idx}", status=stage, carrier="DHL",
                          events=[dict(time=f"2026-11-{18+i}", status=s) for i, s in enumerate(events)],
                          products=[dict(title="Stoneware mug", variant="Sand", quantity=1)])
            db.replace_order(conn, SHOP, str(idx+1), ref, "sample@example.test", [parcel], created_at="2026-11-17")
            pages[stage] = {}
            for lang in LANGUAGES:
                html = customer_ui.render(conn, SHOP, "Example Store", "demo", lang, ref, "sample@example.test")
                body = html[html.index("<body"):html.index("</body>")]
                # Only expose results. No editable fields or navigable URLs inside the preview.
                body = body[:body.index('<div class="lookup-forms')] + body[body.index('<div class="results"'):]
                if 'class="intro"' in body or '<form' in body or 'href=' in body or '<script' in body:
                    raise ValueError("Unexpected interactive content in public snapshot")
                pages[stage][lang] = body
    data = dict(gallery=gallery, base=styles.CSS, fonts=styles.editorial_fonts(),
                stages=STAGES, languages=LANGUAGES, pages=pages)
    template = (BASE / "tools/gallery.html").read_text()
    html = template.replace("/*DATA*/", json.dumps(data, ensure_ascii=False).replace("<", r"\u003c"))
    html = html.replace("<!--LOGO-->", (BASE / "ownmile/assets/logo.svg").read_text())
    OUTPUT.mkdir(exist_ok=True, parents=True)
    (OUTPUT / "index.html").write_text(html)
    shutil.copyfile(BASE / "setup.html", OUTPUT / "setup.html")
    print(f"{len(gallery)} themes · {len(STAGES)} shipments · {len(LANGUAGES)} languages · {OUTPUT}")


if __name__ == "__main__":
    with patch.dict(os.environ, {}, clear=True):
        build()
