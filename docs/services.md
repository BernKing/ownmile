# External services and costs

Reference checked on 29 December 2026. Plans, scopes, coverage, quotas and API versions can change. Confirm your dashboard, billing cycle, taxes and overage settings before activating a worker. Prices below use the quoted monthly USD plans. A yearly discount, special contract or a shared account can give a different result.

## Shopify

The importer uses [GraphQL Admin 2026-10](https://shopify.dev/changelog/release-notes/2026-10). Plan an upgrade while the version is still supported. Its initial 30-day window selects *updated* orders. [Order access](https://shopify.dev/docs/api/admin-graphql/latest/objects/order) normally covers the last 60 days. Older orders need approved `read_all_orders` access alongside order permissions. Read permissions alone do not ensure that a customer email is available.

Shopify [meters calculated query cost per app and store](https://shopify.dev/docs/apps/build/apis/graphql-admin/rate-limits). The per-query ceiling is 1,000 cost points. Refill rates depend on the plan and can be reduced. [Input arrays](https://shopify.dev/docs/api/usage/limits) have a 250-item maximum. Check throttling, query cost and pagination during a real test. A local batch size or a successful import of fixtures gives no throughput or price guarantee. Budget for your own Shopify plan, data access, hosting, storage and maintenance.

## Tracking providers

The guided import reads Shopify. Optional workers call external services and share their account limits with other installations. Tracking numbers leave the machine. Confirm the specific carrier, route, terms and data processing agreement with each provider.

| Worker | What it can spend | Operator controls |
| --- | --- | --- |
| `lastscanned` | [Lastscanned plans](https://docs.lastscanned.com/plans) list 3 tracking lookups per day on Free, including repeats. Monthly Pro costs $19.99 for 1,000 numbers plus $0.015 per extra number. Growth costs $99.99 for 15,000 plus $0.014 per extra. Paid usage counts distinct numbers with a carrier response in the period, including a “not found” response. | New watch attempts default to zero. `--max-create` limits attempts per UTC day for a single selected shop or for the database when selecting several. `--max-create-31-days` limits the entire database over a rolling 31 days or a period starting on `--period-day`. The lock only coordinates jobs on that database. Existing watches can generate usage. |
| `carrier` and `lastmile` | [17TRACK registration](https://help.17track.net/hc/en-us/articles/37572468071577-Is-there-a-registration-limit-for-the-API) has a 40-number batch limit and 3 requests per second. A [successful registration](https://help.17track.net/hc/en-us/articles/37575160271001-Quota-Deduction-Standards-and-Rules) costs a quota unit. Another carrier for the same number can cost another unit. [Plan details](https://help.17track.net/hc/en-us/articles/37575217580825-Plan-Details) describe a free monthly allowance of up to 100. Verify eligibility and paid prices. | `carrier` defaults to zero registrations. **Running `lastmile` allows 10 per run and 40 per period by default.** Do not schedule it without approval. Local count and provider quota checks cannot enforce a global cap across machines. |
| `parcelwill-import` | Experimental individual history import. Check [current CWILL Tracking plans](https://help.post-purchase.cwill.com/shopify/plan-billing/pricing/) and API access. | Confirm the endpoint, compatibility and price on a test account before use. |

`usage` estimates Lastscanned spending from watch creation dates, a local seven-day history and configurable assumptions. It can miss older active watches, traffic from other clients and provider adjustments. It can also count watches that cost nothing. Set [your plan variables](configuration.md#environment-variables). Use the provider's statement for billing. The [Lastscanned webhook](https://docs.lastscanned.com/webhooks) only requests a later read.

Carrier names in filters describe recognized input, without any guarantee of live support. The tracker needs an explicit final handoff to show the corresponding details. A CTT or Landmark Global link can expose a full secondary reference to someone with order access. The tracker does not check those destinations for availability.

## Other services

[Render persistent disk](https://render.com/docs/disks) requires a paid service. Budget for independent encrypted backups. [Klaviyo events](https://developers.klaviyo.com/en/reference/create_event), mail, external alerts and webhook destinations have separate contracts. Verify each integration, deduplication and consent before sending. Payment exports are local CSV files. No third-party service, API coverage, subscription, support or hosting is included with this code.
