# Features and limits

## What it does

- A tracking page for shoppers, rendered on the server without JavaScript. Lookup by order number and email, and optionally by tracking number. Split orders show each parcel.
- [Ten customer languages](languages.md), [themes](themes.md) and per-store texts, links and colors.
- Customer pages show known milestones in the shopper's language. The public timeline uses translated stages. Review your product titles, links, messages, store settings and sample handoffs for any supplier references before you enable them.
- Optional delivery estimates, account order list, delivery feedback and [product recommendations](integrations.md#shopify-recommendations).
- A staff dashboard for several stores: search, queues (awaiting pickup, exceptions, stale scans, no scans), analytics, CSV and PDF export.
- Optional jobs: carrier updates from Lastscanned or 17TRACK, shipment emails through Klaviyo or a signed webhook, tracking links and events written to Shopify, PayPal or Stripe export files, team alerts, status webhooks and a shipment API.
- Verified backups and deletion of old orders.

## What it does not do

- It is not a hosted service. You run the server, updates and backups.
- One installation is for one organization's own stores. There is no sign-up for other merchants and there are no separate staff accounts.
- It runs on Linux. Windows and macOS servers are not supported.
- It sends no email itself. Klaviyo or your own service does.
- It does not upload data to PayPal or Stripe.
- It does not create or check discount codes.
- It does not measure revenue from recommendations.
- It does not translate product titles, your theme or your emails.
- It does not handle Shopify's privacy webhooks. See [customer data requests](deployment.md#retention-and-customer-data-requests).

## What depends on other services

- **Shopify.** Orders, fulfillments, the storefront proxy and account identity need an installed app with approved scopes and customer data access. API and policy changes can affect the tracker.
- **Carrier services.** Coverage, accuracy, update times, quotas and prices are set by Lastscanned and 17TRACK. See [limits and costs](services.md) for included allowances and charges. Without them, you see only what Shopify supplies.
- **Carrier data quality.** Carriers can disagree or send unclear text. The tracker may then omit an event or show a wrong status.
- **Estimates.** A carrier-stage range requires 20 distinct recent scan pairs. The optional store-wide historical fallback on the estimate page requires 20 distinct pairs with usable order dates from the last 180 days. Delivery dates supplied by a provider or configured by the store are different inputs.

This project is not affiliated with, endorsed by or sponsored by Shopify or any other company named here.
