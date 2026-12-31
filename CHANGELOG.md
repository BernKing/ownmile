# Changelog

All notable changes to this project are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/).

## Unreleased

## 1.0.0-beta.2

Unsigned beta. OwnMile passed a trial on a Shopify development store with order import, the tracking page inside the theme, a split order and a delivery update.

- Match an exact order with `#` in the shipment dashboard and CSV. Unprefixed searches still match parts of order and tracking numbers.
- Wrap long introductions, support text and FAQ entries on narrow screens. Move keyboard focus to the start of the response after submitting a lookup.
- Require setuptools 84.1.0 or later at build time.
- Clarify ZIP startup, unsigned verification, private reporting and CI permissions for contributors.

### Security and reliability review

- Requests: drop stalled connections after five seconds, reject repeated or ambiguous fields, verify both keys during a secret rotation and answer an invalid proxy signature with 401. Private cache and referrer headers cover every reply.
- Lookups: a tracking number typed with different case or spacing must match one parcel only. Failed lookups are counted atomically. Ratings require a delivered parcel from the matching order.
- Shopify: check the store on every imported page, publish delivery progress only after all parcels arrive and with evidence for that order, verify write replies and bound the webhook queue.
- Data: restore refuses leftover SQLite journals, unfinished snapshots are not published, new databases are readable by their owner only and an ambiguous order name is never erased.
- Exports and logs: neutralize spreadsheet formulas, write payment files atomically and keep order references, addresses and provider replies out of error messages.
- Themes: validate the complete CSS and install exactly the bytes that passed.

## 1.0.0-beta.1

Unsigned evaluation beta for self-hosted installations with fictional data. Local tests use simulated responses. Live Shopify, Render, optional providers, messaging, webhooks, recommendations, order updates and payment exports remain experimental. Use a new directory, an empty data volume and a Shopify development store. The supported starting point is Linux with Python 3.11–3.14. [Verify the ZIP](docs/verification.md) before installation.

The guided setup imports orders and displays shipment information from Shopify. Connecting a carrier, sending messages and writing back to orders are separate choices. Test each integration on your own test account before enabling it. Check [hosting requirements](docs/install.md), especially persistent storage on Render. For recovery, keep the old store link, an independent backup and the [rollback instructions](docs/updates.md).

This beta uses storage format 1. It is a fresh install. Apply beta updates manually. Automated updates only consider signed stable tags.

### Added

- Customer tracking page without JavaScript, in ten languages, with Shopify app proxy support, delivery estimates, account view and delivery feedback.
- Five built-in themes, custom theme files and a theme command line.
- Staff dashboard for several stores with queues, analytics, CSV and PDF export and a settings editor.
- Guided single-store installation for Docker Compose and Render, with a connection assistant, health page, daily database copies, optional signed updates and a page to replace the Shopify credentials.
- Shopify import, fulfillment webhooks and optional writing of tracking links and events back to Shopify.
- Carrier updates from Lastscanned and 17TRACK, and history import from ParcelWILL.
- Shipment emails through Klaviyo or a signed webhook, status webhooks, a shipment API and team alerts.
- Shopify product recommendations, curated or from metafields.
- PayPal and Stripe tracking export to CSV.
- Backup, restore, health report and deletion of old or single orders with `prune`.
- Offline setup page and demo gallery.
- Language-aware lookup forms and tracking links. A new guided installation puts results above the form on mobile and desktop.
- Incremental Shopify reconciliation with a full check every six hours, including recovery after interrupted reads.
- `health --shop` reports local import progress, orders without email and webhook backlog in JSON. Missing or unreadable databases return a short error code.

### Fixed during beta preparation

- Ignore blank entries during proxy secret rotation. Accept bounded, server-terminated form submissions from the signed proxy.
- Keep additional tracking numbers out of delivery rating forms and reject ambiguous CSS URLs in shared themes.
- Webhook imports read orders directly in batches, preserve newer deliveries and stop repeated reads on persistent rate limits.
- Incomplete pages, cyclic cursors and invalid resume timestamps no longer advance the import checkpoint. Product recommendations keep the previous snapshot on incomplete detail batches and adapt to query cost rejections.
- Lastscanned defers rate-limited bulk reads and keeps uncertain creations pending when watch listings are incomplete.
- Signed proxy checks use a 90-second window. Embedded account views escape Liquid. Delivery ratings require a matching lookup, and a disabled tracking form no longer spends the store's lookup budget.
- Added safe handoff links, protected recommendation data, corrected embedded typography and language handling, and clarified mobile screens.
- Lastscanned callbacks recognize `tracking.updated`. Carrier jobs defer outages, coordinate per-database budgets and bound 17TRACK batches. Lastscanned monthly examples now use $19.99 and $99.99.
- Health includes missing shipment states. The store-wide historical estimate uses recent distinct observations with order dates.
