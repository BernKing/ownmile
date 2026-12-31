"""Built-in customer copy. Load once at startup, never from a requested path."""
import json
from pathlib import Path
import re

LANGUAGES = {
    "pt": "Português", "es": "Español", "pl": "Polski", "cs": "Čeština", "en": "English",
    "fr": "Français", "it": "Italiano", "de": "Deutsch", "fi": "Suomi", "nl": "Nederlands",
}
_DIRECTORY = Path(__file__).with_name("locales")
_CATALOG = {lang: json.loads((_DIRECTORY / f"{lang}.json").read_text(encoding="utf-8")) for lang in LANGUAGES}


def section(key):
    return {lang: catalog[key] for lang, catalog in _CATALOG.items()}


def editor_languages(default, allowed):
    return allowed or (default,)


def select_language(default, allowed, query, mount="", page_language=""):
    """Prefer an explicit selection, then a signed Shopify locale prefix, then the storefront page language."""
    if not allowed:
        return default
    values = query.get("lang")
    if values is None:
        values = [mount.split("/", 2)[1] if mount.count("/") == 3 else re.split("[,;]", page_language)[0].strip()]
    if len(values) != 1 or not re.fullmatch(r"[a-zA-Z]{2}(?:[-_][a-zA-Z]{2})?", values[0]):
        return default
    lang = values[0][:2].lower()
    return lang if lang in allowed else default
