"""Locally managed, per-store presentation settings."""

import json
import re
from html import escape
from urllib.parse import urlsplit
from ownmile.storefront.page_defaults import defaults as store_page_defaults
from ownmile.storefront import themes
from ownmile.tracking.filters import public_status, safe_status_label
from ownmile.tracking.i18n import LANGUAGES

PAGE_FIELDS = {
    "page_title": ("Page title", 90),
    "intro": ("Introduction", 400),
    "help_text": ("Help text", 600),
}
PAGE_VISIBILITY = {
    "show_tracking_lookup": "Tracking-number-only lookup",
    "show_order_heading": "Show the order number in lookup results",
    "show_progress": "Shipment progress",
    "show_history": "Tracking history",
    "show_help": "Help and frequently asked questions",
    "show_support_contact": "Customer support contact in help",
    "show_next_step": "Next-step advice under the status",
    "show_details": "Parcel details",
}
# Optional storefront features. All off until a store enables them.
OPT_IN_FEATURES = {
    "show_catalog_on_tracking": "Show the order number and items to anyone who has the tracking number",
    "show_freshness_badge": "Relative freshness pill next to status (e.g. 'Updated today', '2 days ago')",
    "show_pre_fulfillment_progress": "Pre-fulfillment 5-step progress bar with order date before shipping",
    "show_route_visual": "Route graphic with five stages. It never shows the origin.",
    "show_exception_help_cta": "Contextual support button inside pickup / failed-delivery / exception alerts",
    "show_dynamic_edd": "Dynamic historical delivery window fallback (P10–P90) on /estimate",
    "show_feedback_prompt": "Collect one satisfaction rating per delivered parcel",
}
FAQ_COUNT = 6
FAQ_LENGTHS = {"question": 100, "answer": 400}
DEFAULT_PROGRESS_COLOR = "#008000"

STATES = (
    "pending",
    "info_received",
    "picked_up",
    "in_transit",
    "customs_processing",
    "out_for_delivery",
    "available_for_pickup",
    "delivered",
    "delivery_attempted",
    "delivery_failed",
    "exception",
    "delayed",
    "return_in_progress",
    "returned",
    "expired",
    "unknown",
)


_BASE_TEMPLATE = (
    dict(
        brand="",
        header_links=[], logo_url="", show_logo=True,
        accent="#225346",
        support_url="",
        hide_keywords=[],
        products=[],
        status_labels={},
        order_eta_days=None,
        page_title={},
        intro={},
        help_text={},
        faq={},
        progress_color=DEFAULT_PROGRESS_COLOR,
    )
    | dict.fromkeys(PAGE_VISIBILITY, True)
    | dict.fromkeys(OPT_IN_FEATURES, False)
    | {"show_order_heading": False}
)
def _stored(conn, shop):
    row = conn.execute(
        "SELECT settings FROM shop_settings WHERE shop=?", (shop,)
    ).fetchone()
    if not row:
        return {}
    try:
        parsed = json.loads(row[0])
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def get(conn, shop):
    base = _BASE_TEMPLATE | store_page_defaults(shop)
    overrides = _stored(conn, shop)
    if not overrides:
        return base
    settings = base | overrides
    for key in (*PAGE_FIELDS, "faq"):
        if key in overrides:
            settings[key] = base[key] | overrides[key]
    return settings


def safe_url(value):
    if not value:
        return ""
    if not isinstance(value, str) or len(value) > 1000:
        raise ValueError("Enter a valid HTTPS link.")
    url = urlsplit(value)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.netloc.endswith(":")
        or url.port == 0
        or "\\" in value
        or any(ord(c) < 33 for c in value)
    ):
        raise ValueError("Enter a valid HTTPS link.")
    return value


def save(conn, shop, fields):
    settings = _stored(conn, shop)

    def field(key, limit):
        value = fields.get(key, [""])[0].strip()
        if len(value) > limit:
            raise ValueError("A field exceeds its length limit.")
        return value

    section = fields.get("section", [""])[0]
    if section in {"page", "labels", "upsell"}:
        lang = field("lang", 2)
        if lang not in LANGUAGES:
            raise ValueError("Unknown language.")

    if section == "page":
        for key, (_, limit) in PAGE_FIELDS.items():
            settings.setdefault(key, {})[lang] = field(key, limit)
        entries = []
        for index in range(FAQ_COUNT):
            item = {key: field(f"faq_{key}_{index}", limit) for key, limit in FAQ_LENGTHS.items()}
            if all(item.values()):
                entries.append(item)
            elif any(item.values()):
                raise ValueError("Each FAQ entry needs a question and an answer.")
        settings.setdefault("faq", {})[lang] = entries
        progress_color = field("progress_color", 7)
        if not re.fullmatch(r"#[a-fA-F0-9]{6}", progress_color):
            raise ValueError("Use a six-digit hex progress color.")
        settings["progress_color"] = progress_color.lower()
        chosen_theme = field("typography", 32)
        if chosen_theme:
            available = themes.list_themes()
            slug = themes.canonical_name(chosen_theme)
            if slug not in available:
                raise ValueError("Unknown theme preset.")
            settings["typography"] = slug
            if "theme" in get(conn, shop):
                settings["theme"] = slug
        chosen_radius = field("border_radius", 16)
        if chosen_radius:
            if chosen_radius not in themes.RADIUS_PRESETS:
                raise ValueError("Unknown border radius preset.")
            settings["border_radius"] = chosen_radius
        settings.update({key: fields.get(key) == ["1"] for key in PAGE_VISIBILITY})
    elif section == "upsell":
        from ownmile.storefront import upsell
        config = get(conn, shop).get("upsell") or {}
        catalog = upsell.load_catalog(shop, config=config)
        if not upsell.is_curated(config) or not catalog:
            raise ValueError("Refresh the curated Shopify catalog before editing.")
        picks = [handle for i in range(upsell.CARDS) if (handle := field(f"pick{i}", 255))]
        if len(set(picks)) != len(picks) or any(h not in catalog["products"] for h in picks):
            raise ValueError("Select distinct products from this store’s current catalog.")
        settings["upsell_picks"] = picks
        settings.setdefault("upsell_headings", {})[lang] = field("heading", 90)
    elif section == "features":
        settings.update({key: fields.get(key) == ["1"] for key in OPT_IN_FEATURES})
    elif section == "labels":
        status_labels = settings.setdefault("status_labels", {})
        for state in STATES:
            labels = status_labels.setdefault(state, {})
            value = field("label_" + state, 90)
            if value:
                if not safe_status_label(value, settings.get("hide_keywords", [])):
                    raise ValueError("Use a neutral status label without carrier, origin or hidden terms.")
                labels[lang] = value
            else:
                labels.pop(lang, None)
    elif section in {"", "brand"}:
        accent = field("accent", 7)
        if not re.fullmatch(r"#[a-fA-F0-9]{6}", accent):
            raise ValueError("Use a six-digit hex color.")
        if "navigation" in fields:
            links = []
            for line in field("navigation", 6000).splitlines():
                if not line.strip():
                    continue
                label, sep, url = line.partition("|")
                if not sep or not 0 < len(label.strip()) <= 60 or not url.strip() or len(links) >= 10:
                    raise ValueError("Enter up to ten navigation links as Label | HTTPS URL.")
                links.append((label.strip(), safe_url(url.strip())))
            logo = safe_url(field("logo_url", 1000))
            if logo and urlsplit(logo).netloc != "cdn.shopify.com":
                raise ValueError("Use a Shopify CDN URL for the logo.")
            settings.update(header_links=links, logo_url=logo, show_logo=fields.get("show_logo") == ["1"])
        keywords = list(
            dict.fromkeys(
                x.strip()
                for x in field("hide_keywords", 2000).splitlines()
                if x.strip()
            )
        )
        if len(keywords) > 50 or any(len(x) > 100 for x in keywords):
            raise ValueError("Enter up to 50 keywords of up to 100 characters each.")
        products = []
        for i in range(3):
            title, url = (
                field("product" + str(i), 100),
                safe_url(field("url" + str(i), 1000)),
            )
            if bool(title) != bool(url):
                raise ValueError("Each recommended product needs a title and link.")
            if title:
                products.append(dict(title=title, url=url))
        eta_fields = [field("eta_min", 3), field("eta_max", 3)]
        estimate = None
        if any(eta_fields):
            if not all(v.isascii() and v.isdecimal() for v in eta_fields):
                raise ValueError(
                    "Supply both delivery-window endpoints in calendar days."
                )
            estimate = list(map(int, eta_fields))
            if not 0 <= estimate[0] <= estimate[1] <= 365:
                raise ValueError(
                    "Delivery windows must span 0 to 365 days in ascending order."
                )
        settings.update(
            order_eta_days=estimate,
            brand=field("brand", 100),
            accent=accent,
            support_url=safe_url(field("support_url", 1000)),
            hide_keywords=keywords,
            products=products,
        )
    else:
        raise ValueError("Unknown settings section.")
    conn.execute(
        "INSERT INTO shop_settings VALUES(?,?) ON CONFLICT(shop) DO UPDATE SET settings=excluded.settings",
        (shop, json.dumps(settings)),
    )


def _input(label, name, value, kind="text", limit=None, *, hint="", placeholder="", cls=""):
    length = f' maxlength="{limit}"' if limit else ""
    holder = f' placeholder="{escape(placeholder)}"' if placeholder else ""
    note = f'<span class="field-hint">{escape(hint)}</span>' if hint else ""
    klass = f' class="{cls}"' if cls else ""
    return (
        f'<label{klass}>{escape(label)}<input autocomplete="off" type="{kind}" name="{name}"'
        f' value="{escape(value)}"{length}{holder}>{note}</label>'
    )


def _textarea(label, name, value, *, lines=3, limit=None, hint=""):
    length = f' maxlength="{limit}"' if limit else ""
    note = f'<span class="field-hint">{escape(hint)}</span>' if hint else ""
    return (
        f'<label>{escape(label)}<textarea name="{name}" rows="{lines}"{length}>'
        f'{escape(value)}</textarea>{note}</label>'
    )


def _checkbox(key, label, checked):
    state = " checked" if checked else ""
    return (f'<label class="check"><input type="checkbox" name="{key}" value="1"{state}>'
            f'<span>{escape(label)}</span></label>')


def _form_fields(section, lang, token):
    fields = {"csrf": token, "section": section, "lang": lang}
    return "".join(
        f'<input type="hidden" name="{key}" value="{escape(value)}">'
        for key, value in fields.items()
    )


def _card(anchor, title, description, section, lang, token, body, button, note=""):
    """Settings card: header, form body and a muted footer holding the save action."""
    return f'''<section class="panel editor-section" id="{anchor}">
<header class="editor-head"><h2>{title}</h2><p>{description}</p></header>
<form method="post">{_form_fields(section, lang, token)}
<div class="editor-body">{body}</div>
<footer class="editor-foot"><p>{note}</p><button class="button">{escape(button)}</button></footer>
</form></section>'''


def _group(title, description, *fields):
    note = f"<p>{description}</p>" if description else ""
    return f'<div class="form-group"><header><h3>{title}</h3>{note}</header>{"".join(fields)}</div>'


def _page_editor(settings, lang, token, code):
    localized_fields = []
    for key, (label, limit) in PAGE_FIELDS.items():
        value = settings[key].get(lang, "")
        element = _input if key == "page_title" else _textarea
        localized_fields.append(element(label, key, value, limit=limit,
                                        hint=f"Up to {limit} characters."))
    entries = settings["faq"].get(lang, [])
    faq = []
    for index in range(FAQ_COUNT):
        item = entries[index] if index < len(entries) else {}
        title = item.get("question", "")
        expanded = " open" if not index and not title else ""
        summary = (f'<summary>{escape(title)}</summary>' if title
                   else f'<summary class="placeholder">Add FAQ item {index + 1}</summary>')
        question = _input("Question", f"faq_question_{index}", title,
                          limit=FAQ_LENGTHS["question"])
        answer = _textarea("Answer", f"faq_answer_{index}", item.get("answer", ""),
                           limit=FAQ_LENGTHS["answer"])
        faq.append(f'<details{expanded}>{summary}<div>{question}{answer}</div></details>')
    toggles = "".join(_checkbox(key, label, settings[key]) for key, label in PAGE_VISIBILITY.items())
    current_theme = themes.canonical_name(settings.get("theme") or settings.get("typography"))
    theme_options = "".join(
        f'<option value="{escape(slug)}"{" selected" if slug == current_theme else ""}>'
        f'{escape(label)} — {escape(desc)}</option>'
        for slug, (label, desc) in themes.list_themes().items()
    )
    current_radius = settings.get("border_radius") or "default"
    radius_options = "".join(
        f'<option value="{escape(key)}"{" selected" if key == current_radius else ""}>{escape(label)}</option>'
        for key, (label, _, _) in themes.RADIUS_PRESETS.items()
    )
    body = f'''<div class="editor-grid"><div>
{_group(f"Customer text · {escape(LANGUAGES[lang])}", "Shown on the tracking page for this language.", *localized_fields)}
{_group("Frequently asked questions", "Clear both fields to remove an entry.", *faq)}
</div><div>
{_group("Theme &amp; display options", "Preview any theme before saving.",
        f'<label>Theme preset<select name="typography">{theme_options}</select></label>',
        f'<details><summary>Preview or download themes</summary>{themes.settings_theme_gallery(code, current_theme, lang)}</details>',
        f'<label>Card &amp; button corners<select name="border_radius">{radius_options}</select></label>',
        _input("Progress color", "progress_color", settings["progress_color"], "color", cls="color"))}
<fieldset><legend>Visible sections</legend>{toggles}</fieldset>
</div></div>'''
    return _card("page-editor", "Tracking page editor",
                 "Customer-facing copy, FAQ, theme and the sections shown on the tracking page.",
                 "page", lang, token, body, "Save tracking page",
                 f"Text and FAQ are saved for {escape(LANGUAGES[lang])}.")


def _brand_editor(settings, lang, token):
    products = []
    for index in range(3):
        item = (settings["products"] + [{}, {}, {}])[index]
        products.append('<div class="field-row">' + _input(
            f"Product {index + 1} title", f"product{index}", item.get("title", ""), limit=100) + _input(
            "Product URL", f"url{index}", item.get("url", ""), "url", 1000, placeholder="https://") + "</div>")
    minimum, maximum = settings.get("order_eta_days") or ("", "")
    body = "".join((
        _group("Identity", "",
               '<div class="field-inline">' + _input("Display name", "brand", settings["brand"], limit=100)
               + _input("Brand color", "accent", settings["accent"], "color", cls="color") + "</div>",
               _input("Logo URL (Shopify CDN)", "logo_url", settings["logo_url"], "url", 1000,
                      placeholder="https://cdn.shopify.com/…"),
               _checkbox("show_logo", "Show store logo", settings["show_logo"])),
        _group("Navigation and support", "",
               _textarea("Store menu (one Label | HTTPS URL per line)", "navigation",
                         "\n".join(f"{title} | {url}" for title, url in settings["header_links"]),
                         lines=5, limit=6000, hint="Up to ten links."),
               _input("Customer support URL", "support_url", settings["support_url"], "url", 1000,
                      placeholder="https://")),
        _group("Origin masking", "Customers see translated milestones. Raw descriptions, origin cities, "
               "supplier names, tracking IDs and carrier links stay private.",
               _textarea("Additional phrases to suppress (one per line)", "hide_keywords",
                         "\n".join(settings["hide_keywords"]), lines=4, limit=2000,
                         hint="Up to 50 phrases of up to 100 characters each.")),
        _group("Recommended products", "Up to three products shown under the tracking result.", *products),
        _group("Pre-purchase delivery window", "Calendar days from purchase, including preparation and transit. "
               "Leave both fields blank until you have an estimate for this store.",
               '<div class="field-row">' + _input("Earliest delivery (days)", "eta_min", str(minimum), "number")
               + _input("Latest delivery (days)", "eta_max", str(maximum), "number") + "</div>"),
    ))
    return _card("brand-support", "Brand and support",
                 "Store identity, menu, support link, origin masking and recommendations.",
                 "brand", lang, token, body, "Save brand and support", "Links must use HTTPS.")


def _features_editor(settings, lang, token, code):
    from ownmile.operations.operator_ui import icon

    toggles = "".join(_checkbox(key, label, settings.get(key)) for key, label in OPT_IN_FEATURES.items())
    preview = (f'<a class="button secondary sm preview-link" href="/settings/{escape(code, quote=True)}/preview?lang={escape(lang, quote=True)}'
               f'&amp;preview_features=all">{icon("eye")}Preview all features</a>')
    body = f'{preview}<fieldset><legend>Customer-facing opt-in features</legend>{toggles}</fieldset>'
    return _card("pro-features", "Tracking features",
                 "All features below are <strong>OFF by default</strong> on live stores. "
                 "Preview them safely on the demo order before turning any on.",
                 "features", lang, token, body, "Save features", "Changes apply to the live tracking page.")


def _labels_editor(settings, lang, token):
    fields = ''.join(
        _input(public_status(state, lang), f"label_{state}",
               settings["status_labels"].get(state, {}).get(lang, ""), limit=90,
               placeholder=public_status(state, lang))
        for state in STATES
    )
    return _card("customer-labels", f"Customer status labels · {escape(LANGUAGES[lang])}",
                 "Override the wording customers see for each status. Leave a field blank to use the default.",
                 "labels", lang, token, f'<div class="labels-grid">{fields}</div>', "Save labels",
                 "Labels must stay neutral: no carrier, origin or hidden terms.")


def _integrations(conn, shop, settings, lang, token):
    from ownmile.storefront import upsell
    routes = {}
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='notification_routes'").fetchone():
        routes = dict(conn.execute("SELECT channel,count(*) FROM notification_routes WHERE shop=? GROUP BY channel",
                                   (shop,)))
    channels = []
    for channel, label in (("klaviyo", "Klaviyo"), ("webhook", "Signed email webhook")):
        status = f"Capturing {routes[channel]} statuses" if channel in routes else "Capture off"
        channels.append(f'<p><strong>{label}</strong> · {status}</p>')
    config = settings.get("upsell") or {}
    curated = upsell.is_curated(config)
    catalog = upsell.load_catalog(shop, config=config) if config else None
    products = catalog["products"] if catalog else {}
    visibility = "Enabled" if settings.get("show_upsell") else "Hidden"
    summary = f"{visibility} · {len(products)} products in the current snapshot"
    command = f"ownmile upsell --shop {escape(shop)} --curated --dry-run"
    body = _group("Shipment notifications", "Only the worker can send events. Keep API keys in its environment.",
                  *channels, f'<code>ownmile notify --shop {escape(shop)} --channel klaviyo deliver</code>')
    if not curated or not products:
        body += _group("Shopify recommendations", summary,
                       "<p>Choose product handles in your store configuration, then check availability.</p>",
                       f"<code>{command}</code>")
        return (f'<section class="panel editor-section" id="integrations">'
                f'<header class="editor-head"><h2>Integrations</h2></header><div class="editor-body">{body}</div></section>')
    picks = settings.get("upsell_picks", [])
    selectors = []
    for i in range(config.get("limit", 4) if config.get("limit") in (1, 2, 3, 4) else 4):
        selected = picks[i] if i < len(picks) else ""
        options = "".join(f'<option value="{h}"{" selected" if h == selected else ""}>'
                          f'{escape(product["title"])} · {h}</option>' for h, product in products.items())
        selectors.append(f'<label>Product {i+1}<select name="pick{i}"><option value="">Automatic</option>'
                         f'{options}</select></label>')
    heading = settings.get("upsell_headings", {}).get(lang, "")
    body += _group("Shopify recommendations", summary,
                   _input("Heading", "heading", heading, limit=90,
                          placeholder=config.get("heading", {}).get(lang) or upsell.HEADINGS.get(lang, upsell.HEADINGS["en"])),
                   *selectors)
    return _card("integrations", "Integrations", "Selected products appear first, except items already purchased.",
                 "upsell", lang, token, body, "Save recommendations",
                 "Empty slots use product rules and store defaults. Visibility is set in stores.json.")


def render(conn, stores, code, lang, token, message="", *, languages=None):
    from ownmile.operations.operator_ui import icon, layout

    shop = stores[code][0]
    settings = get(conn, shop)
    lang = lang if lang in LANGUAGES else "en"
    active = ' aria-current="true"'
    locale_links = "".join(
        f'<a href="?lang={key}#page-editor"{active if key == lang else ""}>'
        f'<span>{escape(LANGUAGES[key])}</span><abbr title="{escape(LANGUAGES[key])}">{key.upper()}</abbr></a>'
        for key in (languages or LANGUAGES)
    )
    notice = (f'<p class="editor-notice" role="alert">{icon("alert")}<span>{escape(message)}</span></p>'
              if message else "")
    sections = (("pro-features", "Features"), ("page-editor", "Tracking page"),
                ("integrations", "Integrations"), ("brand-support", "Brand and support"), ("customer-labels", "Status labels"))
    section_nav = "".join(f'<a href="#{anchor}">{label}</a>' for anchor, label in sections)
    content = f'''<div class="heading report-heading"><div><h1>Settings</h1><p>Tracking page · {escape(LANGUAGES[lang])}</p></div>
<div class="actions"><a class="button secondary" href="/system/{code}">System health</a>
<a class="button secondary" href="/settings/{code}/preview?lang={lang}">{icon("eye")}Preview</a></div></div>
{notice}
<div class="settings-layout"><nav class="settings-nav" aria-label="Settings sections">{section_nav}</nav><details class="section-menu"><summary>Jump to section</summary><nav>{section_nav}</nav></details>
<div class="shop-settings">
<div class="settings-toolbar"><nav class="editor-languages" aria-label="Editing language">{locale_links}</nav></div>
{_features_editor(settings, lang, token, code)}
{_page_editor(settings, lang, token, code)}
{_integrations(conn, shop, settings, lang, token)}
{_brand_editor(settings, lang, token)}
{_labels_editor(settings, lang, token)}
</div></div>'''
    return layout(stores, "Tracking page settings", content, code, section="settings")
