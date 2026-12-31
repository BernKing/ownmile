# Shipment emails and product recommendations

Both features start off. Set `TRACKER_STORES_FILE` and `TRACKING_DB` for the worker and the operator. Give only the worker Shopify credentials. Replace `example-store.myshopify.com` with the permanent Shopify domain. Its environment suffix is `EXAMPLE_STORE`, even if the public route is `store-en`.

**Using the offline setup file?** It requires checkout email and omits the public tracking URL. The two email adapters generate tracking-number-only links. Before enabling either one, agree on the [lookup policy](configuration.md#who-can-look-up-a-shipment), enable tracking-number lookup and test the configured `tracking_url` with a fictional parcel. If email verification is required, leave these adapters off.

## Choose a destination

| Use case | Worker | Data leaving the tracker |
| --- | --- | --- |
| Trigger an email flow | `notify --channel klaviyo` | Verified email, event ID, time, order name, status, shop and branded tracking link |
| Integrate another email service | `notify --channel webhook` | Same fields in signed JSON, sent to your adapter |
| Update a warehouse or CRM without email | [status-hooks](deployment.md#optional-outbound-status-webhooks) | Tracking number and status changes, no customer email |
| Pull shipments on demand | [Shipment API](deployment.md#webhooks-and-api) | Per-store, cursor-paginated shipment data |

### Klaviyo

1. Set the store's HTTPS `tracking_url` in [the registry](../examples/stores.example.json). Use a page that accepts `?nums=`. Give the worker `SHOPIFY_ADMIN_TOKEN_EXAMPLE_STORE` with order and protected email read access, or `SHOPIFY_CLIENT_ID` and `SHOPIFY_CLIENT_SECRET` as described in [the deployment guide](deployment.md#shopify-app).
2. Set `KLAVIYO_PRIVATE_KEY_EXAMPLE_STORE` to a private key with `events:write` for this store's Klaviyo account. Use a test store and an inbox you control for the first run. Check existing Shopify and email automations for overlaps.
3. Enable capture for selected future transitions. The preview below reads queue counts locally. It never contacts a provider.

```sh
shop=example-store.myshopify.com
ownmile notify --shop "$shop" --channel klaviyo enable --states out_for_delivery available_for_pickup delivered
ownmile notify --shop "$shop" --channel klaviyo deliver
```

4. After a test shipment changes state, submit one event explicitly. This can trigger existing live flows.

```sh
ownmile notify --shop "$shop" --channel klaviyo deliver --send --limit 1
```

5. In Klaviyo, build a metric-triggered flow for **Shipment Updated**. Filter on `status`, e.g. `available_for_pickup`. Use `{{ event.order_name }}` in the subject and `{{ event.tracking_url }}` as the tracking button URL. Preview with the test profile and leave the flow in draft until reviewed. The [Create Event API](https://developers.klaviyo.com/en/reference/create_event) may create a profile. Acceptance is asynchronous. This worker does not subscribe recipients to marketing or send emails itself.

Schedule the same `deliver --send` command only after approval. Each run takes up to five updates by default, configurable from 1 to 25. Roll back by stopping the schedule and running `ownmile notify --shop "$shop" --channel klaviyo disable`. This discards pending updates for that channel. Events already accepted by a provider remain there.

### Another email provider

Use `--channel webhook` in the same commands. Configure a trusted HTTPS receiver in `TRACKER_EMAIL_URL_EXAMPLE_STORE` and an independent 32-byte or longer secret in `TRACKER_EMAIL_SECRET_EXAMPLE_STORE`. Only send to a service authorized to handle customer data. A receiver can map the following fields to its own template API.

```json
{
  "event_id": "f13c019da1234230859826d192938873",
  "time": "2026-12-20T12:00:00+00:00",
  "email": "buyer@example.test",
  "properties": {
    "shop": "example-store.myshopify.com",
    "order_name": "#1001",
    "status": "delivered",
    "tracking_url": "https://store.example/apps/tracking?nums=DEMO01"
  }
}
```

Verify `X-Tracker-Signature` as `sha256=` plus the hex HMAC-SHA256 of `X-Tracker-Timestamp`, a literal dot and the exact request bytes. Compare in constant time, reject stale timestamps and deduplicate by `event_id` before sending. Return 2xx after durable acceptance. Keep addresses, tracking links and request bodies out of logs. Each channel has its own queue. Enabling both for the same status can send two messages.

### Delivery rules

- Capture starts on **status changes** for existing, uniquely linked shipments on dated orders up to 45 days old. The initial import and first-seen status are silent. Re-run `enable` to replace the status list or refresh the trigger after an upgrade. See `enable --help` for supported states.
- Only the latest pending state survives. The worker checks [Shopify orders](https://shopify.dev/docs/api/admin-graphql/latest/queries/order) in a batch and compares the email to the existing hash. Missing or cancelled orders, changed recipients, ambiguous parcels and mismatched fulfillments are skipped. The outbox stores no plaintext email.
- The outbox records one status event per order, parcel and channel while the parcel is attached. Retries reuse an event ID and back off up to an hour. Deduplicate that ID at the receiver. [Klaviyo](https://developers.klaviyo.com/en/reference/create_event) deduplicates a repeated ID for the same metric and profile. A timeout can follow successful receipt. Acknowledgment does not guarantee delivery to an inbox. Updates expire after 24 hours. Review nonzero exits and skipped counts. The operator's **Integrations** section shows capture settings, not delivery confirmation.

## Shopify recommendations

The tracking page can show up to four products below the shipment. A job reads them from Shopify (scope `read_products`) and saves a local snapshot. The tracking page makes no Admin API calls. Set `TRACKER_UPSELL_DIR` to the same private directory for the job, the dashboard and the customer service.

There are two ways to choose products. Both use the same cards, in the page language.

- **Curated:** you name product handles in the store file. A handle is the last part of a product URL, such as `travel-mug` in `/products/travel-mug`.
- **Metafields:** the job reads product reference lists from Shopify metafields, by default `custom.recommendations` on each product and `custom.trending` on the shop. Change them with `--metafield-namespace`, `--list-key` and `--trend-key`.

Add this to the store's `defaults`. For the metafield mode, leave out `handles` and `recommendations`.

```json
{
  "show_upsell": false,
  "upsell": {
    "store_url": "https://store.example",
    "handles": ["travel-mug", "tea-tin", "paper-filters"],
    "recommendations": {"coffee-press": ["coffee-beans", "travel-mug"]},
    "limit": 3,
    "heading": {"en": "Complete your coffee kit", "pt": "Completa o teu conjunto"}
  }
}
```

```sh
ownmile upsell --shop example-store.myshopify.com --curated --dry-run
ownmile upsell --shop example-store.myshopify.com --curated
```

The first command reads Shopify and reports counts. The second saves the snapshot. Leave out `--curated` for the metafield mode. Keep the two configurations separate: a snapshot made in one mode is not used for the other.

In metafield mode the job reduces product detail batches if Shopify rejects a query for excessive cost. A truncated batch, repeated product ID in a batch or pagination loop stops the refresh and keeps the previous snapshot. An explicit null result can represent a removed product and is skipped.

- `limit` is the number of cards, 1 to 4.
- For an existing percentage discount, add both `"code": "SAVE10"` and `"percent": 10`. The tracker does not create or check the code. Confirm prices and eligibility in Shopify. Prices use the store currency; market prices can differ at checkout.
- In curated mode, **Settings → Integrations** lets you pin products and change the heading for each language. Pinned items come first, then the rules for the purchased items, then the general list.
- Use **Preview all features** to check the products on a fictional order while the block is hidden. Set `show_upsell` to true when ready.
- Refresh the snapshot regularly. The block is hidden when the snapshot is missing or older than 36 hours, and when a parcel has a delivery problem or return. Purchased products are not suggested when Shopify supplies their links. Sold-out, unpublished and imageless products are left out.
