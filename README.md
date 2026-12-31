<p align="center">
  <img src="./ownmile/assets/logo.svg" alt="OwnMile" width="76" height="76" />
</p>

<h1 align="center">OwnMile</h1>

> **1.0.0-beta.2.** Tested end to end on a Shopify development store. Start with the local demo. This beta is unsigned. [Verify the ZIP](./docs/verification.md#unsigned-beta) · [Beta notes](./CHANGELOG.md)

<p align="center">
  A self-hosted order tracking page and private shipment dashboard for your own Shopify stores.<br />
  Server-rendered results · Python 3.11–3.14 and SQLite on Linux · MIT license
</p>

<p align="center">
  <a href="#try-it">Try it</a> ·
  <a href="#set-it-up">Install</a> ·
  <a href="#beta-limits">Limits</a> ·
  <a href="./docs/store-owner.md">Store owner guide</a> ·
  <a href="./docs/README.md">Docs</a> ·
  <a href="./SECURITY.md">Security</a>
</p>

<p align="center">
  <img src="./.github/readme/hero.png" alt="Customer tracking page with the route, delivery progress and shipment timeline" width="100%" />
</p>

## Try it

**From a clone.** Run `git clone --branch v1.0.0-beta.2 --depth 1 https://github.com/BernKing/ownmile.git` then `cd ownmile`. From the repository root, start the demo with twelve fictional orders. No Shopify account, Docker or external Python packages are needed.

```sh
python3 -m ownmile demo --port 18372
```

- On the [customer page](http://127.0.0.1:18372/demo), enter `#1001` and `demo@example.test` to see two parcels.
- Open the [dashboard](http://127.0.0.1:18372/) to check exceptions, missing scans and parcels awaiting pickup. Try the [theme editor](http://127.0.0.1:18372/settings/demo).
- Stop with **Ctrl+C**. The temporary data is deleted. Use a clean shell without store settings.

The demo requires Linux, Python 3.11–3.14 and SQLite 3.38+ with JSON functions. Check with `python3 -c 'import sqlite3; print(sqlite3.connect(":memory:").execute("select sqlite_version(), unixepoch(), json_valid(1)").fetchone())'`. Expect a version, a timestamp and `1`.

### Offline gallery without Python

Use the [release ZIP](https://github.com/BernKing/ownmile/releases/tag/v1.0.0-beta.2) and `SHA256SUMS` from a trusted source. The checksum detects corruption. It cannot authenticate the publisher. There is no `SHA256SUMS.sig`, `release-key.pub` or signed tag for this beta.

In a new directory containing only these two files, run the check with GNU Coreutils. Continue only on `ownmile.zip: OK`.

```sh
sha256sum --check SHA256SUMS
```

```sh
umask 077
unzip -q ownmile.zip
cd ownmile
```

Open **demo/index.html** in a browser with JavaScript enabled to explore four sample shipments, five themes and ten languages. Select **Use this style** to open [setup.html](./setup.html). GitHub’s automatic source archives omit the gallery. Open **setup.html** directly or run `python3 tools/build_demo.py` to generate `dist/demo/index.html`.

To run the same local server from the extracted ZIP, stay in the `ownmile` directory and run `python3 -m ownmile demo --port 18372`. Use the customer page and dashboard above. Stop with **Ctrl+C**.

## Set it up

| Your goal | Start here |
| --- | --- |
| Test one store on a Linux server | [Docker Compose](./docs/install.md#docker-compose) with `python3 tools/manage.py install` and the setup assistant at `http://127.0.0.1:8080` |
| Run several stores or schedule your own imports | [Native Python deployment](./docs/deployment.md) |
| Use a hosting dashboard | [Experimental Render setup](./docs/install.md#render) with a paid plan and persistent disk |

Use a **development store** with fictional orders. The [Shopify app](./docs/install.md#connect-shopify) needs a public HTTPS endpoint, `read_orders`, `write_app_proxy` and access to protected checkout email for order lookups. Keep the admin login private. The guided setup reads from Shopify and leaves emails, paid carrier watches and order writes off. Check a split order and the next import in **System health**. Rehearse [backup and recovery](./docs/updates.md) before replacing any existing link.

## Beta limits

- **What has been tested**. OwnMile passed a trial on a Shopify development store with order import, the tracking page inside the theme, a split order and a delivery update. Render hosting, several stores in one installation and the optional integrations have not been tried yet. Test Lastscanned, 17TRACK, ParcelWILL, Klaviyo, webhooks, recommendations, writing back to orders, alerts and payment exports on test accounts. Automated updates require signed stable releases.
- **Guest lookups through the app proxy share a limit.** By default, 60 failed searches by one anonymous visitor in a minute block other guests in that store until the minute changes. Signed-in customers have separate limits. [Review proxy limits and trusted gateways](./docs/deployment.md#lookup-limits).
- Host only your own organization’s stores. Staff share one admin login. Provide a buffering HTTPS proxy, private staff access, rate limits and independent backups. Hosting and optional services can incur [charges](./docs/services.md).
- This project is independent of Shopify and the providers listed here.


## What you get

- **Server-rendered tracking.** The tracker adds no JavaScript to customer results. The hosting storefront can add its own scripts. The setup assistant and gallery use JavaScript.
- **Themes and settings.** Five built-in CSS themes, store colors and corner style, and your own theme files.
- **Translated milestones.** The timeline maps carrier events to [ten languages](./docs/languages.md). Review your own item names, links, messages and final-carrier details before showing them.
- **Optional page features.** Route graphic, scan freshness, progress before shipping, delivery estimate and delivery feedback, each switched per store.
- **Dashboard for several stores.** Queues for parcels awaiting pickup, exceptions, stale scans and no scans, analytics and a settings editor with preview.
- **Experimental [shipment emails and recommendations](./docs/integrations.md).** Klaviyo flows or a signed webhook, and Shopify product picks.
- **Experimental integrations.** Write tracking links and events to Shopify (with a dry run), export PayPal or Stripe tracking files, send alerts to Slack, Discord or a webhook.
- **Runtime.** Python and SQLite for local use, Gunicorn for hosting, and an external `chromium` executable for optional PDF export.

See [features and limits](./docs/coverage.md).

## Command line

For local development, install the `venv` and `pip` components of your Python distribution. Installation downloads build dependencies. From the extracted source use the following commands. For a service, use the [non-editable install and first sync](./docs/deployment.md#processes-to-run).

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
ownmile --help
python -I tools/smoke_install.py  # fictional store, import, update and restore
```

From the source folder you can also use `python3 -m ownmile <command>`.

```text
ownmile demo               Run the local demo server with fictional orders
ownmile serve              Run the operator dashboard on loopback for development
ownmile sync               Import orders and fulfillments from Shopify
ownmile lastscanned        Poll and create Lastscanned carrier watches
ownmile carrier            Poll 17TRACK for carrier updates
ownmile lastmile           Fetch final-mile postal numbers from 17TRACK
ownmile writeback          Write tracking links and events to Shopify (dry run by default)
ownmile notify             Send shipment updates to Klaviyo or a signed email webhook
ownmile status-hooks       Send signed status-change webhooks to another system
ownmile alerts             Report pickup, delivery and stale-scan problems to your team
ownmile upsell             Snapshot Shopify products for recommendations
ownmile payment-sync       Export tracking numbers for PayPal or Stripe
ownmile support            Print the customer-safe view of one order as JSON
ownmile usage              Forecast Lastscanned plan usage
ownmile health             Check local imports, carrier jobs and optional provider quotas
ownmile backup             Create or restore a verified SQLite snapshot
ownmile prune              Delete old orders or one customer's order (dry run by default)
ownmile parcelwill-import  Experimental history import for one ParcelWILL parcel
ownmile theme              Create, validate, preview, export and install storefront themes
```

Before a development-store trial, read the [configuration reference](./docs/configuration.md) and the [deployment guide](./docs/deployment.md). For several stores, start from [the example registry](./examples/stores.example.json).

### Health after a native import

Skip this step for the temporary demo and the installation test. They remove their databases when they finish. For Docker use **System health** in the dashboard.

After the [first native import](./docs/deployment.md#processes-to-run), set these values to the database path and permanent shop domain from your `sync` command. Replace the examples before running the [local check](./docs/deployment.md#monitoring).

```sh
export TRACKING_DB="$HOME/tracker-private/tracker.sqlite3"
export SHOP="example-training-shop.myshopify.com"
ownmile health --db "$TRACKING_DB" --shop "$SHOP"
```

Expect JSON with `shopify_sync.checkpoint` set to `current` shortly after a successful import. Check the path, shop and last sync if the command exits with an error. This check makes no network requests.

## Themes and customization

Each store sets its theme, corner style, colors, logo, FAQ and optional features at `/settings/<code>`. Preview a theme without saving it at `/settings/<code>/preview?theme=modern-dark`.

<p align="center">
  <img src="./.github/readme/gallery.png" alt="Offline tracking gallery with controls for theme, shipment and language" width="100%" />
</p>

| Theme slug | Style | Best for |
|---|---|---|
| `editorial` | Bundled Montserrat typography, uppercase headings, thin dividers | Fashion and jewelry |
| `minimal` | System fonts, bold headings, subtle borders | Simple storefronts |
| `modern-dark` | Dark surface (`#0b0d11`), high contrast | Dark storefronts |
| `rounded-soft` | Pill buttons, soft cards, more space | Lifestyle brands |
| `shop-theme` | Uses your Shopify theme's CSS variables (`--font-body--family`, `--color-primary-button-background`, …) | Trying host theme styles after a compatibility check |

### Add your own custom theme

Use the activated environment above. Choose an unused slug and work in a private folder outside the source tree. You can edit the colors and typography in the generated CSS before validation.

```sh
export TRACKER_THEMES_DIR="$HOME/tracker-private/themes"
mkdir -p "$TRACKER_THEMES_DIR"
work=$(mktemp -d "$HOME/tracker-private/design.XXXXXXXX")
ownmile theme new ocean-breeze --from minimal -o "$work/ocean-breeze.css"
ownmile theme validate "$work/ocean-breeze.css"
ownmile theme preview "$work/ocean-breeze.css" -o "$work/preview.html"
ownmile theme install "$work/ocean-breeze.css"
```

Open the generated `preview.html` from the design folder. Use the same `TRACKER_THEMES_DIR` for the CLI and the server. In **Settings**, preview, download or select a theme for each store. See the [theme guide](./docs/themes.md) for design tokens, corner presets and community submissions.

## Operator workspace

The dashboard shows all stores on one screen. Use it to find parcels awaiting pickup before they return to the sender, check delivery times and see a carrier quota estimate after configuring `usage`. Outside the temporary demo, it needs `TRACKER_OPERATOR_PASSWORD`. Keep it private. `ownmile serve` runs it on loopback for development.

<p align="center">
  <img src="./.github/readme/operator.png" alt="Operator dashboard with a fictional store and its shipment queues" width="100%" />
</p>

On mobile, use the store switcher at the top and the four tabs at the bottom. Open **Shipments** to filter a queue or **Analytics** to review delivery times. The dashboard exports CSV, and PDF if Chromium is installed.

<p align="center">
  <img src="./.github/readme/shipments-mobile.png" alt="Mobile shipment filters and parcel list" width="37%" />
  &nbsp;&nbsp;
  <img src="./.github/readme/analytics-mobile.png" alt="Mobile shipment status breakdown and median delivery times" width="37%" />
</p>

## Project layout

```text
├── ownmile/          # The application
│   ├── app.py               # WSGI apps: customer page and staff dashboard
│   ├── cli.py               # The ownmile command
│   ├── demo.py              # Fictional demo orders
│   ├── tracking/            # SQLite store, public timeline, carrier filters, languages
│   ├── storefront/          # Customer pages, themes, account view
│   ├── operations/          # Dashboard, settings, alerts, backups, guided setup
│   ├── shopify_integration/ # Store registry, tokens, sync, writeback, webhooks, exports
│   ├── providers/           # Lastscanned, 17TRACK and ParcelWILL
│   └── assets/              # Logo, stylesheets and themes
├── setup.html               # Offline store preferences and JSON export
├── tools/                   # Compose installer, demo builder, packaging, install check
├── deploy/                  # Optional update timer and data version
├── examples/                # Environment, store registry and Shopify app examples
├── docs/                    # Documentation
└── tests/                   # Contract and security tests
```

## Development

From the source folder with the virtual environment active, use GNU Make and install the pinned linter first. Ruff is a separate development dependency.

```sh
python -m pip install ruff==0.17.8
make check    # compile and run the tests
make lint     # requires ruff==0.17.8
make demo     # demo server on port 18372
```

Stop the demo with **Ctrl+C**. `python3 tools/build_demo.py` builds the offline gallery in `dist/demo/`. See [CONTRIBUTING.md](./CONTRIBUTING.md) and [CHANGELOG.md](./CHANGELOG.md).

## Security

The standalone tracking page sets a restrictive Content Security Policy. Shopify app proxy requests are signed. [Apply private access and rate limits](./SECURITY.md) before exposing any endpoint. Never commit `.env` files, `stores.json` or databases. To report a vulnerability, see [SECURITY.md](./SECURITY.md).

## License

[MIT](./LICENSE). The bundled Montserrat font has its [own license](./ownmile/assets/Montserrat-OFL.txt).
