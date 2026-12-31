"""Pluggable, shareable CSS themes for the storefront tracking portal.

A theme is **one plain CSS file**. Its slug is the file name (``my-brand.css`` -> ``my-brand``) and an
optional header comment describes it::

    /* @theme
     * name: My Brand
     * description: Quiet neutrals with a navy accent
     * author: Jane Doe
     * version: 1.0.0
     * license: MIT
     */

The one-line form ``/* @theme name: My Brand | version: 1.0.0 */`` works too. Themes are discovered in
this order (first match wins for a slug):

1. ``$TRACKER_THEMES_DIR/*.css``         operator-installed themes (``ownmile theme install``)
2. ``assets/themes/*.css``               built-in themes shipped with the app
3. ``assets/themes/community/*.css``     community themes contributed by pull request

Third-party files must pass :func:`check_css`. Review theme sources before installing them.

Everything here is stdlib-only and has zero client-side JavaScript.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from html import escape
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import quote

BUILTIN_DIR = Path(__file__).resolve().parents[1] / "assets" / "themes"
COMMUNITY_DIR = BUILTIN_DIR / "community"
SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
MAX_BYTES = 64 * 1024
HEADER_KEYS = ("name", "description", "author", "version", "license", "homepage", "mode")

# Other names accepted for a built-in theme.
ALIASES = {
    "default": "minimal",
}

BUILTIN_META: dict[str, tuple[str, str]] = {
    "editorial": ("Editorial (Montserrat)", "Luxury serif/sans editorial styling with self-hosted Montserrat"),
    "shop-theme": ("Inherit Shopify Theme", "Reads your Shopify theme CSS variables (fonts, button color, radius)"),
    "minimal": ("Minimal", "Neutral white surfaces, hairline borders and quiet system typography"),
    "modern-dark": ("Modern Dark", "Near-black surfaces, soft hairlines and an inverted primary button"),
    "rounded-soft": ("Rounded Soft", "Warm paper tones, rounded cards and pill buttons"),
}

RADIUS_PRESETS: dict[str, tuple[str, str, str]] = {
    "default": ("Theme default", "", ""),
    "sharp": ("Sharp (4px)", "4px", "2px"),
    "soft": ("Soft (12px)", "12px", "8px"),
    "pill": ("Rounded (20px)", "20px", "14px"),
}


# --------------------------------------------------------------------------- names & discovery

def canonical_name(name: str | None) -> str:
    """Lenient lookup used at render time: unknown or unsafe input falls back to ``editorial``."""
    raw = (name or "editorial").strip().lower()
    raw = ALIASES.get(raw, raw)
    return raw if SLUG_RE.fullmatch(raw) else "editorial"


def sanitize_slug(raw: str) -> str:
    """Strict slug for files we write: ``"My Brand.css"`` -> ``"my-brand"``. Raises ValueError."""
    text = str(raw or "").strip()
    if "/" in text or "\\" in text or text.startswith(".") or "\x00" in text:
        raise ValueError(f"invalid theme slug {raw!r}: give a bare name, not a path")
    value = re.sub(r"[\s_]+", "-", text.lower().removesuffix(".css"))
    if not SLUG_RE.fullmatch(value) or value.endswith("-") or "--" in value:
        raise ValueError(f"invalid theme slug {raw!r}: use 1-32 chars of a-z, 0-9 and single dashes")
    if value in ALIASES:
        raise ValueError(f"{value!r} is reserved (alias of {ALIASES[value]!r})")
    return value


def _search_dirs():
    custom = os.environ.get("TRACKER_THEMES_DIR", "").strip()
    if custom:
        yield "custom", Path(custom)
    yield "builtin", BUILTIN_DIR
    yield "community", COMMUNITY_DIR


@dataclass(frozen=True)
class ThemeInfo:
    slug: str
    name: str
    description: str
    source: str  # builtin | community | custom
    path: Path
    meta: dict = field(default_factory=dict, compare=False)

    @property
    def label(self) -> str:
        return self.name if self.source == "builtin" else f"{self.name} ({self.source.title()})"


def _is_trusted(path: Path) -> bool:
    return path.parent == BUILTIN_DIR and path.stem in BUILTIN_META


@lru_cache(maxsize=64)
def _load(path: Path, version: tuple) -> tuple[str, dict, tuple[str, ...]]:
    """Read a theme once per file version and return (css, header, errors)."""
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        css = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return "", {}, (f"unreadable: {exc}",)
    errors = () if _is_trusted(path) else tuple(check_css(css, size=len(raw)).errors)
    return css, parse_header(css), errors


def _load_path(path: Path) -> tuple[str, dict, tuple[str, ...]]:
    try:
        info = path.stat()
    except OSError:
        return "", {}, ("missing",)
    return _load(path, (info.st_mtime_ns, info.st_size, info.st_ino))


def themes_info() -> dict[str, ThemeInfo]:
    """Every usable theme, built-ins first. Unsafe or unreadable custom files are skipped."""
    found: dict[str, ThemeInfo] = {}
    for slug, (label, desc) in BUILTIN_META.items():
        path = BUILTIN_DIR / f"{slug}.css"
        if path.is_file():
            found[slug] = ThemeInfo(slug, label, desc, "builtin", path, _load_path(path)[1])
    for source, directory in _search_dirs():
        for file in sorted(directory.glob("*.css")):
            slug = file.stem.lower()
            if (slug in found and source != "custom") or file.stem != slug or not SLUG_RE.fullmatch(slug) or slug in ALIASES:
                continue
            _, meta, errors = _load_path(file)
            if errors:
                continue
            kind = "custom" if source == "builtin" else source
            name = meta.get("name") or slug.replace("-", " ").title()
            desc = meta.get("description") or f"Custom theme loaded from {file.name}"
            found[slug] = ThemeInfo(slug, name, desc, kind, file, meta)
    return found


def list_themes() -> dict[str, tuple[str, str]]:
    """Return {slug: (display_name, description)} for all built-in and custom themes."""
    return {slug: (info.label, info.description) for slug, info in themes_info().items()}


def theme_rules(name: str | None) -> str:
    """Load the first valid theme. Invalid overrides fall back to the bundled file."""
    slug = canonical_name(name)
    for _, directory in _search_dirs():
        css, _, errors = _load_path(directory / f"{slug}.css")
        if not errors:
            return css
    return ""


def radius_vars(preset: str | None) -> str:
    """Return inline CSS variable overrides for optional per-store border-radius preset."""
    entry = RADIUS_PRESETS.get((preset or "default").strip().lower())
    if not entry or not entry[1]:
        return ""
    return f";--radius:{entry[1]};--radius-sm:{entry[2]}"


# --------------------------------------------------------------------------- header metadata

_HEADER_RE = re.compile(r"\A\s*/\*\s*@theme\b(.*?)\*/", re.S)


def parse_header(css: str) -> dict[str, str]:
    """Parse the leading ``/* @theme ... */`` comment into a dict (unknown keys are ignored)."""
    match = _HEADER_RE.match(css or "")
    if not match:
        return {}
    meta: dict[str, str] = {}
    for chunk in re.split(r"[\n|]", match[1]):
        key, sep, value = chunk.strip().lstrip("*").strip().partition(":")
        key = key.strip().lower()
        if sep and key in HEADER_KEYS and key not in meta:
            meta[key] = " ".join(value.split())[:200]
    return meta


def format_header(meta: dict[str, str]) -> str:
    lines = ["/* @theme"]
    for key in HEADER_KEYS:
        value = " ".join(str(meta.get(key) or "").replace("*/", "").split())
        if value:
            lines.append(f" * {key}: {value}")
    return "\n".join(lines) + "\n */\n"


def with_header(css: str, meta: dict[str, str]) -> str:
    """Return css with its header replaced by (existing header | meta)."""
    merged = parse_header(css) | {k: v for k, v in meta.items() if v}
    body = _HEADER_RE.sub("", css, count=1).lstrip("\n")
    return format_header(merged) + "\n" + body


# --------------------------------------------------------------------------- safety check

_FORBIDDEN = (
    ("{{", "Liquid output is not permitted in shared themes"),
    ("{%", "Liquid tags are not permitted in shared themes"),
    ("</", "contains '</' (could close the <style> element)"),
    ("<!--", "contains '<!--'"),
    ("<script", "contains '<script'"),
    ("<?", "contains '<?'"),
    ("javascript:", "contains 'javascript:'"),
    ("vbscript:", "contains 'vbscript:'"),
    ("expression(", "contains 'expression(' (legacy IE script)"),
    ("-moz-binding", "contains '-moz-binding'"),
    ("image(", "uses image(), which can load a string as an address; use url()"),
    ("image-set(", "uses image-set(), which loads a plain string as an address; use url()"),
    ("src(", "uses src(), which loads a plain string as an address; use url()"),
    ("@import", "uses @import (themes must be a single self-contained file)"),
)
# Match only at the lexer's current position. No retry at every character of an unfinished URL.
_URL_RE = re.compile(
    r"""url\([ \t\r\n\f]*+(?:"([^"\\\r\n\f]*)"|'([^'\\\r\n\f]*)'|([^'"()\\ \t\r\n\f]*+))[ \t\r\n\f]*+\)""",
    re.I | re.ASCII,
)
_ALLOWED_URL = re.compile(r"(data:(image/(png|jpeg|gif|webp|avif|svg\+xml)|font/(woff2?|ttf|otf))[;,]"
                          r"|https://cdn\.shopify\.com/)", re.I | re.ASCII)


@dataclass
class CheckResult:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    meta: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.errors


def _strip(css: str, errors: list[str]) -> str:
    """Check resources as tokens and return only the code for the scope check."""
    code, i, n = [], 0, len(css)
    while i < n:
        ch = css[i]
        if css.startswith("/*", i):
            end = css.find("*/", i + 2)
            if end < 0:
                errors.append("unterminated /* comment */")
                break
            i = end + 2
            code.append(" ")
            continue
        if ch in "uU" and css[i:i + 4].lower() == "url(":
            match = _URL_RE.match(css, i)
            if not match:
                errors.append("invalid or unterminated url()")
                break
            target = match[1] or match[2] or match[3] or ""
            if not _ALLOWED_URL.match(target) or (match[3] is not None and "/*" in target):
                errors.append("use a data: image/font or https://cdn.shopify.com/ in url()")
            code.append("url()")
            i = match.end()
            continue
        if ch in "\"'":
            j = i + 1
            while j < n and css[j] != ch and css[j] not in "\r\n\f":
                j += 2 if css[j] == "\\" else 1
            if j >= n or css[j] != ch:
                errors.append("unterminated string")
                break
            text = css[i + 1:j].lstrip().lower()
            if text.startswith(("http://", "https://", "//")) and not text.startswith("https://cdn.shopify.com/"):
                errors.append("remote resource is not allowed")
            code.append('""')
            i = j + 1
            continue
        code.append(ch)
        i += 1
    return "".join(code)


def check_css(css: str, *, size: int | None = None) -> CheckResult:
    """Strictly validate untrusted theme CSS. Errors make the theme unusable; warnings are advice."""
    size = len(css.encode("utf-8")) if size is None else size
    if size > MAX_BYTES:
        return CheckResult(errors=[f"file is {size} bytes; the limit is {MAX_BYTES}"])
    result = CheckResult(meta=parse_header(css))
    errors = result.errors
    if "\x00" in css:
        errors.append("contains a NUL byte")
    lowered = css.lower()
    for needle, message in _FORBIDDEN:
        if needle in lowered:
            errors.append(message)
    if re.search(r"(?<![-\w])behaviou?r\s*:", lowered):
        errors.append("uses 'behavior:' (legacy IE script)")
    code = _strip(css, errors)
    if "\\" in code:
        errors.append("backslash escapes are only allowed inside quoted strings")
    depth = 0
    for ch in code:
        depth += {"{": 1, "}": -1}.get(ch, 0)
        if depth < 0:
            errors.append("unbalanced '}' (would escape the page scope)")
            break
    if depth > 0:
        errors.append("unclosed '{'")
    if not result.meta:
        result.warnings.append("no /* @theme name: ... */ header; the file name will be used as its name")
    else:
        for key in ("name", "version"):
            if key not in result.meta:
                result.warnings.append(f"header has no '{key}:'")
    if "html,body{" not in code.replace(" ", "").replace("\n", ""):
        result.warnings.append("no 'html,body{' token block; page-level tokens will not apply when embedded")
    return result


def _checked_file(path: str | os.PathLike) -> tuple[bytes, CheckResult]:
    p = Path(path)
    try:
        with p.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
    except OSError as exc:
        return b"", CheckResult(errors=[f"cannot read {p}: {exc}"])
    try:
        css = raw.decode("utf-8")
    except UnicodeDecodeError:
        return b"", CheckResult(errors=["file is not valid UTF-8"])
    return raw, check_css(css, size=len(raw))


def check_file(path: str | os.PathLike) -> CheckResult:
    return _checked_file(path)[1]


# --------------------------------------------------------------------------- create / export / install

def new_theme(slug: str, *, base: str = "minimal", name: str | None = None, author: str | None = None,
              description: str | None = None) -> str:
    """Return the CSS for a new theme copied from a token theme (or any installed theme)."""
    slug = sanitize_slug(slug)
    base_info = themes_info().get(ALIASES.get(base, base))
    if not base_info:
        raise ValueError(f"unknown base theme {base!r}")
    return with_header(theme_rules(base_info.slug), {
        "name": name or slug.replace("-", " ").title(),
        "description": description or f"Based on {base_info.name}",
        "author": author or "",
        "version": "1.0.0",
        "license": "MIT",
    })


def export_theme(name: str) -> tuple[str, str]:
    """Return (filename, css) for a shareable single-file copy of an installed theme."""
    raw = str(name or "").strip().lower()
    slug = ALIASES.get(raw, raw)
    info = themes_info().get(slug)  # strict: unknown names never fall back to another theme
    if not info:
        raise KeyError(slug)
    css = theme_rules(slug)
    meta = {"name": info.meta.get("name") or info.name, "description": info.description}
    return f"{slug}.css", with_header(css, meta)


def default_install_dir() -> Path:
    configured = os.environ.get("TRACKER_THEMES_DIR", "").strip()
    return Path(configured) if configured else COMMUNITY_DIR


def install_theme(source: str | os.PathLike, *, slug: str | None = None, dest: str | os.PathLike | None = None,
                  overwrite: bool = False) -> Path:
    """Validate a theme file and copy it into ``dest`` (default: $TRACKER_THEMES_DIR or community/)."""
    src = Path(source)
    data, result = _checked_file(src)
    if not result.ok:
        raise ValueError("; ".join(result.errors))
    slug = sanitize_slug(slug or src.stem)
    target_dir = Path(dest) if dest else default_install_dir()
    if slug in BUILTIN_META:
        raise ValueError(f"{slug!r} is a built-in theme; pick another slug")
    target_dir.mkdir(parents=True, exist_ok=True)
    target = (target_dir / f"{slug}.css").resolve()
    if target.parent != target_dir.resolve():
        raise ValueError("refusing to write outside the theme directory")
    if target.exists() and not overwrite:
        raise FileExistsError(f"{target} exists (use --force to replace it)")
    fd, tmp = tempfile.mkstemp(dir=target_dir, prefix=".theme-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return target


# --------------------------------------------------------------------------- operator UI hook

def settings_theme_gallery(code: str, current: str | None = None, lang: str = "en") -> str:
    """List operator-only preview and download links for the store editor."""
    current_slug = canonical_name(current)
    safe_code = quote(code, safe="")
    rows = []
    for slug, info in themes_info().items():
        mark = ' aria-current="true"' if slug == current_slug else ""
        version = info.meta.get("version")
        author = info.meta.get("author")
        byline = " · ".join(escape(x) for x in (f"v{version}" if version else "", author or "") if x)
        rows.append(
            f'<li{mark}><div class="theme-sample {escape(slug)}" aria-hidden="true">Aa<i></i></div><div><strong>{escape(info.label)}</strong> <code>{escape(slug)}</code>'
            f'{f" <small>{byline}</small>" if byline else ""}<br><span>{escape(info.description)}</span><br>'
            f'<a href="/settings/{safe_code}/preview?theme={quote(slug)}&amp;lang={quote(lang)}" target="_blank" rel="noopener">Preview</a>'
            f' · <a href="/themes/{quote(slug)}.css" download>Download CSS</a></div></li>'
        )
    return f'<ul class="theme-gallery">{"".join(rows)}</ul>'
