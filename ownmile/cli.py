"""Unified CLI entry point for OwnMile."""
from __future__ import annotations

import argparse
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile

# name -> (module under ownmile, description)
COMMANDS: dict[str, tuple[str, str]] = {
    "demo": ("app", "Run the local demo server with fictional orders"),
    "serve": ("app", "Run the operator dashboard on loopback for development"),
    "sync": ("shopify_integration.shopify_sync", "Import orders and fulfillments from Shopify"),
    "lastscanned": ("providers.lastscanned", "Poll and create Lastscanned carrier watches"),
    "carrier": ("providers.carrier", "Poll 17TRACK for carrier updates"),
    "lastmile": ("providers.last_mile_17track", "Fetch final-mile postal numbers from 17TRACK"),
    "writeback": ("shopify_integration.shopify_writeback", "Write tracking links and events to Shopify (dry run by default)"),
    "notify": ("operations.notifications", "Send shipment updates to Klaviyo or a signed email webhook"),
    "status-hooks": ("operations.status_hooks", "Send signed status-change webhooks to another system"),
    "alerts": ("operations.alerts", "Report pickup, delivery and stale-scan problems to your team"),
    "upsell": ("shopify_integration.upsell_catalog", "Snapshot Shopify products for recommendations"),
    "payment-sync": ("shopify_integration.payment_sync", "Export tracking numbers for PayPal or Stripe"),
    "support": ("operations.support_view", "Print the customer-safe view of one order as JSON"),
    "usage": ("operations.api_usage", "Forecast Lastscanned plan usage"),
    "health": ("operations.tracking_health", "Check local imports, carrier jobs and optional provider quotas"),
    "backup": ("operations.tracker_backup", "Create or restore a verified SQLite snapshot"),
    "prune": ("operations.retention", "Delete old orders or one customer's order (dry run by default)"),
    "parcelwill-import": ("providers.parcelwill_import", "Import one parcel's history from ParcelWILL (ParcelPanel)"),
    "theme": ("cli", "Create, validate, preview, export and install storefront themes"),
}


def _usage() -> int:
    print("usage: ownmile <command> [args...]\n\nCommands:")
    for name, (_, desc) in COMMANDS.items():
        print(f"  {name:18s} {desc}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        return _usage()
    cmd = args[0]
    if cmd not in COMMANDS:
        print(f"Unknown command: {cmd!r}\n", file=sys.stderr)
        _usage()
        return 2
    mod_name, _ = COMMANDS[cmd]
    if cmd == "theme":
        return theme_main(args[1:])
    if cmd in ("demo", "serve"):
        from ownmile import app
        return app.main((["--demo"] if cmd == "demo" else []) + args[1:])
    sys.argv = [f"ownmile {cmd}", *args[1:]]
    mod = importlib.import_module("ownmile." + mod_name)
    return int(mod.main() or 0)


# --------------------------------------------------------------------------- theme subcommands

def _theme_list(opts) -> int:
    from ownmile.storefront import themes
    infos = themes.themes_info()
    if opts.json:
        print(json.dumps([{"slug": i.slug, "name": i.name, "description": i.description, "source": i.source,
                           "version": i.meta.get("version", ""), "author": i.meta.get("author", ""),
                           "path": str(i.path)} for i in infos.values()], indent=2))
        return 0
    for info in infos.values():
        version = info.meta.get("version", "")
        print(f"{info.slug:16s} {info.source:9s} {version:8s} {info.name} - {info.description}")
    return 0


def _write_new(path: Path, text: str, force: bool) -> None:
    if path.exists() and not force:
        raise FileExistsError(f"{path} exists (use --force to replace it)")
    path.write_text(text, encoding="utf-8")


def _theme_new(opts) -> int:
    from ownmile.storefront import themes
    slug = themes.sanitize_slug(opts.slug)
    if slug in themes.themes_info():
        raise ValueError(f"a theme called {slug!r} already exists; pick another slug")
    css = themes.new_theme(slug, base=opts.base, name=opts.name, author=opts.author, description=opts.description)
    out = Path(opts.output or f"{slug}.css")
    _write_new(out, css, opts.force)
    print(f"Created {out} (from {opts.base}). Edit the tokens at the top, then:\n"
          f"  ownmile theme validate {out}\n"
          f"  ownmile theme preview {out} -o /tmp/{slug}.html\n"
          f"  ownmile theme install {out}")
    return 0


def _theme_validate(opts) -> int:
    from ownmile.storefront import themes
    failed = 0
    for name in opts.files:
        result = themes.check_file(name)
        if not result.ok:
            failed += 1
        status = "ok" if result.ok else "INVALID"
        print(f"{name}: {status}" + (f" ({result.meta.get('name')} {result.meta.get('version', '')})".rstrip()
                                     if result.meta.get("name") else ""))
        for error in result.errors:
            print(f"  error: {error}")
        for warning in result.warnings:
            print(f"  warning: {warning}")
    return 1 if failed else 0


def _theme_export(opts) -> int:
    from ownmile.storefront import themes
    try:
        filename, css = themes.export_theme(opts.slug)
    except KeyError:
        raise ValueError(f"unknown theme {opts.slug!r} (see: ownmile theme list)") from None
    if opts.output in (None, "-"):
        sys.stdout.write(css)
        return 0
    out = Path(opts.output)
    if out.is_dir():
        out = out / filename
    _write_new(out, css, opts.force)
    print(f"Exported {opts.slug} to {out}", file=sys.stderr)
    return 0


def _theme_install(opts) -> int:
    from ownmile.storefront import themes
    target = themes.install_theme(opts.file, slug=opts.slug, dest=opts.dir, overwrite=opts.force)
    print(f"Installed {target.stem} -> {target}")
    if not os.environ.get("TRACKER_THEMES_DIR") and not opts.dir:
        print("Tip: set TRACKER_THEMES_DIR to keep operator-installed themes outside the app checkout.")
    return 0


def _theme_preview(opts) -> int:
    """Render a fictional in-transit order with the theme to a standalone HTML file (no server needed)."""
    from ownmile.storefront import themes
    from ownmile.storefront import customer_ui
    previous = os.environ.get("TRACKER_THEMES_DIR")
    with tempfile.TemporaryDirectory() as tmp:
        candidate = Path(opts.theme)
        slug = themes.ALIASES.get(opts.theme, opts.theme)
        try:
            if candidate.suffix == ".css" or candidate.is_file():
                slug = themes.sanitize_slug(candidate.stem)
                themes.install_theme(candidate, slug="local-preview", dest=tmp)
                os.environ["TRACKER_THEMES_DIR"] = tmp
                theme = "local-preview"
            else:
                if slug not in themes.list_themes():
                    raise ValueError(f"unknown theme {slug!r} (see: ownmile theme list)")
                theme = slug
            settings = {"typography": theme, "show_order_heading": True}
            if opts.accent:
                settings["accent"] = opts.accent
            if opts.radius:
                settings["border_radius"] = opts.radius
            html = customer_ui.render_preview(settings, "preview.myshopify.com", "Preview Store", opts.lang,
                                              opts.lang, "#1001", "demo@example.test", themed=opts.embedded)
        finally:
            if previous is None:
                os.environ.pop("TRACKER_THEMES_DIR", None)
            else:
                os.environ["TRACKER_THEMES_DIR"] = previous
    out = Path(opts.output or f"theme-preview-{slug}.html")
    out.write_text(html, encoding="utf-8")
    print(f"Wrote {out} - open it in a browser.")
    return 0


def theme_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="ownmile theme",
                                     description="Create, validate, preview, export and install storefront themes.")
    sub = parser.add_subparsers(dest="action", required=True, metavar="<action>")

    p = sub.add_parser("list", help="List installed themes (built-in, community, custom)")
    p.add_argument("--json", action="store_true", help="Machine-readable output")
    p.set_defaults(run=_theme_list)

    p = sub.add_parser("new", help="Scaffold a new theme file from a token theme")
    p.add_argument("slug", help="New theme slug, e.g. ocean-breeze")
    p.add_argument("--from", dest="base", default="minimal", help="Base theme (default: minimal)")
    p.add_argument("--name", help="Display name (default: from slug)")
    p.add_argument("--author")
    p.add_argument("--description")
    p.add_argument("-o", "--output", help="Output file (default: ./<slug>.css)")
    p.add_argument("--force", action="store_true", help="Overwrite an existing file")
    p.set_defaults(run=_theme_new)

    p = sub.add_parser("validate", help="Check theme files for safety and metadata (exit 1 on errors)")
    p.add_argument("files", nargs="+")
    p.set_defaults(run=_theme_validate)

    p = sub.add_parser("export", help="Write a shareable single-file copy of an installed theme")
    p.add_argument("slug")
    p.add_argument("-o", "--output", help="File or directory (default: stdout)")
    p.add_argument("--force", action="store_true")
    p.set_defaults(run=_theme_export)

    p = sub.add_parser("install", help="Validate and copy a theme into TRACKER_THEMES_DIR (or community/)")
    p.add_argument("file")
    p.add_argument("--slug", help="Install under another slug")
    p.add_argument("--dir", help="Destination directory")
    p.add_argument("--force", action="store_true", help="Replace an existing theme with the same slug")
    p.set_defaults(run=_theme_install)

    p = sub.add_parser("preview", help="Render a demo tracking page with a theme to an HTML file")
    p.add_argument("theme", help="Theme slug or path to a .css file")
    p.add_argument("-o", "--output", help="Output HTML file (default: ./theme-preview-<slug>.html)")
    p.add_argument("--lang", default="en")
    p.add_argument("--accent", help="Store accent color, e.g. #1d4ed8")
    p.add_argument("--radius", choices=["default", "sharp", "soft", "pill"])
    p.add_argument("--embedded", action="store_true", help="Render the App Proxy (scoped) fragment instead")
    p.set_defaults(run=_theme_preview)

    opts = parser.parse_args(argv)
    try:
        return opts.run(opts)
    except (ValueError, FileExistsError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
