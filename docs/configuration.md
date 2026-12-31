# Configuration Reference

All store-specific domains, themes, URLs, copy, and credentials live **outside the repository** in a private JSON file (`TRACKER_STORES_FILE`) and environment variables.

## `stores.json` Schema

For a new single store, open [setup.html](../setup.html) locally and follow the [preview instructions](deployment.md#preview-a-store-owners-file). For multiple stores see [examples/stores.example.json](../examples/stores.example.json). The registry is the complete list of stores served by the process.

| Field | Required | Description |
| --- | --- | --- |
| `code` | Yes | Short URL route slug (`[a-z][a-z0-9-]{0,38}`), e.g. `us`, `pt`, `eu` |
| `shop` | Yes | Canonical `*.myshopify.com` domain |
| `brand` | Yes | Display brand name |
| `lang` | Yes | Default customer language (`en`, `pt`, `es`, `pl`, `cs`, `fr`, `it`, `de`, `fi`, `nl`) |
| `languages` | Optional | [Enabled customer languages](languages.md), including the default. Omit for a fixed language. |
| `tracking_url` | Recommended | Public storefront URL (e.g. `https://store.example/apps/tracking`) used by Shopify writeback, operator links, and alerts |
| `defaults.results_first` | Optional | `true` shows the lookup result above the forms and keeps the typed number, so phone visitors see the answer without scrolling |
| `tracking_urls` | Optional | One address per published language, e.g. `{"fr": "https://store.example/fr/apps/tracking"}`. Writeback uses the language the customer bought in, and `tracking_url` for the rest. List only languages your storefront serves. |
| `tracking_host` | Optional | Standalone custom tracking hostname (if not using Shopify App Proxy) |
| `monthly_new_estimate` | Optional | Estimated monthly new parcels for API quota forecasts |
| `defaults` | Optional | Per-store storefront defaults (`typography`, `accent`, `progress_color`, `border_radius`, `support_url`, `page_title`, `header_links`, `logo_url` (HTTPS on `cdn.shopify.com`), `logo_file`, `faq`, `upsell`, and the optional features below) |

## Who can look up a shipment?

By default, the tracker accepts a tracking number alone for public milestones. The offline setup tool and the guided installation set `defaults.show_tracking_lookup` to `false`, so the checkout email is required. The setting also controls direct tracking links (`?nums=`). Email notifications, team alerts and `writeback` use such links. Before you enable them, decide whether anyone with a tracking number may see the public milestones, then test the exact link.

The default design sets `show_order_heading` to `true`. Tracking-number-only results still hide it unless `show_catalog_on_tracking` is enabled. Both a registry and saved settings can override the design.

## Optional features (off by default)

Each flag below defaults to `false` so you control exactly what appears on each store. Set them under `defaults` in `stores.json`. Some are also available in `/settings/<code>`.

| Flag | Default | What it enables |
| --- | --- | --- |
| `show_catalog_on_tracking` | `false` | Order number, and items with a product link, for a lookup by tracking number alone |
| `show_delivery_estimate` | `false` | Delivery window in the parcel details when enough data is available |
| `show_upsell` | `false` | [Product recommendations](integrations.md#shopify-recommendations) with a configured store URL and catalog |
| `show_route_visual` | `false` | Route graphic with five stages, without the origin |
| `show_pre_fulfillment_progress` | `false` | 5-step progress bar + order date before shipping |
| `show_freshness_badge` | `false` | Relative recency badge (`Updated today`, `2 days ago`) |
| `show_exception_help_cta` | `false` | Contextual support button inside pickup / failed-delivery / exception alerts |
| `show_dynamic_edd` | `false` | Historical `P10–P90` delivery window fallback on `/proxy/estimate` |
| `show_feedback_prompt` | `false` | First rating for a delivered parcel from a valid lookup. The store, parcel hash, rating and date are pseudonymous customer data. |

## Environment variables

The tracker reads the process environment. Copying a file to `.env` does not load it. [examples/.env.example](../examples/.env.example) lists the same names.

`<CODE>` is the store's route code and `<SHOP>` is the first part of its permanent domain, both in capitals with hyphens as underscores. "Web" means the customer and dashboard processes.

### Shared

| Name | Process | Purpose | Default |
| --- | --- | --- | --- |
| `TRACKER_STORES_FILE` | Web, integration, jobs | Path of the store registry | Built-in demo store |
| `TRACKING_DB` | Web, integration, Lastscanned receiver, `sync`, `notify`, `status-hooks`, `prune` | Database file. Other jobs take `--db` | `tracker.sqlite3` in the state directory |
| `TRACKER_STATE_DIR` | All | Directory for local state | `state` in the working directory |
| `TRACKER_THEMES_DIR` | Web, `theme` | Directory with your own themes | Not set |
| `TRACKER_UPSELL_DIR` | Web, `upsell` | Product snapshots | `upsell` in the state directory |

### Web processes

| Name | Process | Purpose | Default |
| --- | --- | --- | --- |
| `TRACKER_OPERATOR_PASSWORD` | Dashboard, managed container | Staff password, 32 or more characters | Not set; dashboard answers 503 |
| `TRACKER_OPERATOR_HOSTS` | Dashboard | Extra allowed `Host` values, comma separated | Loopback only |
| `TRACKER_OPERATOR_CSRF_SECRET` | Dashboard | Shared form secret for several workers | Random per process |
| `API_USAGE_FILE` | Dashboard | Forecast written by `usage` | `api-usage.json` in the state directory |
| `SHOPIFY_PROXY_SECRET_<CODE>` | Customer | App secret that signs app proxy requests. During a rotation: new and old secret, comma separated | Falls back to `SHOPIFY_PROXY_SECRET` |
| `SHOPIFY_PROXY_SECRET` | Customer | One shared app secret | Not set |
| `PROXY_LOOKUPS_PER_MINUTE` | Customer | Lookups per store and [proxy identity](deployment.md#lookup-limits) | `600` |
| `PROXY_MISSES_PER_MINUTE` | Customer | Lookups that found nothing, per store and [proxy identity](deployment.md#lookup-limits) | `60` |

### Integration and callback receivers

| Name | Process | Purpose | Default |
| --- | --- | --- | --- |
| `SHOPIFY_WEBHOOK_SECRET_<CODE>` | Integration | Verifies Shopify webhooks | Not set; rejected |
| `TRACKER_API_TOKEN_<CODE>` | Integration | Bearer token of the shipment API | Not set; rejected |
| `LASTSCANNED_WEBHOOK_SECRET` | Lastscanned receiver | Verifies callbacks | Not set; receiver disabled |

### Jobs

| Name | Process | Purpose | Default |
| --- | --- | --- | --- |
| `SHOPIFY_ADMIN_TOKEN_<SHOP>` | `sync`, `writeback`, `upsell`, `notify` | Admin API token for one store | Not set |
| `SHOPIFY_ADMIN_TOKEN` | `sync` (one `--shop`), `upsell` | Fallback token | Not set |
| `SHOPIFY_CLIENT_ID`, `SHOPIFY_CLIENT_SECRET` | `sync`, `writeback`, `upsell`, `notify` | Get tokens with client credentials | Not set |
| `TRACKER_TOKEN_CACHE_DIR` | Same jobs | Cache of those tokens | `~/.config/tracker` |
| `XDG_CONFIG_HOME` | `sync`, `upsell` | Where to find a Shopify CLI session | `~/.config` |
| `LASTSCANNED_API_KEY` | `lastscanned`, `usage`, `health --check-quota` | Lastscanned key | Not set |
| `LASTSCANNED_CARRIERS` | `lastscanned` | JSON: carrier name to Lastscanned slug | `{}` |
| `TRACK17_API_KEY` | `carrier`, `lastmile`, `health --check-quota` | 17TRACK key | Not set |
| `TRACK17_CARRIERS` | `carrier` | JSON: carrier name to 17TRACK ID | `{}` |
| `PARCELWILL_API_KEY` | `parcelwill-import` | ParcelWILL key; or use `--env-file` | Not set |
| `KLAVIYO_PRIVATE_KEY_<SHOP>` | `notify --channel klaviyo` | Klaviyo private key | Not set |
| `TRACKER_EMAIL_URL_<SHOP>` | `notify --channel webhook` | HTTPS receiver | Not set |
| `TRACKER_EMAIL_SECRET_<SHOP>` | `notify --channel webhook` | Signing secret, 32 bytes or more | Not set |
| `TRACKER_ALERT_WEBHOOK_URL` | `alerts` | HTTPS address for team alerts, instead of `--webhook-url` | Not set |
| `TRACKER_STATUS_HOOK_URL_<SHOP>` | `status-hooks` | HTTPS receiver | Not set |
| `TRACKER_STATUS_HOOK_SECRET_<SHOP>` | `status-hooks` | Signing secret, 32 bytes or more | Not set |
| `UPSELL_METAFIELD_NAMESPACE` | `upsell` | Metafield namespace | `custom` |
| `UPSELL_METAFIELD_LIST_KEY` | `upsell` | Product list key | `recommendations` |
| `UPSELL_METAFIELD_TREND_KEY` | `upsell` | Shop list key | `trending` |
| `LASTSCANNED_PLAN_NAME` | `usage` | Your plan name | `Pro` |
| `LASTSCANNED_PLAN_LIMIT` | `usage` | Numbers included per period | `1000` |
| `LASTSCANNED_PLAN_PRICE_USD` | `usage` | Price per period | `19.99` |
| `LASTSCANNED_EXTRA_USD` | `usage` | Price per extra number | `0.015` |
| `LASTSCANNED_PERIOD_DAY` | `usage` | Billing day of month | Account creation day |
| `LASTSCANNED_GROWTH_PRICE_USD` | `usage` | Larger plan, price | `99.99` |
| `LASTSCANNED_GROWTH_LIMIT` | `usage` | Larger plan, numbers | `15000` |
| `LASTSCANNED_GROWTH_EXTRA_USD` | `usage` | Larger plan, extra number | `0.014` |

The plan prices are example defaults. Check your own contract.

### Guided installation

| Name | Process | Purpose | Default |
| --- | --- | --- | --- |
| `TRACKER_ORIGIN` | Managed container | Public HTTPS address, no path | Render address, else `http://127.0.0.1:8080` |
| `TRACKER_RETENTION_DAYS` | Managed container | Delete orders older than this, daily | Not set; keep everything |
| `TRACKER_MANAGED_DATA` | Managed container | Data directory | `/data` |
| `TRACKER_BIND` | Managed container | Listen address | `127.0.0.1` (`0.0.0.0` in the image) |
| `PORT` | Managed container | Listen port | `8080` |
| `RENDER_EXTERNAL_HOSTNAME` | Managed container | Set by Render | Not set |
| `TRACKER_PORT` | Compose | Local port on the host | `8080` |
| `TRACKER_IMAGE` | Compose | Image name; set by `manage.py` | `ownmile:local` |
