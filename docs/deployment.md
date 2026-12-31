# Deployment and operations

This guide is for an operator who runs the native Python install: several stores, custom jobs or an own reverse proxy. For one new store, the [guided routes](install.md) are simpler. The tracker runs on Linux with Python 3.11–3.14 and SQLite 3.38+ with JSON functions.

Contents:

1. [Processes to run](#processes-to-run)
2. [Environment](#environment)
3. [Store registry](#store-registry)
4. [Reverse proxy](#reverse-proxy)
5. [Shopify app](#shopify-app)
6. [Scheduled jobs](#scheduled-jobs)
7. [Carriers and spending](#carriers-and-spending)
8. [Tracking page editor](#tracking-page-editor)
9. [Backups and restore](#backups-and-restore)
10. [Retention and customer data requests](#retention-and-customer-data-requests)
11. [Monitoring](#monitoring)
12. [Webhooks and API](#webhooks-and-api)

## Processes to run

Install in an isolated environment from the source folder:

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements-server.txt   # Gunicorn
pip install .
```

`ownmile <command>` is then available. From a source folder without installing, use `python3 -m ownmile <command>`.

For a first native test, use a development store that belongs to your organization. Create a private folder with `mkdir -m 700 "$HOME/tracker-private"`. Save a single-store `stores.json` from [setup.html](../setup.html) in a private directory outside the checkout. Use the same permanent shop domain in the file and commands below. Complete the [Shopify app setup](#shopify-app) and inject `SHOPIFY_CLIENT_ID` and `SHOPIFY_CLIENT_SECRET` into the import process from your secret manager. For a single shop an existing `SHOPIFY_ADMIN_TOKEN` also works. A file named `.env` is not automatically loaded.

```sh
umask 077
export TRACKER_STORES_FILE="$HOME/tracker-private/stores.json"
export TRACKING_DB="$HOME/tracker-private/tracker.sqlite3"
export SHOP=example-training-shop.myshopify.com  # replace before use
test -s "$TRACKER_STORES_FILE" || exit 1
ownmile sync --db "$TRACKING_DB" --shop "$SHOP"
ownmile health --db "$TRACKING_DB" --shop "$SHOP"
```

Run each step only after the previous one succeeds. Expect a current checkpoint. Check the email count and a known split order with the correct and an incorrect email. Repeat the import after a fulfillment update. Use the same database, registry and domain for all later commands. Example paths elsewhere in this guide are placeholders. [Back up and rehearse a restore](updates.md#native-python) before scheduling anything.

The native storefront reads local data. Imports and carrier jobs run separately. A shopper's browser can request product images or open external links.

### Separate application entry points

| WSGI callable | Who may reach it | What it does |
| --- | --- | --- |
| `ownmile.app:customer_application` | Public, through HTTPS | Customer lookup, account view, delivery estimate |
| `ownmile.app:application` | Staff only (loopback, VPN or SSH tunnel) | Dashboard, raw carrier history, settings, previews, analytics, CSV and PDF |
| `ownmile.shopify_integration.integrations:integration_application` | Only the webhook and API paths | [Shopify webhooks and the shipment API](#webhooks-and-api) |
| `ownmile.providers.lastscanned_webhook:application` | Loopback; one path through HTTPS | [Lastscanned callbacks](#carriers-and-spending) |

For example, the public customer service:

```sh
gunicorn --bind 127.0.0.1:18373 --workers 1 --threads 2 --timeout 30 --umask 077 --no-control-socket ownmile.app:customer_application
```

Run the staff dashboard the same way, with `ownmile.app:application` on another loopback port. For local development, `ownmile serve` runs the dashboard on `127.0.0.1:18371` with the same login. Do not use it for customer traffic.

The managed container (Docker and Render) is different. It runs `python -m ownmile.operations.managed`, which serves one store on one listener and schedules its own jobs.

## Environment

All variables are listed in the [configuration reference](configuration.md#environment-variables), with examples in [examples/.env.example](../examples/.env.example). The tracker reads the process environment. It does not load `.env` files by itself.

- Give each service only the secrets it needs. Shopify Admin tokens and carrier keys belong to jobs, not to web processes.
- Put the database in an owner-only directory on a local disk. Set `TRACKING_DB` to its full path and use umask `077`. Without it, the database is `state/tracker.sqlite3` under the working directory.
- All processes of one installation use the same database file.
- The staff dashboard needs `TRACKER_OPERATOR_PASSWORD`: at least 32 printable ASCII characters. Generate one in a private terminal:

  ```sh
  python3 -c "import secrets; print(secrets.token_urlsafe(36))"
  ```

  Sign in as `admin`. A missing or invalid password gives 503. A failed sign-in gives 401. Only the temporary demo skips the login.
- If the dashboard runs with more than one web worker, give all of them the same `TRACKER_OPERATOR_CSRF_SECRET`.

## Store registry

Set `TRACKER_STORES_FILE` to a private JSON file with the **full** list of stores. See [the schema](configuration.md#storesjson-schema) and [the example](../examples/stores.example.json). Without it the application starts with a demo store. Restart the web processes after you change the file.

### Preview a store owner's file

The [offline setup page](../setup.html) creates a file with one store and the code `store`. Review it and keep it outside the repository. To try it, run from the source folder (change the path if your browser renamed the download):

```sh
TRACKER_STORES_FILE="$HOME/Downloads/stores.json" python3 -m ownmile demo --port 18372
```

Open [the customer view](http://127.0.0.1:18372/store) on the same machine. Try order `#1001` with `demo@example.test`; it shows two parcels. The [settings preview](http://127.0.0.1:18372/settings/store/preview) uses a separate fictional order. The demo uses a temporary database. Changes saved in the demo do not change the file.

For an existing installation, add the new entry to your current list under an unused code. Replacing the whole file would remove the other stores.

The file from the setup page requires the checkout email for lookups and has no `tracking_url`. Read [who can look up a shipment](configuration.md#who-can-look-up-a-shipment) before you enable anything that sends tracking links.

## Reverse proxy

The customer service needs HTTPS in front of it. Configure the proxy to:

- forward the original `Host` header;
- enforce HTTPS and limit request size and time;
- send only public paths to the customer service (`/proxy` and its subpaths, or a dedicated tracking hostname);
- keep query strings, request bodies, Shopify signatures, tokens and buyer data out of access logs.

Keep the staff dashboard private. It accepts only `localhost`, `127.0.0.1` and hosts listed in `TRACKER_OPERATOR_HOSTS`.

A standalone tracking hostname works without the Shopify app proxy: set `tracking_host` for the store.

### Lookup limits

The standalone page allows 15 lookups per store and client address per minute (IPv6 by /64). Each Shopify proxy budget allows 600 attempts (`PROXY_LOOKUPS_PER_MINUTE`) and 60 misses (`PROXY_MISSES_PER_MINUTE`) per fixed minute by default. Each pending proxy lookup reserves a miss until it finds a match. A match releases the reservation in the original minute.

[Shopify forwards](https://shopify.dev/docs/apps/build/online-store/app-proxies/authenticate-app-proxies) the visitor address in `X-Forwarded-For` and the shop host in `X-Forwarded-Host`. It removes cookies. The signature covers the other sorted query parameters, including `shop`, `path_prefix`, `timestamp` and `logged_in_customer_id` when present. Headers and POST bodies are outside that signature. Never take a visitor key from an HTTP header, form field or arbitrary query parameter. A proxy peer address usually identifies a relay.

After signature verification, a positive Shopify customer ID gets its own budget per store. **Guests without a verified address share one budget per store.** A guest can still block other guests until the next minute. Use the standalone page for anonymous traffic when you cannot verify the visitor before the relay. At a direct TLS listener, apply [Nginx request limits](https://nginx.org/en/docs/http/ngx_http_limit_req_module.html) to the connecting peer. For example, put `limit_req_zone $binary_remote_addr zone=direct:10m rate=10r/m;` in `http` and `limit_req zone=direct burst=4 nodelay; limit_req_status 429;` in the tracking location. Supply that same peer as `REMOTE_ADDR` to WSGI. This requires a direct visitor connection, without another proxy in front.

The optional [private gateway example](../examples/verified-proxy.nginx.conf) applies only if an existing trusted gateway can **independently authenticate the original visitor address for this request** before forwarding it. Ordinary Shopify app proxy delivery does not provide that guarantee. Never derive the assertion from the incoming forwarding chain. Do not put a reverse proxy in front of the Shopify storefront.

1. Restrict both Unix sockets to the relevant service users with filesystem permissions. Only the authenticated gateway may connect to the first. Only Nginx may reach the second. Block every alternative route to the origin. Require TLS, validate the host and enforce timeouts at the gateway.
2. Have the gateway send the verified address in a [PROXY protocol](https://nginx.org/en/docs/http/ngx_http_core_module.html#var_proxy_protocol_addr) preamble. This protocol carries metadata and has no authentication of its own. Include the sample in Nginx `http`. Its 10 requests/minute per address with a burst of four is an example for all three proxy routes, including signed-in visitors. Adjust it for shared networks.
3. Run only the customer application on a private **uWSGI protocol** socket. [Nginx passes](https://nginx.org/en/docs/http/ngx_http_uwsgi_module.html#uwsgi_param) `tracker.proxy_client_ip` as a private WSGI variable. This is separate from the HTTP Gunicorn setup. With this variable, guest limits group IPv4 addresses individually and IPv6 addresses by /64. People on the same address or network can still share limits. A signed customer ID takes priority in the application.

Budget isolation increases the potential aggregate request rate across identities. Set an additional capacity limit at ingress, protect all other routes and monitor rejected requests without logging signed URLs or personal data. These counters do not authenticate a lookup or prevent replay.

Apply request, connection, timeout and body limits at ingress for **all** routes, including Basic authentication, estimates, accounts, API calls and webhooks. Never use an untrusted forwarding header for rate limits. Keep the admin routes behind private access. Synchronize clocks and disable shared caching for personalized pages.

## Shopify app

Start on a development store. [The example app configuration](../examples/shopify.app.example.toml) requests:

- `read_orders`, for orders and [fulfillment events](https://shopify.dev/docs/api/admin-graphql/latest/objects/FulfillmentEvent);
- `write_app_proxy`, for the [app proxy](https://shopify.dev/docs/apps/build/online-store/app-proxies).

Also check [protected customer data access](https://shopify.dev/docs/apps/launch/protected-customer-data), including the checkout email. Access to older orders depends on the scopes Shopify approved for your app. Check the granted scopes for every store. Do not apply the example over an installed app without reviewing its current permissions.

**Credentials for jobs.** A job reads `SHOPIFY_ADMIN_TOKEN_<SHOP>`, or gets a token with `SHOPIFY_CLIENT_ID` and `SHOPIFY_CLIENT_SECRET` using the [client credentials flow](https://shopify.dev/docs/apps/build/authentication-authorization/access-tokens/client-credentials-grant). That flow works for an app and stores owned by the same Shopify organization. `<SHOP>` comes from the permanent domain: `example-store.myshopify.com` gives `SHOPIFY_ADMIN_TOKEN_EXAMPLE_STORE`. For local development, `sync` can also use a Shopify CLI session (`--cli` or `--cached-cli-session`).

**App proxy.** Point it at the `/proxy` path of the customer service. Set the app client secret as `SHOPIFY_PROXY_SECRET_<CODE>` (the store code, hyphens become underscores), or `SHOPIFY_PROXY_SECRET` for one shared app. Requests that are unsigned, more than 90 seconds from server time or for an unknown shop are rejected. A storefront can link to the proxy mount, its `/estimate` page or its `/account` page.

**Account page (optional).** It needs Shopify's signed customer ID, approved customer access including `read_customers`, and orders imported with `sync --customer-accounts`. Use that option on every sync for this store. The order and email lookup works without it. This page is not a Shopify Customer Account UI extension.

**Webhooks (optional).** See [Webhooks and API](#webhooks-and-api).

## Scheduled jobs

The tracker installs no schedule. First run each command by hand. Then add timers.

First import (the default window is 30 days; use `--since` or `--days` to change it):

```sh
ownmile sync --db /var/lib/ownmile/tracker.sqlite3 --shop example-store.myshopify.com
ownmile health --db /var/lib/ownmile/tracker.sqlite3 --shop example-store.myshopify.com
```

Check the [local report](#monitoring) before enabling the timers. A normal import saves progress after each complete page and overlaps the last ten minutes on the next run. A one-off `--since` backfill and a webhook queue run leave this checkpoint unchanged.

### Example systemd service and timer

This assumes a system user `tracker`, the virtual environment in `/opt/ownmile/venv`, and secrets in `/etc/ownmile/sync.env` (readable by root only).

`/etc/systemd/system/ownmile-sync.service`:

```ini
[Unit]
Description=OwnMile Shopify import
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=tracker
UMask=0077
StateDirectory=ownmile
StateDirectoryMode=0700
WorkingDirectory=/var/lib/ownmile
EnvironmentFile=/etc/ownmile/sync.env
ExecStart=/opt/ownmile/venv/bin/ownmile sync --db /var/lib/ownmile/tracker.sqlite3 --shop example-store.myshopify.com
TimeoutStartSec=15min
```

`/etc/systemd/system/ownmile-sync.timer`:

```ini
[Unit]
Description=Run the OwnMile import every 15 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=15min
RandomizedDelaySec=1min

[Install]
WantedBy=timers.target
```

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now ownmile-sync.timer
```

### Suggested intervals

Start with these and adjust for your volume and quotas. Commands that need `--db` use the same database file. Run `ownmile <command> --help` for all options.

| Job | Suggested interval | Notes |
| --- | --- | --- |
| `sync` | 15 minutes | Also catches missed webhooks |
| `sync --queued` | 1 to 5 minutes | Only with Shopify webhooks |
| `lastscanned` | 5 minutes (1 minute with `--webhook-mode`) | See [carriers](#carriers-and-spending) |
| `carrier` | 1 hour | 17TRACK; registers nothing unless you allow it |
| `lastmile` | 6 hours | Spends 17TRACK quota by default |
| `writeback --live` | 15 minutes | Writes to Shopify |
| `notify ... deliver --send` | 5 minutes | [Email setup](integrations.md#choose-a-destination); unsent updates expire after 24 hours |
| `status-hooks ... deliver` | 1 to 5 minutes | [Status webhooks](#optional-outbound-status-webhooks) |
| `alerts --send` | 1 hour or daily | Repeats are limited by `--cooldown-hours` |
| `upsell` | Daily | The page hides recommendations after 36 hours without a new snapshot |
| `usage` | 1 hour | Lastscanned plan forecast for the dashboard |
| `payment-sync` | Daily or weekly | Writes a file; see [below](#paypal-and-stripe-tracking-export) |
| `health` | 15 minutes | Exit code 1 means attention is needed |
| `backup` | Daily | Each run needs a new destination file |
| `prune --apply` | Daily | Only if you have a retention period |

### Writing tracking data back to Shopify

`writeback` points fulfillment tracking links at your tracking page and adds fulfillment events from confirmed scans (Lastscanned or 17TRACK). Without `--live` it reads Shopify and prints the plan. Dry runs and `--verbose` output can include order references. Keep them out of shared logs. It needs `TRACKER_STORES_FILE` with the store's `tracking_url`, and Shopify credentials. It stops if the store has tracking-number lookup turned off, because its links would show no result.

```sh
ownmile writeback --db state/tracker.sqlite3 --shop example-store.myshopify.com --verbose
```

`--live` needs the `write_fulfillments` and `write_merchant_managed_fulfillment_orders` scopes. Fulfillments that belong to another fulfillment service can need `write_third_party_fulfillment_orders`. Shopify may email customers about new events, if the store has those notifications on. Do not run it while another app writes the same data. Test one order first with `--only-order`. Use `--tracking-only` to change links without adding events.

A live run checks the full order window on first use and at least every six hours when scheduled. Between full runs it reads orders updated since the last check, with two hours of overlap for Shopify search delays. It also reads affected orders directly by ID when local scans change. With no local change, runs less than 15 minutes after the last check can skip Shopify. This does not schedule a job by itself.

The report indicates `sweep` (`full` or `delta`) or `fast_skip`. Keep the private `.writeback-state.<shop>.json` beside the database. Missing state, changed tracking links, a failed incremental read or more than 250 orders needing direct reads trigger a full check. A dry run, `--force` or `--only-order` also reads the full window. A refused write or an interrupted run leaves the last successful checkpoint in place. Check Shopify before retrying an uncertain write.

### PayPal and Stripe tracking export

`payment-sync` lists confirmed tracking numbers that you have not exported yet, from orders of the last 30 days and at most 100 per run (`--days`, `--limit`). A parcel shared by two orders is listed for both. It never contacts PayPal or Stripe; you upload or import the file yourself.

```sh
ownmile payment-sync --db state/tracker.sqlite3 --shop example-store.myshopify.com --gateway paypal --output tracking.csv --mark-exported
```

`--output` writes the pending records to a new CSV file. `--mark-exported` records them, so the next run lists only new or changed records.

## Carriers and spending

Read [provider limits and costs](services.md) before enabling a worker. Some plans include limited free usage. Without them, the tracker shows the events that Shopify supplies.

**Retries.** Read requests are retried. A request that could create something twice (a carrier registration or a Shopify write) is not repeated blindly after a lost response. The next run checks first.

**Lastscanned** is the main carrier feed. Set `LASTSCANNED_API_KEY` for the job.

```sh
ownmile lastscanned --db state/tracker.sqlite3 --all-active --max-create 20 --max-create-31-days 500 --dry-run
```

- `--max-create` limits new watch attempts per UTC day. With one selected shop it applies to that shop. The default is 0: only existing watches are read.
- `--max-create-31-days` is a second, database-wide budget over 31 days. `--period-day` aligns it with your billing day.
- `--all-active` follows all active parcels. Without it, a parcel that already has a carrier scan from another source is not enrolled. Use `--all-active` if Lastscanned is your only feed.
- `--dry-run` counts eligible parcels without network calls or database writes.
- `--shop`, `--orders-since` and `--max-order-age-days` limit the parcels.

If a watch creation loses its response, the worker checks active and inactive watches before trying another creation. An incomplete list, repeated cursor or ambiguous match leaves the creation pending (`recovery_deferred`). Check the provider if this persists, especially for accounts with more than 26 pages of 200 watches in either list. A rate-limited bulk read defers the selected watches and ends that run.

**Lastscanned callbacks (optional).** The receiver accepts signed POSTs at `/hooks/lastscanned` and only from loopback. It needs `LASTSCANNED_WEBHOOK_SECRET`.

```sh
python3 -m ownmile.providers.lastscanned_webhook --db state/tracker.sqlite3 --port 18375
```

To receive real callbacks, forward only that path from your HTTPS proxy to the listener, with a loopback `Host`. Test a signed delivery from the provider. Then add `--webhook-mode` to **every** `lastscanned` run and use a short interval. A callback marks the watch as due and the next run reads it. Quiet watches are still read every two hours by default. Without working callbacks, do not use `--webhook-mode`.

**17TRACK** can check shipments that Lastscanned does not resolve. Set `TRACK17_API_KEY`.

```sh
ownmile carrier --db state/tracker.sqlite3 --number TRACKING_NUMBER
```

It registers nothing by default. A positive `--max-register` allows new registrations up to that number per day. `--number` limits the run to one parcel. `--gaps-only` checks parcels with no dated carrier scan.

**Final-mile numbers.** `lastmile` asks 17TRACK for the local carrier's own tracking number, for parcels waiting at a pickup point or with a failed delivery. It registers up to 10 numbers per run and 40 per billing period by default. Set `--per-period` and `--period-day` for your plan.

**Quota.** `ownmile usage --db state/tracker.sqlite3 --out state/api-usage.json` reads the Lastscanned account and writes a forecast. The dashboard shows it. Plan figures come from [environment variables](configuration.md#environment-variables); check them against your own contract.

**Importing history.** `ownmile parcelwill-import` copies the dated history of one existing parcel from ParcelWILL (formerly ParcelPanel). It needs `PARCELWILL_API_KEY`.

## Tracking page editor

On the staff dashboard, open `/settings/<code>`. Each store has its own logo, links, colors, texts, FAQ and visibility options. `/settings/<code>/preview` shows the saved settings with a fictional shipment (order `#1001`, email `demo@example.test`). Support and collection links in the preview go to the real store. See also [themes](themes.md) and [languages](languages.md).

If a store allows lookup by tracking number, `?nums=<number>` shows the public milestones of that parcel. The order number and items need the order number and email, or the signed customer account, unless you turn on `show_catalog_on_tracking`. Product images come from the Shopify CDN. Older local orders get item details when they are imported again.

The public history shows times in UTC. A scan that has only a date, or no time zone, is shown with its date only.

PDF analytics needs a `chromium` executable on the dashboard's `PATH`. CSV export does not.

## Backups and restore

```sh
ownmile backup state/tracker.sqlite3 /private/path/backup.sqlite3
```

This takes a consistent copy while the tracker runs and checks its integrity. The destination must not exist. To restore, run the same command with the backup as source and a new path as destination.

Also keep a copy of the store file and your environment files. Store copies on another machine, encrypted, and test a restore from time to time. The [recovery drill](updates.md#recovery-drill) describes how to put a restored database back into service.

## Retention and customer data requests

The database holds order references, a hash of the checkout email, item details, tracking numbers and carrier events. It also holds optional data such as delivery feedback and customer account IDs. Treat it and its backups as customer data.

```sh
# Delete orders placed more than 365 days ago (first without --apply)
ownmile prune --db state/tracker.sqlite3 --older-than 365
ownmile prune --db state/tracker.sqlite3 --older-than 365 --apply

# Delete one order, for a customer's erasure request
ownmile prune --db state/tracker.sqlite3 --shop example-store.myshopify.com --order '#1001' --apply
```

- Without `--apply`, `prune` only prints counts.
- `--older-than` must be at least 30 days. Orders without a purchase date need separate review. Shared shipments stay until their last associated order in that store is removed.
- `--order` needs `--shop`. If several names match after removing the leading `#` and ignoring case, the command stops before deleting anything.
- It deletes the orders with their parcels, scans, queued notifications and other rows for those orders.
- If the WAL is busy, deletion is committed but older readers may still see the data. The command exits with an error. Once readers finish, repeat the same command with `--apply`. It retries WAL truncation even if no orders match.
- Existing backups are not changed. Remove or expire them yourself.
- Data already sent to other services (email, webhooks, carriers, Shopify) stays there.
- A later import can bring a deleted order back if it is still in the sync window.

The tracker does not handle Shopify's privacy webhooks. Answer access and erasure requests by hand.

## Monitoring

```sh
ownmile health --db state/tracker.sqlite3
ownmile health --db state/tracker.sqlite3 --shop example-store.myshopify.com
```

Both commands print JSON without identifiers and contact no provider. Carrier counts cover the entire database. Exit code 1 flags overdue registered carrier jobs. Open parcels with old or missing scans are informational. A quiet carrier can be healthy.

`--shop` adds a local `shopify_sync` object for that store. Check these fields before testing a lookup or asking a customer to try again.

| Result | Next check |
| --- | --- |
| `error: database_missing` | Check the database path used by the import. The check never creates the database. |
| `error: database_unavailable` | Check permissions, SQLite health and whether this is an initialized tracker database. |
| `checkpoint: missing` | Check the domain and database, then check the first normal import. A queue run alone cannot establish progress. |
| `checkpoint: stale` or `invalid` | Check the timer, logs and server clock. A long first import may still be catching up. |
| `checkpoint: current` | Check `orders`, `shipments` and `orders_without_email`. A recent checkpoint can cover an empty window or a completed page of an interrupted run. Orders without a checkout email cannot be found by email. |
| `queued`, `retrying`, `overdue` | Check the `sync --queued` timer. Retrying orders are included in the queue. Only entries past their retry time by more than the threshold count as overdue. |

Database errors, a missing, invalid or stale requested checkpoint, and overdue queue entries also exit 1. `--overdue-minutes` (default 30) applies to carrier jobs, checkpoint age and queue delays. `age_seconds` is the checkpoint age at the time of the check. A current checkpoint does not verify the storefront link or the scheduler.

`--check-quota 17track` or `--check-quota lastscanned` reads the provider allowance, without sending tracking numbers. `--warn-at N` sets the threshold. A failed read also exits 1. A Lastscanned account without a daily cap is reported as such; monthly overage is not estimated.

**Alerts to your team.** `alerts` finds parcels waiting for pickup, delivery problems, stale transit and late handling. It only prints them, unless you add `--send` and set `TRACKER_ALERT_WEBHOOK_URL` (HTTPS, public address). `--webhook-url` does the same, but a command line is visible to other users of the machine. `--style slack` or `--style discord` formats the message and splits long lists into several messages. Only delivered alerts count as sent.

```sh
ownmile alerts --db state/tracker.sqlite3 --shop example-store.myshopify.com
```

**Help desk.** `support` prints the customer-safe view of one order as JSON:

```sh
ownmile support --db state/tracker.sqlite3 --shop example-store.myshopify.com --order-id gid://shopify/Order/1234567890 --number TRACKING_NUMBER
```

Before real customers use the page, test on a development store through your HTTPS address: a signed storefront lookup, a wrong email, each enabled webhook and integration, and a restored backup.

## Webhooks and API

These endpoints are served by `ownmile.shopify_integration.integrations:integration_application`. It needs `TRACKING_DB` and `TRACKER_STORES_FILE`.

**Webhook queue capacity.** `SHOPIFY_WEBHOOK_QUEUE_LIMIT` defaults to 10,000 distinct pending orders per store. Size this for your import rate and monitor the backlog. When full, the receiver still accepts updates to queued orders and acknowledges duplicates. A new order gets HTTP 503 with no receipt saved, so Shopify can retry. Keep periodic sync enabled for missed deliveries.

**Signing key rotation.** For the native Shopify proxy and each optional webhook receiver, set the relevant signing secret to the new value followed by a comma and the previous value. Reload the service. During rotation the INFO log identifies the receiver and which key matched (current or previous). Remove the previous value and reload once deliveries have switched. [Shopify can use the previous secret for up to an hour](https://shopify.dev/docs/apps/build/webhooks/verify-deliveries). Revoke compromised keys immediately. Use separate credentials for unrelated shops. API bearer tokens take a single value.

**Shopify webhooks.** Subscribe to `fulfillments/create` and `fulfillments/update` at `/hooks/<code>`. Set `SHOPIFY_WEBHOOK_SECRET_<CODE>` to the app secret. The receiver verifies the signature, rejects other stores and only queues the order ID. A job then reads the current state:

```sh
ownmile sync --queued --shop example-store.myshopify.com --queue-limit 25
```

The worker reads up to 20 orders at a time by ID. Missing or ambiguous results stay queued, as does a newer delivery received during a read. A persistent rate limit stops further reads for that store in this run. Pending retries use increasing delays and honor a longer HTTP 429 `Retry-After` on the selected entries. Keep the normal `sync` timer for missed deliveries.

**Shipment API.** Set `TRACKER_API_TOKEN_<CODE>` to a long random token. Send it as a bearer token:

```text
GET /api/<code>/shipments?limit=50
```

Follow `next_cursor` with `&cursor=...`. The limit is 100. The response contains tracking numbers, so treat it as internal data.

### Optional outbound status webhooks

This sends shipment status changes to your own system. Set `TRACKER_STATUS_HOOK_URL_<SHOP>` (HTTPS) and `TRACKER_STATUS_HOOK_SECRET_<SHOP>` (at least 32 bytes).

```sh
ownmile status-hooks --shop example-store.myshopify.com enable
ownmile status-hooks --shop example-store.myshopify.com deliver --limit 25
```

`enable` captures changes from that moment; existing shipments are not sent. `deliver` sends one batch. The receiver must verify the HMAC of the timestamp and raw body, and ignore repeated event IDs. `disable` stops capture and delivery.
